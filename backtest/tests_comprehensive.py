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
            # 扣足双边 0.03% 佣金 + 0.05% 印花税后，10% 止盈净收益率应约为 9.88%（而非少收100倍佣金时的 9.93%）
            self.assertLess(tr.return_rate, Decimal('0.0990'))
            self.assertGreater(tr.return_rate, Decimal('0.0985'))

    def test_china_stock_commission_percabs_exact_fees(self):
        """验证 ChinaStockCommission 在 COMM_PERC 模式下设置 percabs=True，不将佣金率除以 100"""
        from backtest.bt_common import ChinaStockCommission

        comm_info = ChinaStockCommission(commission=0.0003, stamp_duty=0.0005, min_commission=5.0)
        # 10万元买入：佣金 = 30元（不是最低5元）
        self.assertAlmostEqual(comm_info._getcommission(10000, 10.0, False), 30.0, places=6)
        # 11万元卖出：佣金 33元 + 印花税 55元 = 88元（不是 5 + 55 = 60元）
        self.assertAlmostEqual(comm_info._getcommission(-10000, 11.0, False), 88.0, places=6)
        # 1000元小额买入：触发最低5元佣金
        self.assertAlmostEqual(comm_info._getcommission(100, 10.0, False), 5.0, places=6)

    def test_limit_break_excludes_warmup_and_truncates_at_end_date(self):
        """验证连续涨停净值曲线不包含 start_date 前预热日，且所有交易与净值严格截断于 end_date"""
        import backtrader as bt
        from backtest.bt_common import AStockBroker, ChinaStockCommission
        from backtest.data_feeds import LimitBreakDataFeed
        from backtest.strategies_limit_break import LimitBreakStrategy

        st = _create_stock('600021.SH', '上海电力')
        anchor = date(2024, 4, 1)
        start_date = anchor + timedelta(days=15)
        end_date = anchor + timedelta(days=17)

        PolicyDetails.objects.create(
            stock=st,
            date=start_date,
            first_buy_point=Decimal('10.00'),
            stop_loss_point=Decimal('9.00'),
            take_profit_point=Decimal('12.00'),
            strategy_type='龙回头',
            current_status='L',
        )

        bars = []
        # Day 0..11: 12 天预热震荡（high=10.50 -> 场景A买点=10.50）
        for d in range(12):
            bars.append((d, 10.0, 10.50, 9.80, 10.0, 100000, 11.0, 9.0))
        # Day 12, 13: 连续2天涨停（位于 start_date 前，依赖预热数据识别）
        bars.append((12, 10.0, 11.0, 10.0, 11.0, 200000, 11.0, 9.0))
        bars.append((13, 11.0, 12.1, 11.0, 12.1, 200000, 12.1, 9.9))
        # Day 14, 15(start_date): 连续2天阴线下跌 -> 在 start_date 触发形态确认
        bars.append((14, 12.0, 12.0, 11.4, 11.5, 150000, 13.31, 10.89))
        bars.append((15, 11.4, 11.5, 10.8, 10.9, 150000, 12.65, 10.35))
        # Day 16: 回调触及买点 10.50 买入
        bars.append((16, 10.8, 10.9, 10.4, 10.6, 120000, 11.99, 9.81))
        # Day 17(end_date): 未触及止盈/止损，应在 end_date 按收盘价 10.90 期末平仓
        bars.append((17, 10.6, 11.0, 10.5, 10.9, 120000, 11.66, 9.54))
        # Day 18(> end_date): 冲高至 12.00（绝不能在 end_date 之后触发止盈！）
        bars.append((18, 10.9, 12.0, 10.8, 11.8, 150000, 11.99, 9.81))
        _create_bars(st, anchor, bars)

        # 1) 通过服务调用验证
        res = BacktraderBacktestService().run_limit_break_backtest(
            strategy_name='limit_break_strict_window',
            start_date=start_date,
            end_date=end_date,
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
        curve_dates = [pt['date'] for pt in bt_obj.equity_curve]
        self.assertEqual(curve_dates[0], start_date.strftime('%Y-%m-%d'))
        self.assertEqual(curve_dates[-1], end_date.strftime('%Y-%m-%d'))
        self.assertEqual(len(curve_dates), 3)

        trades = list(TradeLog.objects.using('mysql').filter(portfolio_backtest=bt_obj))
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].buy_date, anchor + timedelta(days=16))
        self.assertEqual(trades[0].sell_date, end_date)
        self.assertEqual(trades[0].sell_reason, 'end_of_backtest')

        # 2) 直接向 LimitBreakStrategy 喂入包含 end_date 之后 bar 的数据，策略自身也必须严格截断
        df_rows = []
        for offset, o, h, l, c, vol, up_l, dn_l in bars:
            df_rows.append({
                'trade_date': pd.Timestamp(anchor + timedelta(days=offset)),
                'open': o, 'high': h, 'low': l, 'close': c, 'volume': vol,
                'up_limit': 1 if abs(c - up_l) < 1e-4 else 0,
                'limit_up_price': up_l, 'limit_down_price': dn_l,
            })
        full_df = pd.DataFrame(df_rows).set_index('trade_date')

        cerebro = bt.Cerebro(cheat_on_open=True)
        cerebro.setbroker(AStockBroker())
        cerebro.broker.setcash(1000000.0)
        cerebro.broker.addcommissioninfo(ChinaStockCommission())
        cerebro.adddata(LimitBreakDataFeed(dataname=full_df), name='600021.SH')
        cerebro.addstrategy(
            LimitBreakStrategy,
            profit_target=0.10,
            stop_loss=0.05,
            max_hold_days=30,
            lookback_days=10,
            position_pct=0.10,
            start_date=start_date,
            end_date=end_date,
        )
        strat = cerebro.run()[0]
        self.assertEqual([d['date'] for d in strat.daily_values], [start_date, anchor + timedelta(days=16), end_date])
        self.assertEqual(len(strat.trades_record), 1)
        self.assertEqual(strat.trades_record[0]['sell_date'], end_date)
        self.assertEqual(strat.trades_record[0]['sell_reason'], 'end_of_backtest')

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


class RecursivePointsAndDynamicTakeProfitTests(TestCase):
    databases = {'default', 'mysql'}

    def test_calculate_price_points_no_limit_uses_3days_and_with_limit_recurses(self):
        """验证 15 天内无涨停取前 3 天最高价；15 天内有涨停递归跳过嵌套涨停窗口"""
        from basic.utils import StockDataFetcher

        fetcher = StockDataFetcher.__new__(StockDataFetcher)

        # 场景1：15天内无涨停，前14天有高价 6.70，但前3天最高价只有 6.12
        st1 = _create_stock('000679.SZ', '测试股1')
        base = date(2024, 7, 1)
        bars_no_limit = []
        for d in range(15):
            high_p = 6.70 if d == 1 else (6.12 if d == 14 else 6.02)
            bars_no_limit.append((d, 6.00, high_p, 5.80, 5.95, 10000, 6.60, 5.40))
        _create_bars(st1, base, bars_no_limit)

        hist1 = list(StockDailyData.objects.filter(stock=st1).order_by('-trade_date')[:15])
        pts1 = fetcher.calculate_price_points(hist1)
        self.assertEqual(pts1['max_high'], 6.12)

        # 场景2：15天内有涨停(d=12)，且其前3天(d=9,10,11)中 d=10 又涨停，必须继续递归到 d=7,8,9? -> d=7,8,9 中无涨停则跳过 d=10 取 d=7,8,9 最高价
        st2 = _create_stock('000680.SZ', '测试股2')
        bars_recursive = []
        for d in range(16):
            if d == 12:
                bars_recursive.append((d, 6.50, 7.15, 6.50, 7.15, 20000, 7.15, 5.85))  # 15天内最近涨停
            elif d == 10:
                bars_recursive.append((d, 6.20, 6.82, 6.20, 6.82, 20000, 6.82, 5.58))  # 递归遇到的更早涨停
            elif d == 8:
                bars_recursive.append((d, 5.90, 6.25, 5.85, 6.10, 15000, 6.71, 5.49))  # 最终无涨停3日窗口最高 6.25
            else:
                bars_recursive.append((d, 5.80, 6.05, 5.75, 5.95, 15000, 6.60, 5.40))
        _create_bars(st2, base, bars_recursive)

        hist2 = list(StockDailyData.objects.filter(stock=st2).order_by('-trade_date')[:15])
        pts2 = fetcher.calculate_price_points(hist2)
        self.assertEqual(pts2['max_high'], 6.25)

    def test_dynamic_take_profit_linked_to_actual_fill_price(self):
        """低开按实际成交价 5.87 买入时，止盈线按原目标比例联动至 6.31 而非死守 6.58/7.20"""
        st = _create_stock('000681.SZ', '动态止盈股')
        sig_date = date(2024, 8, 1)
        PolicyDetails.objects.create(
            stock=st,
            date=sig_date,
            first_buy_point=Decimal('6.70'),
            stop_loss_point=Decimal('5.36'),
            take_profit_point=Decimal('7.20'),
            strategy_type='龙回头',
            current_status='L',
        )
        _create_bars(st, sig_date, [
            (0, 6.21, 6.23, 5.91, 5.91, 100000, 7.23, 5.91),
            # 次日低开 5.87 买入
            (1, 5.87, 6.28, 5.87, 6.21, 100000, 6.50, 5.32),
            # T+1 冲高至 6.43 >= 6.31 (5.87 * 7.20 / 6.70)，动态止盈触发！
            (2, 6.21, 6.43, 6.16, 6.40, 100000, 6.83, 5.59),
            (3, 6.40, 6.45, 6.30, 6.35, 100000, 7.04, 5.76),
        ])

        for use_bt in (False, True):
            svc = BacktraderBacktestService() if use_bt else BacktestService()
            res = svc.run_backtest(
                strategy_name=f'dynamic_tp_{use_bt}',
                start_date=sig_date,
                end_date=sig_date + timedelta(days=3),
                initial_capital=Decimal('1000000'),
                capital_per_stock_ratio=Decimal('0.1'),
                buy_timeout_days=5,
                hold_timeout_days=60,
            )
            bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
            self.assertEqual(bt_obj.total_trades, 1)
            tr = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)
            self.assertEqual(tr.buy_price, Decimal('5.87'))
            self.assertEqual(tr.sell_price, Decimal('6.31'))
            self.assertEqual(tr.sell_reason, 'take_profit')

    def test_limit_break_default_lookback_is_15(self):
        from backtest.strategies_limit_break import LimitBreakStrategy
        self.assertEqual(LimitBreakStrategy.params.lookback_days, 15)

    def test_calculate_price_points_multi_recursion_and_zero_up_limit_guard(self):
        """连续涨停多层递归跳过，且 up_limit=0 不会误判为涨停"""
        from basic.utils import StockDataFetcher

        fetcher = StockDataFetcher.__new__(StockDataFetcher)
        st = _create_stock('000682.SZ', '多层递归股')
        base = date(2024, 9, 1)
        bars = []
        # d=14..0: d=14(6.00) 无涨停; d=13 涨停; d=11,12 连续涨停; d=9 涨停; d=6,7,8 无涨停(最高6.33)
        # 且 d=10 up_limit=0, close=0 模拟脏数据，不应误判为涨停
        for d in range(16):
            if d == 13:
                bars.append((d, 6.50, 7.15, 6.50, 7.15, 20000, 7.15, 5.85))
            elif d == 12:
                bars.append((d, 6.30, 6.80, 6.30, 6.80, 20000, 6.80, 5.50))
            elif d == 11:
                bars.append((d, 6.10, 6.50, 6.10, 6.50, 20000, 6.50, 5.30))
            elif d == 10:
                bars.append((d, 5.90, 6.10, 5.85, 0.00, 10000, 0.00, 0.00))
            elif d == 9:
                bars.append((d, 5.80, 6.40, 5.80, 6.40, 20000, 6.40, 5.20))
            elif d == 7:
                bars.append((d, 5.90, 6.33, 5.85, 6.15, 15000, 6.80, 5.50))
            else:
                bars.append((d, 5.80, 6.00, 5.75, 5.90, 15000, 6.60, 5.40))
        _create_bars(st, base, bars)

        hist = list(StockDailyData.objects.filter(stock=st).order_by('-trade_date')[:15])
        pts = fetcher.calculate_price_points(hist)
        self.assertEqual(pts['max_high'], 6.33)

    def test_track_active_signals_and_utils_dynamic_take_profit(self):
        """track_active_signals 与 analyze_trading_signals 均按实际买入价动态联动止盈"""
        from basic.services.strategy_service import StrategyService
        from basic.utils import StockDataFetcher

        st1 = _create_stock('000683.SZ', '跟踪动态止盈1')
        st2 = _create_stock('000684.SZ', '跟踪动态止盈2')
        sig_date = date(2024, 10, 1)

        p1 = PolicyDetails.objects.create(
            stock=st1,
            date=sig_date,
            first_buy_point=Decimal('10.00'),
            second_buy_point=Decimal('9.00'),
            stop_loss_point=Decimal('8.00'),
            take_profit_point=Decimal('11.00'),  # 1.10x
            strategy_type='龙回头',
            current_status='L',
        )
        for st in (st1, st2):
            _create_bars(st, sig_date, [
                (0, 10.20, 10.40, 10.10, 10.30, 100000, 11.30, 9.20),
                # 次日低开 9.00 买入 -> 动态止盈线 = 9.00 * 1.10 = 9.90
                (1, 9.00, 9.50, 8.95, 9.40, 100000, 11.30, 8.80),
                # T+1 最高 9.95 >= 9.90（远低于原 11.00），应触发动态止盈
                (2, 9.45, 9.95, 9.40, 9.85, 100000, 10.34, 8.46),
            ])

        summary = StrategyService().track_active_signals(as_of_date=sig_date + timedelta(days=2))
        self.assertEqual(summary['succeeded'], 1)
        p1.refresh_from_db()
        self.assertEqual(p1.current_status, 'S')
        self.assertEqual(p1.holding_price, Decimal('9.00'))
        self.assertEqual(p1.take_profit_time, sig_date + timedelta(days=2))

        # p2 通过 analyze_trading_signals 触发动态止盈
        p2 = PolicyDetails.objects.create(
            stock=st2,
            date=sig_date,
            first_buy_point=Decimal('10.00'),
            second_buy_point=Decimal('8.50'),
            stop_loss_point=Decimal('8.00'),
            take_profit_point=Decimal('11.00'),  # 1.10x
            strategy_type='龙回头',
            current_status='L',
        )
        res = StockDataFetcher.__new__(StockDataFetcher).analyze_trading_signals(
            start_date=sig_date.strftime('%Y-%m-%d'),
            end_date=sig_date.strftime('%Y-%m-%d'),
        )
        self.assertEqual(res['status'], 'success')
        p2.refresh_from_db()
        self.assertEqual(p2.current_status, 'S')
        self.assertEqual(p2.holding_price, Decimal('9.00'))
        self.assertEqual(p2.take_profit_point, Decimal('9.90'))

    def test_dynamic_take_profit_gap_up_and_slippage(self):
        """跳空高开超过动态止盈线时按开盘价成交，且含滑点时止盈按滑点后实际成交价联动"""
        st = _create_stock('000685.SZ', '跳空滑点股')
        sig_date = date(2024, 11, 1)
        PolicyDetails.objects.create(
            stock=st,
            date=sig_date,
            first_buy_point=Decimal('10.00'),
            stop_loss_point=Decimal('8.00'),
            take_profit_point=Decimal('11.00'),  # 1.10x
            strategy_type='龙回头',
            current_status='L',
        )
        _create_bars(st, sig_date, [
            (0, 10.20, 10.30, 10.10, 10.25, 100000, 11.20, 9.20),
            # T+1 低开 9.00 买入；若 slippage=0.01，实际成交价 9.09，动态止盈 = round(9.09 * 1.10, 2) = 10.00
            (1, 9.00, 9.50, 8.95, 9.40, 100000, 11.20, 8.80),
            # T+2 跳空高开 10.20 >= 10.00，按开盘价 10.20（扣滑点）成交
            (2, 10.20, 10.40, 10.05, 10.30, 100000, 10.34, 8.46),
        ])

        for use_bt in (False, True):
            svc = BacktraderBacktestService() if use_bt else BacktestService()
            res = svc.run_backtest(
                strategy_name=f'dynamic_tp_gap_{use_bt}',
                start_date=sig_date,
                end_date=sig_date + timedelta(days=2),
                initial_capital=Decimal('1000000'),
                capital_per_stock_ratio=Decimal('0.1'),
                buy_timeout_days=5,
                hold_timeout_days=60,
                slippage=0.01,
            )
            bt_obj = PortfolioBacktest.objects.using('mysql').get(id=res['result_id'])
            self.assertEqual(bt_obj.total_trades, 1)
            tr = TradeLog.objects.using('mysql').get(portfolio_backtest=bt_obj)
            self.assertEqual(tr.buy_price, Decimal('9.09'))
            self.assertEqual(tr.sell_reason, 'take_profit')
            self.assertGreaterEqual(tr.sell_price, Decimal('10.00'))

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
