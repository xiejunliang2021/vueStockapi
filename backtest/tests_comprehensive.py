"""
全面测试 P0 / P1 / P2 修复：
- 消除未来函数与 buy_timeout_days 窗口
- 严格 T+1、止损优先、涨跌停/停牌拦截、印花税与最低5元佣金、期末强平
- 连续涨停单 Cerebro 共享资金池多标的回测
- Oracle ORA-01795 分片与股票池过滤
- 回测只读不污染 PolicyDetails + 独立信号跟踪器
- API 序列化、任务状态查询、权限校验、TG 通知修复
"""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pandas as pd
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from backtest.models import PortfolioBacktest, TradeLog
from backtest.services.backtest_service import BacktestService
from backtest.services.backtrader_service import BacktraderBacktestService
from backtest.services.oracle_data_service import OracleDataService
from backtest.services.tushare_data_service import TushareDataService
from backtest.tasks import run_portfolio_backtest
from basic.models import Code, PolicyDetails, StockDailyData

User = get_user_model()


def _create_stock(ts_code, name='测试股票', market='主板'):
    symbol = ts_code.split('.')[0]
    return Code.objects.create(
        ts_code=ts_code,
        symbol=symbol,
        name=name,
        area='上海',
        industry='综合',
        market=market,
        list_status='L',
        list_date='2010-01-01',
    )


def _create_bars(stock, start_date, bars):
    """bars: list of (day_offset, open, high, low, close, volume, up_limit, down_limit)"""
    for offset, o, h, l, c, vol, up_l, dn_l in bars:
        StockDailyData.objects.create(
            stock=stock,
            trade_date=start_date + timedelta(days=offset),
            open=Decimal(str(o)),
            high=Decimal(str(h)),
            low=Decimal(str(l)),
            close=Decimal(str(c)),
            volume=vol,
            amount=Decimal(str(c * vol * 100)),
            up_limit=Decimal(str(up_l)),
            down_limit=Decimal(str(dn_l)),
        )


class QuantRulesAndNoLookaheadTests(TestCase):
    databases = {'default', 'mysql'}

    def setUp(self):
        self.stock = _create_stock('600010.SH', '包钢股份')
        self.signal_date = date(2024, 3, 1)
        self.policy = PolicyDetails.objects.create(
            stock=self.stock,
            date=self.signal_date,
            first_buy_point=Decimal('10.00'),
            stop_loss_point=Decimal('9.00'),
            take_profit_point=Decimal('11.50'),
            strategy_type='龙回头',
            current_status='L',
        )

    def test_no_lookahead_and_buy_timeout_window(self):
        """T0 当日触价不得买入；T+3 在窗口内应成交；T+8 超窗不得成交"""
        _create_bars(self.stock, self.signal_date, [
            # T0 信号日最低 9.50（如果存在未来函数会误买）
            (0, 10.50, 10.80, 9.50, 10.40, 100000, 11.50, 9.40),
            # T+1, T+2 未触及 10.00
            (1, 10.40, 10.60, 10.20, 10.50, 100000, 11.55, 9.45),
            (2, 10.50, 10.70, 10.10, 10.30, 100000, 11.55, 9.45),
            # T+3 触及 10.00 买入（同时当日高点 12.00 触及止盈，但受 T+1 限制当天不得卖出！）
            (3, 10.30, 12.00, 9.95, 11.40, 100000, 12.50, 9.30),
            # T+4 同时穿透止盈 11.50 和止损 9.00 -> 必须优先判止损，按 9.00 成交
            (4, 10.80, 11.80, 8.80, 11.40, 100000, 12.50, 8.50),
            (5, 11.40, 11.60, 11.20, 11.50, 100000, 12.50, 10.20),
        ])

        for use_bt in (False, True):
            if use_bt:
                res = BacktraderBacktestService().run_backtest(
                    strategy_name='bt_no_lookahead',
                    start_date=self.signal_date,
                    end_date=self.signal_date + timedelta(days=5),
                    initial_capital=Decimal('1000000'),
                    capital_per_stock_ratio=Decimal('0.1'),
                    buy_timeout_days=5,
                    hold_timeout_days=60,
                )
            else:
                res = BacktestService().run_backtest(
                    strategy_name='custom_no_lookahead',
                    start_date=self.signal_date,
                    end_date=self.signal_date + timedelta(days=5),
                    initial_capital=Decimal('1000000'),
                    capital_per_stock_ratio=Decimal('0.1'),
                    buy_timeout_days=5,
                    hold_timeout_days=60,
                )

            self.assertEqual(res['status'], 'SUCCESS')
            bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
            self.assertEqual(bt_obj.total_trades, 1)
            trade = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)

            # 必须在 T+3 买入，而非 T0
            self.assertEqual(trade.buy_date, self.signal_date + timedelta(days=3))
            self.assertEqual(trade.buy_price, Decimal('10.00'))
            # T+3 不得当日卖出（T+1），T+4 同时触及止损止盈必须判 stop_loss
            self.assertEqual(trade.sell_date, self.signal_date + timedelta(days=4))
            self.assertEqual(trade.sell_price, Decimal('9.00'))
            self.assertEqual(trade.sell_reason, 'stop_loss')
            self.assertEqual(trade.quantity % 100, 0)
            self.assertGreater(trade.quantity, 0)
            # 含印花税与佣金，亏损应略大于 10%
            self.assertLess(trade.return_rate, Decimal('-0.10'))

            # 回测必须纯只读，不能修改 PolicyDetails 状态
            self.policy.refresh_from_db()
            self.assertEqual(self.policy.current_status, 'L')
            self.assertIsNone(self.policy.first_buy_time)

    def test_buy_timeout_expired_skips_trade(self):
        """超出 buy_timeout_days 才触及买点不得买入"""
        _create_bars(self.stock, self.signal_date, [
            (0, 10.50, 10.60, 10.20, 10.40, 100000, 11.50, 9.40),
            (1, 10.40, 10.60, 10.20, 10.50, 100000, 11.55, 9.45),
            (5, 10.40, 10.60, 9.50, 10.30, 100000, 11.55, 9.45),
        ])
        res = BacktraderBacktestService().run_backtest(
            strategy_name='bt_expired',
            start_date=self.signal_date,
            end_date=self.signal_date + timedelta(days=5),
            initial_capital=Decimal('1000000'),
            capital_per_stock_ratio=Decimal('0.1'),
            buy_timeout_days=3,
        )
        bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
        self.assertEqual(bt_obj.total_trades, 0)

    def test_limit_up_and_suspended_block_and_end_of_backtest_close(self):
        """一字涨停不得买入；停牌不得买入；期末未平仓强平并对齐账实"""
        _create_bars(self.stock, self.signal_date, [
            (0, 10.20, 10.30, 10.10, 10.20, 100000, 11.22, 9.18),
            # T+1 一字涨停（即使买点设为高价也不应成交；这里设低买点测试 T+2 停牌和 T+3 可买）
            (1, 10.00, 10.00, 10.00, 10.00, 100000, 10.00, 8.20),
            # T+2 停牌（volume=0）
            (2, 10.00, 10.00, 10.00, 10.00, 0, 11.00, 9.00),
            # T+3 正常可买（低开 9.80 按开盘价 9.80 成交）
            (3, 9.80, 10.10, 9.75, 10.05, 100000, 11.00, 9.00),
            # T+4 未触及止盈止损且到达期末，强制按收盘价 10.40 平仓
            (4, 10.10, 10.50, 10.05, 10.40, 100000, 11.06, 9.05),
        ])

        for use_bt in (False, True):
            svc = BacktraderBacktestService() if use_bt else BacktestService()
            res = svc.run_backtest(
                strategy_name=f'tradability_{use_bt}',
                start_date=self.signal_date,
                end_date=self.signal_date + timedelta(days=4),
                initial_capital=Decimal('1000000'),
                capital_per_stock_ratio=Decimal('0.1'),
                buy_timeout_days=5,
                hold_timeout_days=60,
            )
            bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
            self.assertEqual(bt_obj.total_trades, 1)
            trade = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)
            # 跳过 T+1 一字涨停和 T+2 停牌，在 T+3 低开按 9.80 成交
            self.assertEqual(trade.buy_date, self.signal_date + timedelta(days=3))
            self.assertEqual(trade.buy_price, Decimal('9.80'))
            # 期末强平
            self.assertEqual(trade.sell_date, self.signal_date + timedelta(days=4))
            self.assertEqual(trade.sell_price, Decimal('10.40'))
            self.assertEqual(trade.sell_reason, 'end_of_backtest')
            # 单笔净盈利应等于组合总盈利（仅此一笔交易）
            self.assertAlmostEqual(float(trade.profit), float(bt_obj.total_profit), delta=1.0)


class LimitBreakPortfolioAndDataTests(TestCase):
    databases = {'default', 'mysql'}

    def test_limit_break_shared_portfolio_no_pseudo_multiplication(self):
        """连续涨停多票共享单份 initial_capital，不再把本金乘以 N 倍，且数量/持仓天数非零"""
        s1 = _create_stock('600020.SH', '中原高速')
        s2 = _create_stock('000002.SZ', '万科A')
        anchor = date(2024, 4, 1)

        for st in (s1, s2):
            PolicyDetails.objects.create(
                stock=st,
                date=anchor + timedelta(days=15),
                first_buy_point=Decimal('10.00'),
                stop_loss_point=Decimal('9.00'),
                take_profit_point=Decimal('12.00'),
                strategy_type='龙回头',
                current_status='L',
            )
            bars = []
            # 12 天基础震荡（high=10.50 -> 场景A买点=10.50）
            for d in range(12):
                bars.append((d, 10.0, 10.50, 9.80, 10.0, 100000, 11.0, 9.0))
            # Day 12, 13: 连续2天涨停
            bars.append((12, 10.0, 11.0, 10.0, 11.0, 200000, 11.0, 9.0))
            bars.append((13, 11.0, 12.1, 11.0, 12.1, 200000, 12.1, 9.9))
            # Day 14, 15: 连续2天阴线下跌（触发形态确认，买点=前3日最高=10.50）
            bars.append((14, 12.0, 12.0, 11.4, 11.5, 150000, 13.31, 10.89))
            bars.append((15, 11.4, 11.5, 10.8, 10.9, 150000, 12.65, 10.35))
            # Day 16: 回调触及买点 10.50 买入
            bars.append((16, 10.8, 10.9, 10.4, 10.6, 120000, 11.99, 9.81))
            # Day 17: 仍在持仓中
            bars.append((17, 10.6, 11.0, 10.5, 10.9, 120000, 11.66, 9.54))
            # Day 18: 冲高触发 10% 止盈 (>= 10.50 * 1.10 = 11.55)
            bars.append((18, 10.9, 11.7, 10.8, 11.6, 150000, 11.99, 9.81))
            _create_bars(st, anchor, bars)

        res = BacktraderBacktestService().run_limit_break_backtest(
            strategy_name='limit_break_shared',
            start_date=anchor + timedelta(days=10),
            end_date=anchor + timedelta(days=20),
            initial_capital=Decimal('1000000'),
            position_pct=0.10,
            profit_target=0.10,
            stop_loss=0.05,
            max_hold_days=30,
            lookback_days=10,
            data_source='oracle',
        )
        self.assertEqual(res['status'], 'SUCCESS')
        bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
        # 初始资金必须是 100 万，绝不是 200 万
        self.assertEqual(bt_obj.initial_capital, Decimal('1000000.00'))
        self.assertEqual(bt_obj.total_trades, 2)
        self.assertGreater(len(bt_obj.equity_curve), 0)

        for tr in TradeLog.objects.using('mysql').filter(portfolio_backtest=bt_obj):
            self.assertGreater(tr.quantity, 0)
            self.assertEqual(tr.quantity % 100, 0)
            self.assertGreater(tr.hold_days, 0)
            self.assertNotEqual(tr.return_rate, Decimal('0'))
            self.assertEqual(tr.sell_reason, 'take_profit')

    def test_oracle_ora_01795_chunking_and_board_exclusion(self):
        """验证 > 1000 只股票不会触发 ORA-01795，且 300/301/688/.BJ/ST 正确过滤"""
        from basic.services.strategy_service import StrategyService

        _create_stock('600000.SH', '浦发银行', '主板')
        _create_stock('300001.SZ', '特锐德', '创业板')
        _create_stock('301001.SZ', '凯盛新材', '创业板')
        _create_stock('688001.SH', '华兴源创', '科创板')
        _create_stock('430047.BJ', '诺思兰德', '北交所')
        _create_stock('600001.SH', '*ST测试', '主板')

        sig_date = date(2024, 5, 10)
        for code in Code.objects.all():
            PolicyDetails.objects.create(
                stock=code,
                date=sig_date,
                first_buy_point=Decimal('10.00'),
                stop_loss_point=Decimal('9.00'),
                take_profit_point=Decimal('11.00'),
                strategy_type='龙回头',
                current_status='L',
            )
        StockDailyData.objects.create(
            stock=Code.objects.get(ts_code='600000.SH'),
            trade_date=sig_date,
            open=Decimal('10.0'),
            high=Decimal('10.2'),
            low=Decimal('9.9'),
            close=Decimal('10.1'),
            volume=10000,
            amount=Decimal('100000'),
            up_limit=Decimal('11.11'),
            down_limit=Decimal('9.09'),
        )

        svc = StrategyService()
        many_codes = ['600000.SH'] + [f'99{i:04d}.SH' for i in range(1200)]
        signals = svc.get_signals_for_backtest(
            start_date=sig_date,
            end_date=sig_date,
            stock_codes=many_codes,
        )
        self.assertEqual([s.stock_code for s in signals], ['600000.SH'])

        price_map = svc.get_price_data(many_codes, sig_date, sig_date)
        self.assertIn(sig_date, price_map)
        self.assertIn('up_limit', price_map[sig_date]['600000.SH'])
        self.assertIn('open', price_map[sig_date]['600000.SH'])

    @patch('backtest.services.tushare_data_service.ts.pro_bar')
    @patch('backtest.services.tushare_data_service.ts.pro_api')
    def test_tushare_uses_pro_bar_qfq_and_stk_limit(self, mock_pro_api, mock_pro_bar):
        """验证 TushareDataService 使用 pro_bar(adj='qfq') 且结合 stk_limit 精确判断涨停"""
        mock_api = MagicMock()
        mock_pro_api.return_value = mock_api
        mock_pro_bar.return_value = pd.DataFrame([
            {
                'ts_code': '688323.SH',
                'trade_date': '20240507',
                'open': 10.00,
                'high': 11.00,
                'low': 9.90,
                'close': 11.00,  # 涨幅10%，科创板非涨停！
                'vol': 50000,
                'adj_factor': 2.0,
            },
            {
                'ts_code': '688323.SH',
                'trade_date': '20240506',
                'open': 9.50,
                'high': 10.00,
                'low': 9.40,
                'close': 10.00,
                'vol': 40000,
                'adj_factor': 2.0,
            },
        ])
        mock_api.stk_limit.return_value = pd.DataFrame([
            {'trade_date': '20240506', 'up_limit': 11.40, 'down_limit': 7.60},
            {'trade_date': '20240507', 'up_limit': 12.00, 'down_limit': 8.00},
        ])

        svc = TushareDataService(token='dummy_token', min_interval=0.0)
        df = svc.get_stock_daily_data(
            stock_id='688323.SH',
            start_date=date(2024, 5, 6),
            end_date=date(2024, 5, 7),
        )
        self.assertIsNotNone(df)
        self.assertTrue(mock_pro_bar.called)
        self.assertEqual(mock_pro_bar.call_args.kwargs['adj'], 'qfq')
        # 科创板涨 10% 绝不能被误判为涨停
        self.assertEqual(int(df.loc[pd.Timestamp('2024-05-07'), 'up_limit']), 0)


class DecouplingAndApiTests(TestCase):
    databases = {'default', 'mysql'}

    def setUp(self):
        self.user1 = User.objects.create_user(username='alice', password='pwd')
        self.user2 = User.objects.create_user(username='bob', password='pwd')
        self.admin = User.objects.create_superuser(username='admin', password='pwd', email='a@b.com')
        self.client = APIClient()

    def test_track_active_signals_unconstrained_and_no_backtest_pollution(self):
        """独立信号跟踪器可一次更新超过10只活跃票，且不写入 PortfolioBacktest"""
        from basic.services.strategy_service import StrategyService

        sig_date = date(2024, 6, 1)
        for idx in range(12):
            st = _create_stock(f'6001{idx:02d}.SH', f'股票{idx}')
            PolicyDetails.objects.create(
                stock=st,
                date=sig_date,
                first_buy_point=Decimal('10.00'),
                stop_loss_point=Decimal('9.00'),
                take_profit_point=Decimal('11.00'),
                strategy_type='龙回头',
                current_status='L',
            )
            _create_bars(st, sig_date, [
                (0, 10.5, 10.6, 10.2, 10.4, 10000, 11.4, 9.4),
                (1, 10.2, 10.3, 9.9, 10.1, 10000, 11.4, 9.4),
                (2, 10.2, 11.1, 10.1, 11.0, 10000, 11.5, 9.4),
            ])

        summary = StrategyService().track_active_signals(as_of_date=sig_date + timedelta(days=2))
        self.assertEqual(summary['total'], 12)
        self.assertEqual(summary['succeeded'], 12)
        self.assertEqual(PolicyDetails.objects.filter(current_status='S').count(), 12)
        # 绝不能向 PortfolioBacktest 塞入记录
        self.assertEqual(PortfolioBacktest.objects.using('mysql').count(), 0)

    def test_api_endpoints_permissions_and_task_notifications(self):
        """验证列表精简、详情接口、任务状态、删除权限及 TG 通知取键修复"""
        bt_record = PortfolioBacktest.objects.using('mysql').create(
            strategy_name='用户A回测',
            task_id='task-123',
            status='SUCCESS',
            engine_type='backtrader',
            strategy_type='龙回头',
            created_by_id=self.user1.id,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 10),
            initial_capital=Decimal('1000000'),
            capital_per_stock_ratio=Decimal('0.1'),
            final_capital=Decimal('1100000'),
            total_profit=Decimal('100000'),
            total_return=Decimal('0.10'),
            equity_curve=[{'date': '2024-01-02', 'value': 1000000.0}],
            params_json={'buy_timeout_days': 10},
            total_trades=1,
        )
        legacy_record = PortfolioBacktest.objects.using('mysql').create(
            strategy_name='历史遗留无归属记录',
            created_by_id=None,
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 10),
            initial_capital=Decimal('1000000'),
            capital_per_stock_ratio=Decimal('0.1'),
        )

        # 1. 列表接口应不包含 trades 与 equity_curve
        self.client.force_authenticate(user=self.user1)
        list_resp = self.client.get('/api/backtest/portfolio/results/')
        self.assertEqual(list_resp.status_code, 200)
        item = list_resp.data['results'][0]
        self.assertNotIn('trades', item)
        self.assertNotIn('equity_curve', item)

        # 2. 详情与任务状态接口
        detail_resp = self.client.get(f'/api/backtest/portfolio/{bt_record.id}/')
        self.assertEqual(detail_resp.status_code, 200)
        self.assertIn('equity_curve', detail_resp.data)
        self.assertIn('params_json', detail_resp.data)

        status_resp = self.client.get('/api/backtest/portfolio/task/task-123/')
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.data['status'], 'SUCCESS')
        self.assertEqual(status_resp.data['result_id'], bt_record.id)

        # 3. 权限校验：user2 不能删 user1 记录，也不能删 legacy_record；admin 可删
        self.client.force_authenticate(user=self.user2)
        self.assertEqual(self.client.delete(f'/api/backtest/portfolio/{bt_record.id}/delete/').status_code, 403)
        self.assertEqual(self.client.delete(f'/api/backtest/portfolio/{legacy_record.id}/delete/').status_code, 403)

        self.client.force_authenticate(user=self.admin)
        self.assertEqual(self.client.delete(f'/api/backtest/portfolio/{legacy_record.id}/delete/').status_code, 200)

        # 4. 非法 db_alias 校验
        self.client.force_authenticate(user=self.user1)
        bad_req = self.client.post(
            '/api/backtest/portfolio/run/',
            data={
                'filters': {'strategy_name': 'bad', 'start_date': '2024-01-01', 'end_date': '2024-01-10'},
                'backtest_params': {'db_alias': 'mysql'},
            },
            format='json',
        )
        self.assertEqual(bad_req.status_code, 400)

    @patch('backtest.tasks.send_telegram_message')
    @patch('backtest.tasks.BacktraderBacktestService.run_backtest')
    def test_celery_task_passes_all_params_and_formats_tg_metrics(self, mock_run, mock_tg):
        """验证 tasks.py 透传 buy_timeout_days/stock_code/slippage，且 TG 正确读取 metrics"""
        mock_run.return_value = {
            'status': 'SUCCESS',
            'result_id': 99,
            'metrics': {
                'total_return': 0.1234,
                'win_rate': 0.75,
                'max_drawdown': 0.045,
                'total_trades': 8,
            },
        }
        mock_tg.return_value = True

        run_portfolio_backtest(
            filters={
                'strategy_name': 'TG测试',
                'strategy_type': '龙回头',
                'stock_code': '600000.SH',
                'start_date': '2024-01-01',
                'end_date': '2024-02-01',
            },
            backtest_params={
                'total_capital': 1000000,
                'capital_per_stock_ratio': 0.1,
                'buy_timeout_days': 7,
                'hold_timeout_days': 45,
                'use_backtrader': True,
                'commission': 0.0003,
                'slippage': 0.001,
            },
        )

        self.assertTrue(mock_run.called)
        kw = mock_run.call_args.kwargs
        self.assertEqual(kw['buy_timeout_days'], 7)
        self.assertEqual(kw['stock_code'], '600000.SH')
        self.assertEqual(kw['slippage'], 0.001)

        tg_text = mock_tg.call_args.args[0]
        self.assertIn('12.34%', tg_text)
        self.assertIn('8次', tg_text)
