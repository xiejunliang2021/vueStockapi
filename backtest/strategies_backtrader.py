"""
基于Backtrader的龙回头策略实现
"""
from datetime import timedelta
from decimal import Decimal
import logging
import backtrader as bt

from basic.services.strategy_service import compute_dynamic_take_profit
from .data_feeds import AStockPandasData

logger = logging.getLogger(__name__)

# 保持向后兼容的别名
PandasData = AStockPandasData


class DragonTurnBacktraderStrategy(bt.Strategy):
    """
    龙回头策略 - Backtrader 多标的组合版

    核心交易规则：
    1. 无未来函数：signal_date 收盘后生成信号，仅允许在 (signal_date, signal_date + buy_timeout_days] 且 <= end_date 买入
    2. 限价撮合：低开(open <= buy_point)按开盘价成交，否则盘中触及按买点限价成交
    3. 严格 T+1：买入当日不可卖出
    4. 保守止盈止损：同一K线同时触发止损和止盈时止损优先；跳空穿透则按开盘价，否则按触发价
    5. 超时与期末强平：达到 hold_timeout_days 或回测数据最后一日按收盘价强平
    6. 精确记录真实成交股数、均价与费后收益率
    """

    params = (
        ('signal_data', None),             # {signal_date: [StrategySignal]}
        ('buy_timeout_days', 10),          # 买点有效窗口（自然日）
        ('hold_timeout_days', 60),         # 最大持仓天数（自然日）
        ('capital_per_stock_ratio', 0.1),  # 单只股票目标资金占比
        ('commission', 0.0003),            # 佣金率（用于下单前资金预留估算）
        ('start_date', None),              # 买入区间起
        ('end_date', None),                # 买入区间止
        ('ma_evaluator', None),            # 均线过滤/破位评估器 (MAFilterEvaluator)
        ('enable_stop_loss', True),        # 是否启用原有固定止损
        ('enable_timeout_exit', True),     # 是否启用原有持仓超时卖出
    )

    def __init__(self):
        self.data_by_name = {d._name: d for d in self.datas}
        self.pending_signals = {}    # {stock_code: {'signal': StrategySignal, 'deadline': date}}
        self.registered_keys = set() # {(stock_code, signal_date)}
        self.active_orders = {}      # {stock_code: [orders]}
        self.positions_info = {}     # {stock_code: {...}}
        self.trade_logs = []
        self.daily_values = []

        # 将 signal_data 按信号日期有序整理，便于滚动激活
        self.all_signals = []
        if self.p.signal_data:
            for sig_date in sorted(self.p.signal_data.keys()):
                for sig in self.p.signal_data[sig_date]:
                    self.all_signals.append(sig)

        logger.info(
            f"DragonTurnBacktraderStrategy 初始化完成 | "
            f"信号数={len(self.all_signals)}, buy_timeout={self.p.buy_timeout_days}d, "
            f"hold_timeout={self.p.hold_timeout_days}d"
        )

    def _activate_eligible_signals(self, current_date):
        """激活满足 signal_date < current_date <= deadline 的待买信号"""
        for sig in self.all_signals:
            key = (sig.stock_code, sig.signal_date)
            if key in self.registered_keys:
                continue
            if sig.signal_date >= current_date:
                continue
            deadline = sig.signal_date + timedelta(days=self.p.buy_timeout_days)
            if self.p.end_date:
                deadline = min(deadline, self.p.end_date)
            if current_date > deadline:
                self.registered_keys.add(key)
                continue
            # 若该股票当前未持仓且未在等待更早信号，则加入待买池
            if sig.stock_code not in self.pending_signals and sig.stock_code not in self.positions_info:
                self.pending_signals[sig.stock_code] = {
                    'signal': sig,
                    'deadline': deadline,
                }
                self.registered_keys.add(key)

    def _cancel_day_orders(self, stock_code):
        for order in self.active_orders.pop(stock_code, []):
            if order.alive():
                self.cancel(order)

    def next_open(self):
        current_date = self.datas[0].datetime.date(0)
        self._activate_eligible_signals(current_date)

        # 1. 为已有持仓（且满足 T+1）挂载当日止损/止盈/超时/期末平仓单
        for stock_code, data in self.data_by_name.items():
            pos = self.getposition(data)
            if pos.size <= 0:
                continue

            pos_info = self.positions_info.get(stock_code)
            if not pos_info or not pos_info.get('entry_date'):
                continue

            # 严格 T+1：买入当日不卖出
            if current_date <= pos_info['entry_date']:
                continue

            # 0. T-1 收盘均线破位 -> T 日开盘市价卖出（开盘即决定，优先级最高）
            if self.p.ma_evaluator and self.p.ma_evaluator.should_exit(stock_code, current_date):
                ma_order = self.sell(
                    data=data,
                    size=pos.size,
                    exectype=bt.Order.Market,
                )
                ma_order.info['sell_reason'] = 'ma_exit'
                self.active_orders[stock_code] = [ma_order]
                continue

            signal = pos_info['signal']
            days_held = (current_date - pos_info['entry_date']).days
            is_timeout = self.p.enable_timeout_exit and (days_held >= self.p.hold_timeout_days)
            is_last_bar = len(data) >= data.buflen()

            orders_for_stock = []
            oco_anchor = None

            if self.p.enable_stop_loss:
                stop_order = self.sell(
                    data=data,
                    size=pos.size,
                    price=float(signal.stop_loss_point),
                    exectype=bt.Order.Stop,
                )
                stop_order.info['sell_reason'] = 'stop_loss'
                orders_for_stock.append(stop_order)
                oco_anchor = stop_order

            tp_price = pos_info.get('effective_tp') or float(signal.take_profit_point)
            tp_order = self.sell(
                data=data,
                size=pos.size,
                price=tp_price,
                exectype=bt.Order.Limit,
                oco=oco_anchor,
            )
            tp_order.info['sell_reason'] = 'take_profit'
            orders_for_stock.append(tp_order)
            if oco_anchor is None:
                oco_anchor = tp_order

            if is_timeout or is_last_bar:
                close_reason = 'timeout' if is_timeout else 'end_of_backtest'
                close_order = self.sell(
                    data=data,
                    size=pos.size,
                    exectype=bt.Order.Close,
                    oco=oco_anchor,
                )
                close_order.info['same_bar_close'] = True
                close_order.info['sell_reason'] = close_reason
                orders_for_stock.append(close_order)

            self.active_orders[stock_code] = orders_for_stock

        # 2. 检查待买信号并提交限价买单
        available_cash = self.broker.getcash()
        total_value = self.broker.getvalue()

        for stock_code in list(self.pending_signals.keys()):
            entry = self.pending_signals[stock_code]
            if current_date > entry['deadline']:
                self.pending_signals.pop(stock_code, None)
                continue

            data = self.data_by_name.get(stock_code)
            if data is None or data.volume[0] <= 0:
                continue

            if self.getposition(data).size > 0 or stock_code in self.positions_info:
                self.pending_signals.pop(stock_code, None)
                continue

            # 均线买入过滤（T-1 收盘校验，不满足则当日不买，保留在待买池继续观察）
            if self.p.ma_evaluator and not self.p.ma_evaluator.can_buy(stock_code, current_date):
                continue

            signal = entry['signal']
            buy_price = float(signal.first_buy_point)
            if buy_price <= 0:
                self.pending_signals.pop(stock_code, None)
                continue

            target_amount = total_value * self.p.capital_per_stock_ratio
            affordable_cash = available_cash / (1.0 + max(self.p.commission, 0.0005))
            usable_amount = min(target_amount, affordable_cash)
            size = int(usable_amount / buy_price // 100) * 100

            if size >= 100:
                order = self.buy(
                    data=data,
                    size=size,
                    price=buy_price,
                    exectype=bt.Order.Limit,
                )
                order.info['signal'] = signal
                self.active_orders[stock_code] = [order]
                available_cash -= size * buy_price * (1.0 + self.p.commission)

    def next(self):
        current_date = self.datas[0].datetime.date(0)

        # 日末清理未成交的当日委托，并清理过期信号
        for stock_code in list(self.active_orders.keys()):
            self._cancel_day_orders(stock_code)

        for stock_code in list(self.pending_signals.keys()):
            if current_date >= self.pending_signals[stock_code]['deadline']:
                self.pending_signals.pop(stock_code, None)

        # 如果是最后一个bar仍持有头寸，按当日收盘价强制记录平仓（针对停牌等极少数未能走Broker成交的情况兜底）
        for stock_code, data in self.data_by_name.items():
            if len(data) >= data.buflen():
                pos = self.getposition(data)
                if pos.size > 0 and stock_code in self.positions_info:
                    pos_info = self.positions_info.pop(stock_code)
                    buy_qty = pos_info['buy_qty']
                    buy_cost = pos_info['buy_cost']
                    buy_price = buy_cost / buy_qty if buy_qty > 0 else float(pos.price)
                    sell_price = float(data.close[0])
                    gross = (sell_price - buy_price) * pos.size
                    comm = max(sell_price * pos.size * self.p.commission, 5.0) + sell_price * pos.size * 0.0005
                    net_profit = gross - pos_info['buy_comm'] - comm
                    return_rate = (net_profit / buy_cost) if buy_cost > 0 else 0.0
                    signal = pos_info['signal']
                    self.trade_logs.append({
                        'stock_code': stock_code,
                        'buy_date': pos_info['entry_date'],
                        'buy_price': Decimal(str(round(buy_price, 2))),
                        'sell_date': current_date,
                        'sell_price': Decimal(str(round(sell_price, 2))),
                        'quantity': int(buy_qty),
                        'profit': Decimal(str(round(net_profit, 2))),
                        'return_rate': Decimal(str(round(return_rate, 4))),
                        'sell_reason': 'end_of_backtest',
                        'strategy_type': signal.strategy_type if signal else '龙回头',
                        'hold_days': (current_date - pos_info['entry_date']).days,
                    })

        if not self.p.start_date or current_date >= self.p.start_date:
            self.daily_values.append({
                'date': current_date,
                'value': self.broker.getvalue(),
            })

    def notify_order(self, order):
        if order.status in [order.Submitted, order.Accepted]:
            return

        data_name = order.data._name

        if order.status == order.Completed:
            exec_date = order.data.datetime.date(0)
            if order.isbuy():
                qty = int(abs(order.executed.size))
                exec_price = float(order.executed.price)
                cost = exec_price * qty
                signal = order.info.get('signal')
                effective_tp = (
                    compute_dynamic_take_profit(
                        exec_price,
                        float(signal.first_buy_point),
                        float(signal.take_profit_point),
                    )
                    if signal is not None
                    else None
                )
                self.pending_signals.pop(data_name, None)
                self.positions_info[data_name] = {
                    'signal': signal,
                    'entry_date': exec_date,
                    'buy_qty': qty,
                    'buy_cost': cost,
                    'buy_comm': float(order.executed.comm),
                    'effective_tp': effective_tp,
                    'sell_qty': 0,
                    'sell_proceeds': 0.0,
                    'sell_comm': 0.0,
                    'sell_date': None,
                    'sell_reason': 'timeout',
                }
            elif order.issell():
                pos_info = self.positions_info.get(data_name)
                if pos_info is not None:
                    qty = int(abs(order.executed.size))
                    pos_info['sell_qty'] += qty
                    pos_info['sell_proceeds'] += float(order.executed.price) * qty
                    pos_info['sell_comm'] += float(order.executed.comm)
                    pos_info['sell_date'] = exec_date
                    pos_info['sell_reason'] = order.info.get('sell_reason', 'timeout')

    def notify_trade(self, trade):
        if not trade.isclosed:
            return

        data_name = trade.data._name
        pos_info = self.positions_info.pop(data_name, None)
        if not pos_info:
            return

        buy_qty = pos_info.get('buy_qty', 0)
        buy_cost = pos_info.get('buy_cost', 0.0)
        sell_qty = pos_info.get('sell_qty', 0) or buy_qty
        sell_proceeds = pos_info.get('sell_proceeds', 0.0)

        buy_price = (buy_cost / buy_qty) if buy_qty > 0 else float(trade.price)
        sell_price = (sell_proceeds / sell_qty) if sell_qty > 0 else float(trade.price)

        net_profit = float(trade.pnlcomm)
        profit_rate = (net_profit / buy_cost) if buy_cost > 0 else 0.0
        buy_date = pos_info.get('entry_date') or bt.num2date(trade.dtopen).date()
        sell_date = pos_info.get('sell_date') or bt.num2date(trade.dtclose).date()
        signal = pos_info.get('signal')

        self.trade_logs.append({
            'stock_code': data_name,
            'buy_date': buy_date,
            'buy_price': Decimal(str(round(buy_price, 2))),
            'sell_date': sell_date,
            'sell_price': Decimal(str(round(sell_price, 2))),
            'quantity': int(buy_qty),
            'profit': Decimal(str(round(net_profit, 2))),
            'return_rate': Decimal(str(round(profit_rate, 4))),
            'sell_reason': pos_info.get('sell_reason', 'timeout'),
            'strategy_type': signal.strategy_type if signal else '龙回头',
            'hold_days': (sell_date - buy_date).days,
        })
