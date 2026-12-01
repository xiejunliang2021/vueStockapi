"""
基于Backtrader的回测服务
支持：
1. 龙回头组合回测（DragonTurnBacktraderStrategy）
2. 连续涨停多标的共享资金池组合回测（LimitBreakStrategy）
"""
from datetime import date, timedelta
from decimal import Decimal
import logging
from typing import Dict, List, Optional

import backtrader as bt
import pandas as pd

from basic.services.strategy_service import StrategyService
from ..bt_common import (
    AStockBroker,
    ChinaStockCommission,
    align_dataframes_to_calendar,
    calculate_portfolio_metrics,
    save_backtest_result,
)
from ..data_feeds import AStockPandasData, LimitBreakDataFeed
from ..ma_filter import MAFilterConfig, MAFilterEvaluator
from ..strategies_backtrader import DragonTurnBacktraderStrategy
from ..strategies_limit_break import LimitBreakStrategy
from .oracle_data_service import OracleDataService
from .tushare_data_service import TushareDataService

logger = logging.getLogger(__name__)


class BacktraderBacktestService:
    """基于Backtrader的回测服务（纯只读 Oracle，事务写 MySQL）"""

    def _build_cerebro(self, initial_capital: Decimal, commission: float, slippage: float) -> bt.Cerebro:
        cerebro = bt.Cerebro(cheat_on_open=True)
        cerebro.setbroker(AStockBroker())
        cerebro.broker.setcash(float(initial_capital))
        cerebro.broker.addcommissioninfo(
            ChinaStockCommission(
                commission=commission,
                stamp_duty=0.0005,
                min_commission=5.0,
            )
        )
        if slippage and slippage > 0:
            cerebro.broker.set_slippage_perc(
                perc=float(slippage),
                slip_open=True,
                slip_match=True,
            )
        return cerebro

    def run_backtest(
        self,
        strategy_name: str,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        initial_capital: Decimal = Decimal('1000000'),
        capital_per_stock_ratio: Decimal = Decimal('0.1'),
        strategy_type: str = '龙回头',
        status: Optional[str] = None,
        buy_timeout_days: int = 10,
        hold_timeout_days: int = 60,
        stock_code: Optional[str] = None,
        db_alias: str = 'default',
        commission: float = 0.0003,
        slippage: float = 0.0,
        ma_config: Optional[MAFilterConfig] = None,
        task_id: Optional[str] = None,
        created_by_id: Optional[int] = None,
        backtest_record=None,
    ) -> Dict:
        """使用 Backtrader 执行龙回头组合回测"""
        ma_config = ma_config or MAFilterConfig()
        strategy_service = StrategyService(db_alias=db_alias)

        signals = strategy_service.get_signals_for_backtest(
            start_date=start_date,
            end_date=end_date,
            strategy_type=strategy_type if strategy_type != '全部' else None,
            status=status,
            stock_code=stock_code,
        )

        if not signals:
            empty_metrics = calculate_portfolio_metrics([], [], initial_capital)
            record = save_backtest_result(
                strategy_name=strategy_name,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                capital_per_stock_ratio=capital_per_stock_ratio,
                metrics=empty_metrics,
                trade_logs=[],
                engine_type='backtrader',
                strategy_type=strategy_type,
                params_json={
                    'buy_timeout_days': buy_timeout_days,
                    'hold_timeout_days': hold_timeout_days,
                    'stock_code': stock_code,
                    'commission': commission,
                    'slippage': slippage,
                    'db_alias': db_alias,
                    **ma_config.to_params_dict(),
                },
                task_id=task_id,
                created_by_id=created_by_id,
                backtest_record=backtest_record,
            )
            return {
                'status': 'SUCCESS',
                'message': '未找到符合条件的策略信号',
                'result_id': record.id,
                'metrics': {
                    'total_return': 0.0,
                    'win_rate': 0.0,
                    'total_trades': 0,
                    'max_drawdown': 0.0,
                },
            }

        signals_by_date = {}
        stock_codes = set()
        for signal in signals:
            signals_by_date.setdefault(signal.signal_date, []).append(signal)
            stock_codes.add(signal.stock_code)
        stock_codes = sorted(stock_codes)

        query_start_date = start_date - timedelta(days=ma_config.warmup_calendar_days)
        extended_end_date = end_date + timedelta(days=buy_timeout_days + hold_timeout_days + 15)
        price_data = strategy_service.get_price_data(
            stock_codes=stock_codes,
            start_date=query_start_date,
            end_date=extended_end_date,
        )

        if not price_data:
            return {
                'status': 'FAILURE',
                'message': '无法获取所需的价格数据',
                'result_id': None,
            }

        ma_evaluator = MAFilterEvaluator.from_price_data(price_data, ma_config)

        data_feeds = self._prepare_data_feeds(price_data, stock_codes, start_date, extended_end_date)
        if not data_feeds:
            return {
                'status': 'FAILURE',
                'message': '无法构建有效数据源',
                'result_id': None,
            }

        cerebro = self._build_cerebro(initial_capital, commission, slippage)
        for code, feed in data_feeds.items():
            cerebro.adddata(feed, name=code)

        cerebro.addstrategy(
            DragonTurnBacktraderStrategy,
            signal_data=signals_by_date,
            buy_timeout_days=buy_timeout_days,
            hold_timeout_days=hold_timeout_days,
            capital_per_stock_ratio=float(capital_per_stock_ratio),
            commission=commission,
            start_date=start_date,
            end_date=end_date,
            ma_evaluator=ma_evaluator,
            enable_stop_loss=ma_config.enable_stop_loss,
            enable_timeout_exit=ma_config.enable_timeout_exit,
        )

        results = cerebro.run()
        strategy_instance = results[0]

        trade_logs = strategy_instance.trade_logs
        metrics = calculate_portfolio_metrics(strategy_instance.daily_values, trade_logs, initial_capital)

        params_json = {
            'buy_timeout_days': buy_timeout_days,
            'hold_timeout_days': hold_timeout_days,
            'stock_code': stock_code,
            'commission': commission,
            'slippage': slippage,
            'db_alias': db_alias,
            **ma_config.to_params_dict(),
        }
        portfolio_result = save_backtest_result(
            strategy_name=strategy_name,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            capital_per_stock_ratio=capital_per_stock_ratio,
            metrics=metrics,
            trade_logs=trade_logs,
            engine_type='backtrader',
            strategy_type=strategy_type,
            params_json=params_json,
            task_id=task_id,
            created_by_id=created_by_id,
            backtest_record=backtest_record,
        )

        return {
            'status': 'SUCCESS',
            'message': f'回测完成，共{len(trade_logs)}笔交易',
            'result_id': portfolio_result.id,
            'metrics': {
                'total_return': float(metrics['total_return']),
                'annual_return': float(metrics['annual_return']),
                'sharpe_ratio': float(metrics['sharpe_ratio']),
                'win_rate': float(portfolio_result.win_rate or 0),
                'total_trades': portfolio_result.total_trades,
                'max_drawdown': float(metrics['max_drawdown']),
            },
        }

    def _prepare_data_feeds(
        self,
        price_data: Dict,
        stock_codes: List[str],
        start_date: date,
        end_date: date,
    ) -> Dict[str, bt.feeds.PandasData]:
        """向量化构建并对齐 Backtrader 多股票数据源"""
        records = []
        allowed_codes = set(stock_codes)
        for trade_date, day_prices in price_data.items():
            if trade_date < start_date or trade_date > end_date:
                continue
            for code, bar in day_prices.items():
                if code not in allowed_codes:
                    continue
                records.append({
                    'stock_code': code,
                    'trade_date': trade_date,
                    'open': bar.get('open', bar.get('close', 0)),
                    'high': bar.get('high', bar.get('close', 0)),
                    'low': bar.get('low', bar.get('close', 0)),
                    'close': bar.get('close', 0),
                    'volume': bar.get('volume', 0),
                    'limit_up_price': bar.get('up_limit', 0.0),
                    'limit_down_price': bar.get('down_limit', 0.0),
                })

        if not records:
            return {}

        full_df = pd.DataFrame.from_records(records)
        full_df['trade_date'] = pd.to_datetime(full_df['trade_date'])

        raw_dfs: Dict[str, pd.DataFrame] = {}
        for code, group in full_df.groupby('stock_code'):
            sub = group.drop(columns=['stock_code']).sort_values('trade_date').drop_duplicates(subset=['trade_date'], keep='last')
            sub.set_index('trade_date', inplace=True)
            raw_dfs[code] = sub

        aligned_dfs = align_dataframes_to_calendar(raw_dfs)
        return {code: AStockPandasData(dataname=df) for code, df in aligned_dfs.items()}

    def run_limit_break_backtest(
        self,
        strategy_name: str,
        start_date: date,
        end_date: date,
        initial_capital: Decimal,
        stock_ids: Optional[List[str]] = None,
        stock_code: Optional[str] = None,
        profit_target: float = 0.10,
        stop_loss: float = 0.05,
        max_hold_days: int = 30,
        lookback_days: int = 15,
        max_wait_days: int = 100,
        position_pct: float = 0.02,
        commission: float = 0.0003,
        slippage: float = 0.0,
        db_alias: str = 'default',
        data_source: str = 'tushare',
        ma_config: Optional[MAFilterConfig] = None,
        task_id: Optional[str] = None,
        created_by_id: Optional[int] = None,
        backtest_record=None,
    ) -> Dict:
        """
        连续涨停策略单 Cerebro 共享资金池多标的同时回测
        """
        ma_config = ma_config or MAFilterConfig()
        oracle_service = OracleDataService(db_alias=db_alias)

        if stock_ids:
            candidate_codes = sorted(set(stock_ids))
        elif stock_code:
            candidate_codes = [stock_code]
        else:
            stocks = oracle_service.get_strategy_stocks_by_date_range(
                start_date=start_date,
                end_date=end_date,
                stock_code=stock_code,
                exclude_st=True,
                exclude_non_mainboard=True,
            )
            candidate_codes = sorted({s['stock_id'] for s in stocks})

        if not candidate_codes:
            empty_metrics = calculate_portfolio_metrics([], [], initial_capital)
            record = save_backtest_result(
                strategy_name=strategy_name,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                capital_per_stock_ratio=Decimal(str(position_pct)),
                metrics=empty_metrics,
                trade_logs=[],
                engine_type='backtrader',
                strategy_type='连续涨停',
                params_json={
                    'profit_target': profit_target,
                    'stop_loss': stop_loss,
                    'max_hold_days': max_hold_days,
                    'lookback_days': lookback_days,
                    'max_wait_days': max_wait_days,
                    'stock_code': stock_code,
                    'commission': commission,
                    'slippage': slippage,
                    'data_source': data_source,
                    'db_alias': db_alias,
                    **ma_config.to_params_dict(),
                },
                task_id=task_id,
                created_by_id=created_by_id,
                backtest_record=backtest_record,
            )
            return {
                'status': 'SUCCESS',
                'message': '未找到符合条件的股票',
                'result_id': record.id,
                'metrics': {
                    'total_return': 0.0,
                    'win_rate': 0.0,
                    'total_trades': 0,
                    'max_drawdown': 0.0,
                },
            }

        # 前置窗口覆盖回溯均线与连续涨停形态，结束日期严格截断在 end_date
        warmup_days = max(lookback_days * 2 + 25, ma_config.warmup_calendar_days)
        query_start = start_date - timedelta(days=warmup_days)
        query_end = end_date

        raw_dfs: Dict[str, pd.DataFrame] = {}
        if data_source == 'oracle':
            raw_dfs = oracle_service.get_batch_stock_daily_data(candidate_codes, query_start, query_end)
        else:
            tushare_service = TushareDataService()
            for sid in candidate_codes:
                df_data = tushare_service.get_stock_daily_data(
                    stock_id=sid,
                    start_date=query_start,
                    end_date=query_end,
                )
                if df_data is None or df_data.empty:
                    df_data = oracle_service.get_stock_daily_data(
                        stock_id=sid,
                        start_date=query_start,
                        end_date=query_end,
                    )
                if df_data is not None and not df_data.empty:
                    raw_dfs[sid] = df_data

        ma_evaluator = MAFilterEvaluator.from_dataframes(raw_dfs, ma_config)
        aligned_dfs = align_dataframes_to_calendar(raw_dfs)
        if not aligned_dfs:
            return {
                'status': 'FAILURE',
                'message': '无法获取任何有效股票日线数据',
                'result_id': None,
            }

        cerebro = self._build_cerebro(initial_capital, commission, slippage)
        for sid, df in aligned_dfs.items():
            cerebro.adddata(LimitBreakDataFeed(dataname=df), name=sid)

        cerebro.addstrategy(
            LimitBreakStrategy,
            profit_target=profit_target,
            stop_loss=stop_loss,
            max_hold_days=max_hold_days,
            lookback_days=lookback_days,
            max_wait_days=max_wait_days,
            position_pct=position_pct,
            commission=commission,
            start_date=start_date,
            end_date=end_date,
            ma_evaluator=ma_evaluator,
            enable_stop_loss=ma_config.enable_stop_loss,
            enable_timeout_exit=ma_config.enable_timeout_exit,
            debug_mode=False,
        )

        results = cerebro.run()
        strategy_instance = results[0]

        trade_logs = [
            {
                'stock_code': rec['stock_code'],
                'buy_date': rec['buy_date'],
                'buy_price': Decimal(str(rec['buy_price'])),
                'sell_date': rec['sell_date'],
                'sell_price': Decimal(str(rec['sell_price'])),
                'quantity': int(rec['quantity']),
                'profit': Decimal(str(rec['profit'])),
                'return_rate': Decimal(str(rec['return_rate'])),
                'sell_reason': rec['sell_reason'],
                'strategy_type': '连续涨停',
                'hold_days': rec['hold_days'],
                'min_diff_to_target': rec['min_diff_to_target'],
                'min_diff_date': rec['min_diff_date'],
                'days_to_min_diff': rec['days_to_min_diff'],
            }
            for rec in strategy_instance.trades_record
        ]

        metrics = calculate_portfolio_metrics(strategy_instance.daily_values, trade_logs, initial_capital)
        params_json = {
            'profit_target': profit_target,
            'stop_loss': stop_loss,
            'max_hold_days': max_hold_days,
            'lookback_days': lookback_days,
            'max_wait_days': max_wait_days,
            'stock_code': stock_code,
            'commission': commission,
            'slippage': slippage,
            'data_source': data_source,
            'db_alias': db_alias,
            **ma_config.to_params_dict(),
        }
        portfolio_result = save_backtest_result(
            strategy_name=strategy_name,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            capital_per_stock_ratio=Decimal(str(position_pct)),
            metrics=metrics,
            trade_logs=trade_logs,
            engine_type='backtrader',
            strategy_type='连续涨停',
            params_json=params_json,
            task_id=task_id,
            created_by_id=created_by_id,
            backtest_record=backtest_record,
        )

        return {
            'status': 'SUCCESS',
            'message': f'回测完成，共{len(trade_logs)}笔交易',
            'result_id': portfolio_result.id,
            'metrics': {
                'total_return': float(metrics['total_return']),
                'annual_return': float(metrics['annual_return']),
                'sharpe_ratio': float(metrics['sharpe_ratio']),
                'win_rate': float(portfolio_result.win_rate or 0),
                'total_trades': portfolio_result.total_trades,
                'max_drawdown': float(metrics['max_drawdown']),
                'stocks_tested': len(aligned_dfs),
            },
        }
