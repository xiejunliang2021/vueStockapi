"""
均线过滤与均线破位出场策略单元测试：
- MAFilterEvaluator（SMA / EMA、单均线 / 双均线、AND / OR、停牌隔离、严格 T-1 无未来函数）
- 龙回头策略（自定义引擎 vs Backtrader 引擎完全一致校验）
- 连续涨停策略（Backtrader 引擎均线过滤 + 均线破位开盘卖出 + 止损/超时独立开关）
- BacktestParamsSerializer 参数校验与 TradeLog ma_exit 显示
"""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pandas as pd
from django.test import TestCase

from backtest.ma_filter import MAFilterConfig, MAFilterEvaluator
from backtest.models import PortfolioBacktest, TradeLog
from backtest.serializers import BacktestParamsSerializer, TradeLogSerializer
from backtest.services.backtest_service import BacktestService
from backtest.services.backtrader_service import BacktraderBacktestService
from backtest.tasks import run_portfolio_backtest
from backtest.tests_comprehensive import _create_bars, _create_stock
from basic.models import PolicyDetails


class MAFilterEvaluatorTests(TestCase):
    def test_single_ma_sma_t_minus_1_and_suspended_isolation(self):
        cfg = MAFilterConfig(
            enable_ma_price_filter=True,
            ma_price_period=3,
            ma_type='sma',
        )
        # 5 个有效交易日 + 1 个停牌日 (volume=0)
        d0 = date(2024, 1, 2)
        price_data = {
            d0 + timedelta(days=0): {'600000.SH': {'close': 10.0, 'volume': 1000}},
            d0 + timedelta(days=1): {'600000.SH': {'close': 10.0, 'volume': 1000}},
            # 停牌填充日：价格 100 但 volume=0，不得污染均线
            d0 + timedelta(days=2): {'600000.SH': {'close': 100.0, 'volume': 0}},
            # 第3个有效日：close=13 -> SMA(3) = (10+10+13)/3 = 11.0 -> 13 > 11 (满足)
            d0 + timedelta(days=3): {'600000.SH': {'close': 13.0, 'volume': 1000}},
            # 第4个有效日：close=9 -> SMA(3) = (10+13+9)/3 = 10.67 -> 9 < 10.67 (破位)
            d0 + timedelta(days=4): {'600000.SH': {'close': 9.0, 'volume': 1000}},
        }
        ev = MAFilterEvaluator.from_price_data(price_data, cfg)

        # 第3个有效日开盘前（T-1 是 d0+1，仅2个有效日，MA3=NaN）-> 不可买、也不触发均线卖出
        self.assertFalse(ev.can_buy('600000.SH', d0 + timedelta(days=3)))
        self.assertFalse(ev.should_exit('600000.SH', d0 + timedelta(days=3)))

        # 第4个有效日开盘前（T-1 是 d0+3，close=13 > MA3=11）-> 可买、不卖出
        self.assertTrue(ev.can_buy('600000.SH', d0 + timedelta(days=4)))
        self.assertFalse(ev.should_exit('600000.SH', d0 + timedelta(days=4)))

        # 第5日开盘前（T-1 是 d0+4，close=9 < MA3=10.67）-> 不可买、触发均线破位卖出
        self.assertFalse(ev.can_buy('600000.SH', d0 + timedelta(days=5)))
        self.assertTrue(ev.should_exit('600000.SH', d0 + timedelta(days=5)))

    def test_dual_ma_and_or_logic_and_ema(self):
        d0 = date(2024, 2, 1)
        # 构造序列：先涨后回落一日，使短期均线仍在长期均线之上，但当日收盘跌破单均线
        closes = [10.0, 10.0, 10.0, 10.0, 12.0, 14.0, 11.0]
        df = pd.DataFrame(
            {'close': closes, 'volume': [1000] * len(closes)},
            index=pd.to_datetime([d0 + timedelta(days=i) for i in range(len(closes))]),
        )
        # 在最后一日 d0+6 (close=11.0):
        # SMA(3) = (12+14+11)/3 = 12.333 -> close(11) < SMA(3) (条件A为 False)
        # SMA(2) = (14+11)/2 = 12.5, SMA(5) = (10+10+12+14+11)/5 = 11.4 -> SMA(2) > SMA(5) (条件B为 True)
        check_day = d0 + timedelta(days=7)

        cfg_and = MAFilterConfig(
            enable_ma_price_filter=True,
            ma_price_period=3,
            enable_ma_cross_filter=True,
            ma_short_period=2,
            ma_long_period=5,
            ma_logic='and',
            ma_type='sma',
        )
        ev_and = MAFilterEvaluator.from_dataframes({'000001.SZ': df}, cfg_and)
        self.assertFalse(ev_and.can_buy('000001.SZ', check_day))
        self.assertTrue(ev_and.should_exit('000001.SZ', check_day))

        cfg_or = MAFilterConfig(
            enable_ma_price_filter=True,
            ma_price_period=3,
            enable_ma_cross_filter=True,
            ma_short_period=2,
            ma_long_period=5,
            ma_logic='or',
            ma_type='sma',
        )
        ev_or = MAFilterEvaluator.from_dataframes({'000001.SZ': df}, cfg_or)
        self.assertTrue(ev_or.can_buy('000001.SZ', check_day))
        self.assertFalse(ev_or.should_exit('000001.SZ', check_day))

        # EMA 模式且显式关闭 enable_ma_exit
        cfg_ema_no_exit = MAFilterConfig(
            enable_ma_price_filter=True,
            ma_price_period=3,
            ma_type='ema',
            enable_ma_exit=False,
        )
        ev_ema = MAFilterEvaluator.from_dataframes({'000001.SZ': df}, cfg_ema_no_exit)
        self.assertFalse(ev_ema.should_exit('000001.SZ', check_day))


class DragonTurnMAFilterTests(TestCase):
    databases = {'default', 'mysql'}

    def setUp(self):
        self.stock = _create_stock('600020.SH', '中原高速')
        self.signal_date = date(2024, 4, 10)
        self.policy = PolicyDetails.objects.create(
            stock=self.stock,
            date=self.signal_date,
            first_buy_point=Decimal('10.00'),
            stop_loss_point=Decimal('9.00'),
            take_profit_point=Decimal('12.00'),
            strategy_type='龙回头',
            current_status='L',
        )

    def test_dragon_turn_ma_price_filter_and_ma_exit_both_engines(self):
        """
        单均线 (MA3) 过滤与破位出场（自定义引擎与 Backtrader 引擎结果必须完全一致）：
        - 预热日 -2, -1 收盘 11.00, 11.00
        - 信号日 0 收盘 10.20 -> MA3=(11+11+10.2)/3=10.73 -> 10.20 < 10.73（未在均线上）
        - 日+1 盘中最低 9.90 触及买点 10.00，但 T-1 未满足均线 -> 必须拦截不买！收盘涨至 11.20 -> MA3=(11+10.2+11.2)/3=10.80 -> 11.20 > 10.80
        - 日+2 开盘前 T-1 满足均线 -> 盘中最低 9.95 触及买点 10.00 成交！收盘跌至 9.80 -> MA3=(10.2+11.2+9.8)/3=10.40 -> 9.80 < 10.40（收盘破位）
        - 日+3 满足 T+1 且 T-1 均线破位 -> 必须按日+3 开盘价 9.75 市价卖出，sell_reason='ma_exit'
        """
        _create_bars(self.stock, self.signal_date, [
            (-2, 11.00, 11.20, 10.80, 11.00, 100000, 12.10, 9.90),
            (-1, 11.00, 11.20, 10.80, 11.00, 100000, 12.10, 9.90),
            (0, 10.80, 10.90, 10.10, 10.20, 100000, 12.10, 9.90),
            (1, 10.20, 11.30, 9.90, 11.20, 100000, 11.30, 9.20),
            (2, 10.50, 10.60, 9.95, 9.80, 100000, 12.32, 9.50),
            (3, 9.75, 11.80, 9.60, 11.50, 100000, 12.00, 8.80),
            (4, 11.50, 12.20, 11.40, 12.10, 100000, 12.65, 10.35),
        ])

        ma_config = MAFilterConfig(
            enable_ma_price_filter=True,
            ma_price_period=3,
            ma_type='sma',
            enable_ma_exit=True,
            enable_stop_loss=False,
            enable_timeout_exit=False,
        )

        trades_by_engine = {}
        for engine, svc in [('custom', BacktestService()), ('backtrader', BacktraderBacktestService())]:
            res = svc.run_backtest(
                strategy_name=f'{engine}_ma_price',
                start_date=self.signal_date,
                end_date=self.signal_date + timedelta(days=4),
                initial_capital=Decimal('1000000'),
                capital_per_stock_ratio=Decimal('0.1'),
                buy_timeout_days=5,
                hold_timeout_days=60,
                ma_config=ma_config,
            )
            self.assertEqual(res['status'], 'SUCCESS')
            bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
            self.assertEqual(bt_obj.total_trades, 1)
            self.assertTrue(bt_obj.params_json['enable_ma_price_filter'])
            self.assertEqual(bt_obj.params_json['ma_price_period'], 3)
            self.assertFalse(bt_obj.params_json['enable_stop_loss'])
            trade = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)

            self.assertEqual(trade.buy_date, self.signal_date + timedelta(days=2))
            self.assertEqual(trade.buy_price, Decimal('10.00'))
            self.assertEqual(trade.sell_date, self.signal_date + timedelta(days=3))
            self.assertEqual(trade.sell_price, Decimal('9.75'))
            self.assertEqual(trade.sell_reason, 'ma_exit')
            trades_by_engine[engine] = (trade.buy_date, trade.buy_price, trade.sell_date, trade.sell_price, trade.sell_reason)

        self.assertEqual(trades_by_engine['custom'], trades_by_engine['backtrader'])

    def test_dragon_turn_dual_ma_disable_stop_loss_and_timeout_pure_take_profit(self):
        """
        双均线 (MA2 > MA4) + 关闭固定止损与超时 -> 盘中跌破止损点且超过 hold_timeout_days 均不卖出，最终止盈离场
        """
        _create_bars(self.stock, self.signal_date, [
            # 预热：递增趋势使 MA2 > MA4 始终成立
            (-3, 9.00, 9.20, 8.90, 9.00, 100000, 10.00, 8.00),
            (-2, 9.20, 9.50, 9.10, 9.50, 100000, 10.50, 8.50),
            (-1, 9.50, 10.00, 9.40, 10.00, 100000, 11.00, 9.00),
            (0, 10.00, 10.60, 9.90, 10.50, 100000, 11.50, 9.00),
            # 日+1：MA2=(10+10.5)/2=10.25 > MA4=(9+9.5+10+10.5)/4=9.75 -> 触发买点 10.00 买入
            (1, 10.40, 10.80, 9.95, 10.70, 100000, 11.60, 9.40),
            # 日+2：盘中最低 8.80 跌破原止损点 9.00，但收盘 10.80 保持 MA2 > MA4，因 enable_stop_loss=False 不得止损
            (2, 10.60, 10.90, 8.80, 10.80, 100000, 11.80, 8.50),
            # 日+3：持仓已达 2 天（hold_timeout_days=2），因 enable_timeout_exit=False 不得超时卖出
            (3, 10.80, 11.20, 10.70, 11.10, 100000, 12.00, 9.70),
            # 日+4：触及止盈点 12.00 -> 止盈卖出
            (4, 11.20, 12.20, 11.10, 12.05, 100000, 12.30, 10.00),
        ])

        ma_config = MAFilterConfig(
            enable_ma_cross_filter=True,
            ma_short_period=2,
            ma_long_period=4,
            enable_ma_exit=True,
            enable_stop_loss=False,
            enable_timeout_exit=False,
        )

        for engine, svc in [('custom', BacktestService()), ('backtrader', BacktraderBacktestService())]:
            res = svc.run_backtest(
                strategy_name=f'{engine}_dual_ma_tp',
                start_date=self.signal_date,
                end_date=self.signal_date + timedelta(days=4),
                initial_capital=Decimal('1000000'),
                capital_per_stock_ratio=Decimal('0.1'),
                buy_timeout_days=5,
                hold_timeout_days=2,
                ma_config=ma_config,
            )
            self.assertEqual(res['status'], 'SUCCESS')
            bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
            self.assertEqual(bt_obj.total_trades, 1)
            trade = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)
            self.assertEqual(trade.buy_date, self.signal_date + timedelta(days=1))
            self.assertEqual(trade.sell_date, self.signal_date + timedelta(days=4))
            self.assertEqual(trade.sell_price, Decimal('12.00'))
            self.assertEqual(trade.sell_reason, 'take_profit')


class LimitBreakMAFilterTests(TestCase):
    databases = {'default', 'mysql'}

    def test_limit_break_ma_filter_and_ma_exit(self):
        """连续涨停策略接入单均线过滤与均线破位开盘卖出"""
        base = date(2024, 5, 1)
        # 构造 10 个交易日：
        # 0..3: 基准震荡 (close=10.0, high=10.2) -> 场景B买点为首板前3日最高价 10.2
        # 4, 5: 连续2日涨停 (up_limit=1, close=11.0, 12.1)
        # 6, 7: 连续2日阴线下跌 (close=11.5, 10.8) -> 日7收盘确认形态，target_buy_price = 10.2
        #       日7收盘时 MA3=(12.1+11.5+10.8)/3 = 11.47 -> 10.8 < 11.47（未在均线上）
        # 8: 盘中最低 10.0 触及 10.2，但因 T-1 (日7) 未在 MA3 上 -> 拦截不买！收盘反弹至 11.8 -> MA3=(11.5+10.8+11.8)/3=11.37 -> 11.8 > 11.37
        # 9: 开盘前 T-1 (日8) 满足 MA3 -> 盘中最低 10.1 触及 10.2 成交！收盘跌至 10.0 -> MA3=(10.8+11.8+10.0)/3=10.87 -> 10.0 < 10.87（破位）
        # 10: T-1 (日9) 破位且满足 T+1 -> 开盘价 9.90 卖出，sell_reason='ma_exit'
        rows = [
            (0, 10.0, 10.2, 9.9, 10.0, 100000, 0, 11.0, 9.0),
            (1, 10.0, 10.2, 9.9, 10.0, 100000, 0, 11.0, 9.0),
            (2, 10.0, 10.2, 9.9, 10.0, 100000, 0, 11.0, 9.0),
            (3, 10.0, 10.2, 9.9, 10.0, 100000, 0, 11.0, 9.0),
            (4, 10.5, 11.0, 10.5, 11.0, 100000, 1, 11.0, 9.0),
            (5, 11.5, 12.1, 11.5, 12.1, 100000, 1, 12.1, 9.9),
            (6, 12.0, 12.0, 11.4, 11.5, 100000, 0, 13.3, 10.9),
            (7, 11.4, 11.4, 10.7, 10.8, 100000, 0, 12.6, 10.3),
            (8, 10.8, 11.9, 10.0, 11.8, 100000, 0, 11.9, 9.7),
            (9, 11.5, 11.6, 10.1, 10.0, 100000, 0, 12.9, 10.6),
            (10, 9.9, 11.0, 9.8, 10.8, 100000, 0, 11.0, 9.0),
        ]
        df = pd.DataFrame(
            [
                {
                    'open': r[1], 'high': r[2], 'low': r[3], 'close': r[4],
                    'volume': r[5], 'up_limit': r[6], 'limit_up_price': r[7], 'limit_down_price': r[8],
                }
                for r in rows
            ],
            index=pd.to_datetime([base + timedelta(days=r[0]) for r in rows]),
        )
        df.index.name = 'trade_date'

        ma_config = MAFilterConfig(
            enable_ma_price_filter=True,
            ma_price_period=3,
            ma_type='sma',
            enable_ma_exit=True,
            enable_stop_loss=False,
            enable_timeout_exit=False,
        )

        with patch(
            'backtest.services.backtrader_service.OracleDataService.get_batch_stock_daily_data',
            return_value={'600030.SH': df},
        ):
            res = BacktraderBacktestService().run_limit_break_backtest(
                strategy_name='lb_ma_exit',
                start_date=base + timedelta(days=4),
                end_date=base + timedelta(days=10),
                initial_capital=Decimal('1000000'),
                stock_ids=['600030.SH'],
                lookback_days=3,
                position_pct=0.1,
                data_source='oracle',
                ma_config=ma_config,
            )

        self.assertEqual(res['status'], 'SUCCESS')
        bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
        self.assertEqual(bt_obj.total_trades, 1)
        trade = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)
        self.assertEqual(trade.buy_date, base + timedelta(days=9))
        self.assertEqual(trade.buy_price, Decimal('10.20'))
        self.assertEqual(trade.sell_date, base + timedelta(days=10))
        self.assertEqual(trade.sell_price, Decimal('9.90'))
        self.assertEqual(trade.sell_reason, 'ma_exit')


class MAFilterSerializerAndTaskTests(TestCase):
    databases = {'default', 'mysql'}

    def test_serializer_defaults_and_validation(self):
        s_default = BacktestParamsSerializer(data={})
        self.assertTrue(s_default.is_valid(), s_default.errors)
        self.assertFalse(s_default.validated_data['enable_ma_price_filter'])
        self.assertEqual(s_default.validated_data['ma_price_period'], 30)
        self.assertFalse(s_default.validated_data['enable_ma_cross_filter'])
        self.assertEqual(s_default.validated_data['ma_short_period'], 18)
        self.assertEqual(s_default.validated_data['ma_long_period'], 60)
        self.assertEqual(s_default.validated_data['ma_logic'], 'and')
        self.assertEqual(s_default.validated_data['ma_type'], 'sma')
        self.assertIsNone(s_default.validated_data['enable_ma_exit'])
        self.assertTrue(s_default.validated_data['enable_stop_loss'])
        self.assertTrue(s_default.validated_data['enable_timeout_exit'])

        s_bad = BacktestParamsSerializer(data={
            'enable_ma_cross_filter': True,
            'ma_short_period': 60,
            'ma_long_period': 30,
        })
        self.assertFalse(s_bad.is_valid())

    def test_tradelog_ma_exit_display_and_task_forwarding(self):
        bt = PortfolioBacktest.objects.using('mysql').create(
            strategy_name='ma_display_test',
            start_date=date(2024, 1, 1),
            end_date=date(2024, 2, 1),
            initial_capital=Decimal('100000'),
            capital_per_stock_ratio=Decimal('0.1'),
        )
        log = TradeLog.objects.using('mysql').create(
            portfolio_backtest=bt,
            stock_code='600000.SH',
            buy_date=date(2024, 1, 2),
            buy_price=Decimal('10.00'),
            sell_date=date(2024, 1, 5),
            sell_price=Decimal('9.80'),
            sell_reason='ma_exit',
            quantity=1000,
            profit=Decimal('-215.00'),
            return_rate=Decimal('-0.0215'),
        )
        data = TradeLogSerializer(log).data
        self.assertEqual(data['sell_reason'], 'ma_exit')
        self.assertEqual(data['sell_reason_display'], '均线破位')

        with patch('backtest.tasks.BacktraderBacktestService.run_backtest', return_value={'status': 'SUCCESS', 'metrics': {}}) as mock_run, \
             patch('backtest.tasks.send_telegram_message'):
            run_portfolio_backtest(
                filters={
                    'strategy_name': 'ma_task_test',
                    'strategy_type': '龙回头',
                    'start_date': '2024-01-01',
                    'end_date': '2024-02-01',
                },
                backtest_params={
                    'total_capital': 1000000,
                    'capital_per_stock_ratio': 0.1,
                    'use_backtrader': True,
                    'enable_ma_price_filter': True,
                    'ma_price_period': 30,
                    'enable_ma_cross_filter': True,
                    'ma_short_period': 18,
                    'ma_long_period': 60,
                    'ma_logic': 'or',
                    'ma_type': 'ema',
                    'enable_stop_loss': False,
                    'enable_timeout_exit': False,
                },
            )
            mock_run.assert_called_once()
            passed_cfg = mock_run.call_args.kwargs['ma_config']
            self.assertIsInstance(passed_cfg, MAFilterConfig)
            self.assertTrue(passed_cfg.enable_ma_price_filter)
            self.assertTrue(passed_cfg.enable_ma_cross_filter)
            self.assertEqual(passed_cfg.ma_logic, 'or')
            self.assertEqual(passed_cfg.ma_type, 'ema')
            self.assertTrue(passed_cfg.should_ma_exit)
            self.assertFalse(passed_cfg.enable_stop_loss)
            self.assertFalse(passed_cfg.enable_timeout_exit)
