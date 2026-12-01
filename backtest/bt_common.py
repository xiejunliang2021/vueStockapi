"""
Backtrader A股通用组件：佣金印花税模型、A股撮合经纪商、多标的时间轴对齐与组合绩效指标计算
"""
import math
from decimal import Decimal
from typing import Dict, List

import backtrader as bt
import numpy as np
import pandas as pd


class ChinaStockCommission(bt.CommInfoBase):
    """A股真实费用模型：双边券商佣金（含单笔最低5元）+ 卖出单边印花税（0.05%）"""

    params = (
        ('commission', 0.0003),
        ('stamp_duty', 0.0005),
        ('min_commission', 5.0),
        ('stocklike', True),
        ('commtype', bt.CommInfoBase.COMM_PERC),
        ('percabs', True),  # 防止 CommInfoBase 在 COMM_PERC 模式下将 commission 再除以 100
    )

    def _getcommission(self, size, price, pseudoexec):
        turnover = abs(size) * price
        if turnover <= 0:
            return 0.0
        comm = max(turnover * self.p.commission, self.p.min_commission)
        if size < 0:
            comm += turnover * self.p.stamp_duty
        return comm


class AStockBroker(bt.brokers.BackBroker):
    """
    A股实盘约束经纪商：
    1. 停牌（volume <= 0）不可成交
    2. 一字涨停（high == low >= limit_up_price）不可买入
    3. 一字跌停（high == low <= limit_down_price）不可卖出
    4. 支持 same_bar_close 标记的同日收盘撮合（用于超时平仓与期末强平）
    """

    @staticmethod
    def is_tradable(data, is_buy: bool) -> bool:
        if data.volume[0] <= 0:
            return False

        high = data.high[0]
        low = data.low[0]

        if is_buy and hasattr(data, 'limit_up_price'):
            up_lim = data.limit_up_price[0]
            if up_lim and up_lim > 0 and high == low and low >= up_lim - 1e-4:
                return False

        if (not is_buy) and hasattr(data, 'limit_down_price'):
            down_lim = data.limit_down_price[0]
            if down_lim and down_lim > 0 and high == low and high <= down_lim + 1e-4:
                return False

        return True

    def _try_exec(self, order):
        data = order.data
        if not self.is_tradable(data, order.isbuy()):
            return

        if order.info.get('same_bar_close'):
            pclose = data.close[0]
            if order.isbuy():
                p = self._slip_up(data.high[0], pclose, doslip=True)
            else:
                p = self._slip_down(data.low[0], pclose, doslip=True)
            self._execute(order, ago=0, price=p)
            return

        super()._try_exec(order)


def align_dataframes_to_calendar(dataframes: Dict[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
    """
    将多只股票的日线 DataFrame 对齐到统一交易日历，缺失/停牌日填充 volume=0，
    确保 Backtrader 多标的回测不会因个别股票上市晚或停牌而被整体截断。
    """
    if not dataframes:
        return {}

    all_dates = sorted({dt for df in dataframes.values() for dt in df.index})
    if not all_dates:
        return {}

    master_index = pd.DatetimeIndex(all_dates, name='trade_date')
    aligned: Dict[str, pd.DataFrame] = {}

    for code, df in dataframes.items():
        if df is None or df.empty:
            continue

        reindexed = df.reindex(master_index)
        # 停牌/缺失日期 volume 置 0，价格先向前填充（已上市停牌估值），再向后填充（尚未出现前）
        reindexed['volume'] = reindexed['volume'].fillna(0).astype(int)
        for col in ['close', 'open', 'high', 'low']:
            if col in reindexed.columns:
                if col == 'close':
                    reindexed[col] = reindexed[col].ffill().bfill()
                else:
                    reindexed[col] = reindexed[col].fillna(reindexed['close'])

        for col in ['limit_up_price', 'limit_down_price']:
            if col in reindexed.columns:
                reindexed[col] = reindexed[col].fillna(0.0).astype(float)
            else:
                reindexed[col] = 0.0

        if 'up_limit' in reindexed.columns:
            reindexed['up_limit'] = reindexed['up_limit'].fillna(0).astype(int)

        aligned[code] = reindexed

    return aligned


def calculate_portfolio_metrics(
    daily_history: List[Dict],
    trade_logs: List[Dict],
    initial_capital: Decimal,
) -> Dict:
    """
    根据每日净值序列和交易明细计算完整的组合回测绩效指标。
    """
    init_cap = float(initial_capital)
    if not daily_history:
        return {
            'final_capital': initial_capital,
            'total_profit': Decimal('0'),
            'total_return': Decimal('0'),
            'annual_return': Decimal('0'),
            'max_drawdown': Decimal('0'),
            'sharpe_ratio': Decimal('0'),
            'calmar_ratio': Decimal('0'),
            'profit_factor': Decimal('0'),
            'max_profit': Decimal('0'),
            'equity_curve': [],
        }

    df = pd.DataFrame(daily_history).drop_duplicates(subset=['date'], keep='last').sort_values('date')
    values = df['value'].astype(float).values
    dates = pd.to_datetime(df['date'])

    final_val = float(values[-1])
    total_profit_val = final_val - init_cap
    total_return_val = (total_profit_val / init_cap) if init_cap > 0 else 0.0

    # 最大回撤与逐日回撤曲线
    running_max = np.maximum.accumulate(values)
    drawdowns = np.where(running_max > 0, (running_max - values) / running_max, 0.0)
    max_drawdown_val = float(np.max(drawdowns)) if len(drawdowns) > 0 else 0.0

    # 年化收益率（按日历跨度折算）
    span_days = max((dates.iloc[-1] - dates.iloc[0]).days, 1)
    if len(values) >= 2 and init_cap > 0 and final_val > 0:
        annual_return_val = (final_val / init_cap) ** (365.0 / span_days) - 1.0
    else:
        annual_return_val = 0.0

    # 夏普比率（按交易日收益序列，无风险利率取 0）
    returns = pd.Series(values).pct_change().dropna()
    if len(returns) >= 2 and returns.std(ddof=1) > 0:
        sharpe_val = float((returns.mean() / returns.std(ddof=1)) * math.sqrt(252))
    else:
        sharpe_val = 0.0

    # 卡玛比率
    calmar_val = (annual_return_val / max_drawdown_val) if max_drawdown_val > 0 else 0.0

    # 盈亏比 & 单笔最大盈利
    gross_wins = sum(float(t['profit']) for t in trade_logs if float(t['profit']) > 0)
    gross_losses = abs(sum(float(t['profit']) for t in trade_logs if float(t['profit']) < 0))
    if gross_losses > 0:
        profit_factor_val = gross_wins / gross_losses
    elif gross_wins > 0:
        profit_factor_val = 999.9999
    else:
        profit_factor_val = 0.0

    max_profit_val = max((float(t['profit']) for t in trade_logs), default=0.0)

    equity_curve = [
        {
            'date': d.strftime('%Y-%m-%d'),
            'value': round(float(v), 2),
            'return_pct': round(((float(v) - init_cap) / init_cap) * 100, 4) if init_cap > 0 else 0.0,
            'drawdown_pct': round(float(dd) * 100, 4),
        }
        for d, v, dd in zip(dates, values, drawdowns)
    ]

    return {
        'final_capital': Decimal(str(round(final_val, 2))),
        'total_profit': Decimal(str(round(total_profit_val, 2))),
        'total_return': Decimal(str(round(total_return_val, 4))),
        'annual_return': Decimal(str(round(annual_return_val, 4))),
        'max_drawdown': Decimal(str(round(max_drawdown_val, 4))),
        'sharpe_ratio': Decimal(str(round(sharpe_val, 4))),
        'calmar_ratio': Decimal(str(round(calmar_val, 4))),
        'profit_factor': Decimal(str(round(min(profit_factor_val, 9999.9999), 4))),
        'max_profit': Decimal(str(round(max_profit_val, 2))),
        'equity_curve': equity_curve,
    }


def save_backtest_result(
    *,
    strategy_name: str,
    start_date,
    end_date,
    initial_capital: Decimal,
    capital_per_stock_ratio: Decimal,
    metrics: Dict,
    trade_logs: List[Dict],
    engine_type: str,
    strategy_type: str,
    params_json: Dict,
    task_id: str = None,
    created_by_id: int = None,
    backtest_record=None,
):
    """在 MySQL 事务中原子化保存组合回测结果与交易明细"""
    from django.db import transaction
    from .models import PortfolioBacktest, TradeLog

    total_trades = len(trade_logs)
    winning_trades = sum(1 for t in trade_logs if Decimal(str(t['profit'])) > 0)
    losing_trades = total_trades - winning_trades
    win_rate = Decimal(str(round(winning_trades / total_trades, 4))) if total_trades > 0 else Decimal('0')

    fields = {
        'strategy_name': strategy_name,
        'task_id': task_id,
        'status': 'SUCCESS',
        'engine_type': engine_type,
        'strategy_type': strategy_type,
        'created_by_id': created_by_id,
        'start_date': start_date,
        'end_date': end_date,
        'initial_capital': initial_capital,
        'capital_per_stock_ratio': capital_per_stock_ratio,
        'params_json': params_json or {},
        'final_capital': metrics.get('final_capital', initial_capital),
        'total_profit': metrics.get('total_profit', Decimal('0')),
        'total_return': metrics.get('total_return', Decimal('0')),
        'annual_return': metrics.get('annual_return', Decimal('0')),
        'max_drawdown': metrics.get('max_drawdown', Decimal('0')),
        'sharpe_ratio': metrics.get('sharpe_ratio', Decimal('0')),
        'calmar_ratio': metrics.get('calmar_ratio', Decimal('0')),
        'profit_factor': metrics.get('profit_factor', Decimal('0')),
        'max_profit': metrics.get('max_profit', Decimal('0')),
        'equity_curve': metrics.get('equity_curve', []),
        'total_trades': total_trades,
        'winning_trades': winning_trades,
        'losing_trades': losing_trades,
        'win_rate': win_rate,
        'error_message': None,
    }

    with transaction.atomic(using='mysql'):
        record = backtest_record
        if record is None and task_id:
            record = PortfolioBacktest.objects.using('mysql').filter(task_id=task_id).first()

        if record is not None:
            for key, value in fields.items():
                if key == 'created_by_id' and value is None:
                    continue
                setattr(record, key, value)
            record.save(using='mysql')
            TradeLog.objects.using('mysql').filter(portfolio_backtest=record).delete()
        else:
            record = PortfolioBacktest.objects.using('mysql').create(**fields)

        if trade_logs:
            TradeLog.objects.using('mysql').bulk_create([
                TradeLog(portfolio_backtest=record, **log)
                for log in trade_logs
            ])

    return record

