"""
连续涨停策略 - Backtrader 多标的共享资金池实现
"""
from datetime import timedelta
from decimal import Decimal
import logging
import backtrader as bt

logger = logging.getLogger(__name__)


class LimitBreakStrategy(bt.Strategy):
    """
    连续涨停策略（多标的组合版）

    关键修正：
    1. 支持单 Cerebro 多标的共享资金池并发回测，每只股票状态严格按 data._name 隔离
    2. 严格区分当日收盘形态确认与次日起限价买入，消除未来函数
    3. 严格执行 T+1、100股整手、止损优先于止盈、期末强制平仓
    4. 修复 notify_trade 中 trade.size/hold_days 归零问题，统一使用英文 sell_reason 枚举
    """

    params = dict(
        profit_target=0.10,       # 止盈目标: 10%
        stop_loss=0.05,           # 止损阈值: 5%
        max_hold_days=30,         # 最大持仓交易日数
        lookback_days=15,         # 买点计算回溯天数
        max_wait_days=100,        # 买点等待最大天数（自然日）
        position_pct=0.02,        # 每次买入占总资产比例
        commission=0.0003,        # 佣金率（用于资金预留估算）
        start_date=None,          # 允许触发新形态的开始日期
        end_date=None,            # 允许触发买点/新形态的结束日期
        ma_evaluator=None,        # 均线过滤/破位评估器 (MAFilterEvaluator)
        enable_stop_loss=True,    # 是否启用原有固定止损
        enable_timeout_exit=True, # 是否启用原有持仓超时卖出
        debug_mode=False,
    )

    def __init__(self):
        self.data_by_name = {d._name: d for d in self.datas}
        self.states = {
            name: self._new_empty_state()
            for name in self.data_by_name
        }
        self.active_orders = {}  # {stock_code: [orders]}
        self.trades_record = []
        self.daily_values = []

    @staticmethod
    def _new_empty_state():
        return {
            'buy_stage': 0,  # 0: 空仓, 1: 已买首笔, 2: 已加仓
            'buy_price': None,
            'buy_date': None,
            'buy_quantity_first': 0,
            'total_buy_qty': 0,
            'total_buy_cost': 0.0,
            'total_buy_comm': 0.0,
            'avg_buy_price': None,
            'hold_days': 0,
            'sell_qty': 0,
            'sell_proceeds': 0.0,
            'sell_comm': 0.0,
            'sell_date': None,
            'sell_reason': 'timeout',
            'target_buy_price': None,
            'pattern_found_date': None,
            'min_diff_to_target': None,
            'min_diff_date': None,
            'days_to_min_diff': None,
            'last_closed_min_diff': None,
            'last_closed_min_diff_date': None,
            'last_closed_days_to_min_diff': None,
        }

    def _reset_position_state(self, state):
        state['buy_stage'] = 0
        state['buy_price'] = None
        state['buy_date'] = None
        state['buy_quantity_first'] = 0
        state['total_buy_qty'] = 0
        state['total_buy_cost'] = 0.0
        state['total_buy_comm'] = 0.0
        state['avg_buy_price'] = None
        state['hold_days'] = 0
        state['sell_qty'] = 0
        state['sell_proceeds'] = 0.0
        state['sell_comm'] = 0.0
        state['sell_date'] = None
        state['sell_reason'] = 'timeout'

    def _cancel_day_orders(self, stock_code):
        for order in self.active_orders.pop(stock_code, []):
            if order.alive():
                self.cancel(order)

    def _is_backtest_end_bar(self, data, current_date) -> bool:
        """判断当前 K 线是否为回测区间的最后一个交易日（含 end_date 截断）"""
        if len(data) >= data.buflen():
            return True
        if self.p.end_date:
            if current_date >= self.p.end_date:
                return True
            if data.datetime.date(1) > self.p.end_date:
                return True
        return False

    def next_open(self):
        current_date = self.datas[0].datetime.date(0)
        if self.p.end_date and current_date > self.p.end_date:
            return
        available_cash = self.broker.getcash()
        total_value = self.broker.getvalue()

        # 1. 处理已持仓股票的卖出（严格 T+1）与二次买入
        for stock_code, data in self.data_by_name.items():
            pos = self.getposition(data)
            state = self.states[stock_code]
            if pos.size <= 0 or state['buy_date'] is None:
                continue

            if current_date <= state['buy_date']:
                continue

            if data.volume[0] > 0:
                state['hold_days'] += 1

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

            avg_cost = state['avg_buy_price']
            if not avg_cost or avg_cost <= 0:
                continue

            sl_price = avg_cost * (1.0 - self.p.stop_loss)
            tp_price = avg_cost * (1.0 + self.p.profit_target)
            is_timeout = self.p.enable_timeout_exit and (state['hold_days'] >= self.p.max_hold_days)
            is_last_bar = self._is_backtest_end_bar(data, current_date)

            orders_for_stock = []
            oco_anchor = None

            # 止损优先，OCO 联动止盈与超时/期末平仓
            if self.p.enable_stop_loss:
                stop_order = self.sell(
                    data=data,
                    size=pos.size,
                    price=sl_price,
                    exectype=bt.Order.Stop,
                )
                stop_order.info['sell_reason'] = 'stop_loss'
                orders_for_stock.append(stop_order)
                oco_anchor = stop_order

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

            # 二次买入（若开启止损则仅当首笔价格 * 0.90 高于止损线时才有触发可能；且需满足均线过滤）
            if (
                state['buy_stage'] == 1
                and state['buy_price'] is not None
                and state['buy_quantity_first'] >= 100
                and not is_timeout
                and not is_last_bar
                and data.volume[0] > 0
                and (self.p.ma_evaluator is None or self.p.ma_evaluator.can_buy(stock_code, current_date))
            ):
                second_price = state['buy_price'] * 0.90
                if (not self.p.enable_stop_loss) or (second_price > sl_price):
                    qty2 = int(state['buy_quantity_first'] // 100) * 100
                    needed = qty2 * second_price * (1.0 + max(self.p.commission, 0.0005))
                    if qty2 >= 100 and available_cash >= needed:
                        buy2_order = self.buy(
                            data=data,
                            size=qty2,
                            price=second_price,
                            exectype=bt.Order.Limit,
                        )
                        buy2_order.info['buy_stage_target'] = 2
                        orders_for_stock.append(buy2_order)
                        available_cash -= needed

            self.active_orders[stock_code] = orders_for_stock

        # 2. 处理待买信号的首次限价买入
        for stock_code, data in self.data_by_name.items():
            pos = self.getposition(data)
            state = self.states[stock_code]
            if pos.size > 0 or state['target_buy_price'] is None:
                continue

            if self.p.end_date and current_date > self.p.end_date:
                continue

            if data.volume[0] <= 0:
                continue

            wait_days = (current_date - state['pattern_found_date']).days
            if wait_days > self.p.max_wait_days:
                state['target_buy_price'] = None
                state['pattern_found_date'] = None
                continue

            # 均线买入过滤（T-1 收盘校验，不满足则当日不买，保留 target_buy_price 继续观察）
            if self.p.ma_evaluator and not self.p.ma_evaluator.can_buy(stock_code, current_date):
                continue

            buy_price = float(state['target_buy_price'])
            if buy_price <= 0:
                continue

            target_amount = total_value * self.p.position_pct
            affordable_cash = available_cash / (1.0 + max(self.p.commission, 0.0005))
            usable_amount = min(target_amount, affordable_cash)
            size = int(usable_amount / buy_price // 100) * 100

            if size >= 100:
                buy_order = self.buy(
                    data=data,
                    size=size,
                    price=buy_price,
                    exectype=bt.Order.Limit,
                )
                buy_order.info['buy_stage_target'] = 1
                self.active_orders[stock_code] = [buy_order]
                available_cash -= size * buy_price * (1.0 + self.p.commission)

    def next(self):
        current_date = self.datas[0].datetime.date(0)

        # 日末撤掉未成交当日单
        for stock_code in list(self.active_orders.keys()):
            self._cancel_day_orders(stock_code)

        if self.p.end_date and current_date > self.p.end_date:
            return

        # 对空仓股票更新买点等待差值或检测新形态
        for stock_code, data in self.data_by_name.items():
            pos = self.getposition(data)
            state = self.states[stock_code]

            if pos.size > 0:
                # 兜底期末强平（若最后一根停牌导致 Broker 拦截，或期末当日新开仓受 T+1 限制）
                if self._is_backtest_end_bar(data, current_date) and state['buy_date'] is not None:
                    buy_qty = state['total_buy_qty']
                    buy_cost = state['total_buy_cost']
                    buy_price = (buy_cost / buy_qty) if buy_qty > 0 else float(pos.price)
                    sell_price = float(data.close[0])
                    gross = (sell_price - buy_price) * pos.size
                    comm = max(sell_price * pos.size * self.p.commission, 5.0) + sell_price * pos.size * 0.0005
                    net_profit = gross - state['total_buy_comm'] - comm
                    return_rate = (net_profit / buy_cost) if buy_cost > 0 else 0.0
                    self.trades_record.append({
                        'buy_date': state['buy_date'],
                        'sell_date': current_date,
                        'buy_price': round(Decimal(str(buy_price)), 2),
                        'sell_price': round(Decimal(str(sell_price)), 2),
                        'stock_code': stock_code,
                        'quantity': int(buy_qty),
                        'hold_days': state['hold_days'] or (current_date - state['buy_date']).days,
                        'sell_reason': 'end_of_backtest',
                        'profit': round(Decimal(str(net_profit)), 2),
                        'return_rate': Decimal(str(round(return_rate, 4))),
                        'min_diff_to_target': round(Decimal(str(state['last_closed_min_diff'])), 2)
                        if state['last_closed_min_diff'] is not None else None,
                        'min_diff_date': state['last_closed_min_diff_date'],
                        'days_to_min_diff': state['last_closed_days_to_min_diff'],
                    })
                    self._reset_position_state(state)
                continue

            if state['target_buy_price'] is not None:
                wait_days = (current_date - state['pattern_found_date']).days
                if wait_days > self.p.max_wait_days:
                    state['target_buy_price'] = None
                    state['pattern_found_date'] = None
                    continue

                if data.volume[0] > 0:
                    diff = data.low[0] - state['target_buy_price']
                    if state['min_diff_to_target'] is None or diff < state['min_diff_to_target']:
                        state['min_diff_to_target'] = diff
                        state['min_diff_date'] = current_date
                        state['days_to_min_diff'] = wait_days
            else:
                if self.p.start_date and current_date < self.p.start_date:
                    continue
                if self.p.end_date and current_date > self.p.end_date:
                    continue
                if data.volume[0] <= 0:
                    continue

                if self.check_pattern(data):
                    buy_point = self.calculate_buy_price(data)
                    if buy_point and buy_point > 0:
                        state['target_buy_price'] = buy_point
                        state['pattern_found_date'] = current_date
                        state['min_diff_to_target'] = None
                        state['min_diff_date'] = None
                        state['days_to_min_diff'] = None

        # 仅记录回测区间 [start_date, end_date] 内的净值，避免预热期拉长跨度并稀释收益指标
        if not self.p.start_date or current_date >= self.p.start_date:
            self.daily_values.append({
                'date': current_date,
                'value': self.broker.getvalue(),
            })

    def check_pattern(self, data):
        """检测：至少2天连续涨停 + 2天连续阴线下跌"""
        if len(data) < 5:
            return False

        # 确认两日均有有效成交量（非停牌填充bar）
        if data.volume[0] <= 0 or data.volume[-1] <= 0 or data.volume[-2] <= 0:
            return False

        day0_is_bearish = data.close[0] < data.open[0]
        day1_is_bearish = data.close[-1] < data.open[-1]
        day1_lower_than_day2 = data.close[-1] < data.close[-2]

        if not (day0_is_bearish and day1_is_bearish and day1_lower_than_day2):
            return False

        limit_count = 0
        idx = -2
        while abs(idx) <= len(data):
            if data.volume[idx] > 0 and data.up_limit[idx] == 1:
                limit_count += 1
                idx -= 1
            else:
                break

        return limit_count >= 2

    def calculate_buy_price(self, data):
        """根据首板前 lookback_days 内是否有涨停计算场景A/场景B买点"""
        first_limit_idx = None
        idx = -2
        while abs(idx) <= len(data):
            if data.volume[idx] > 0 and data.up_limit[idx] == 1:
                first_limit_idx = idx
                idx -= 1
            else:
                break

        if first_limit_idx is None:
            return None

        t0_idx = first_limit_idx
        lookback_start_idx = t0_idx - self.p.lookback_days
        lookback_end_idx = t0_idx - 1

        if abs(lookback_start_idx) >= len(data):
            return None

        has_limit_in_lookback = False
        close_prices = []
        for i in range(lookback_start_idx, lookback_end_idx + 1):
            if abs(i) >= len(data):
                break
            if data.volume[i] > 0:
                close_prices.append(data.close[i])
                if data.up_limit[i] == 1:
                    has_limit_in_lookback = True

        if has_limit_in_lookback:
            return (sum(close_prices) / len(close_prices)) if close_prices else None

        high_prices = [
            data.high[i]
            for i in range(t0_idx - 3, t0_idx)
            if abs(i) < len(data) and data.volume[i] > 0
        ]
        return max(high_prices) if high_prices else None

    def notify_order(self, order):
        if order.status in [order.Submitted, order.Accepted]:
            return

        stock_code = order.data._name
        state = self.states.get(stock_code)
        if state is None:
            return

        if order.status == order.Completed:
            exec_date = order.data.datetime.date(0)
            exec_price = float(order.executed.price)
            exec_qty = int(abs(order.executed.size))
            exec_comm = float(order.executed.comm)

            if order.isbuy():
                stage_target = order.info.get('buy_stage_target', 1)
                if state['buy_stage'] == 0 or stage_target == 1:
                    # 记录买入当日差值并固化用于交易日志
                    if state['target_buy_price'] is not None and state['pattern_found_date'] is not None:
                        diff = order.data.low[0] - state['target_buy_price']
                        if state['min_diff_to_target'] is None or diff < state['min_diff_to_target']:
                            state['min_diff_to_target'] = diff
                            state['min_diff_date'] = exec_date
                            state['days_to_min_diff'] = (exec_date - state['pattern_found_date']).days
                    state['last_closed_min_diff'] = state['min_diff_to_target']
                    state['last_closed_min_diff_date'] = state['min_diff_date']
                    state['last_closed_days_to_min_diff'] = state['days_to_min_diff']

                    state['target_buy_price'] = None
                    state['pattern_found_date'] = None
                    state['buy_stage'] = 1
                    state['buy_price'] = exec_price
                    state['buy_date'] = exec_date
                    state['buy_quantity_first'] = exec_qty
                    state['total_buy_qty'] = exec_qty
                    state['total_buy_cost'] = exec_price * exec_qty
                    state['total_buy_comm'] = exec_comm
                    state['avg_buy_price'] = exec_price
                    state['hold_days'] = 0
                else:
                    state['buy_stage'] = 2
                    state['total_buy_qty'] += exec_qty
                    state['total_buy_cost'] += exec_price * exec_qty
                    state['total_buy_comm'] += exec_comm
                    state['avg_buy_price'] = state['total_buy_cost'] / state['total_buy_qty']

            elif order.issell():
                state['sell_qty'] += exec_qty
                state['sell_proceeds'] += exec_price * exec_qty
                state['sell_comm'] += exec_comm
                state['sell_date'] = exec_date
                state['sell_reason'] = order.info.get('sell_reason', 'timeout')

    def notify_trade(self, trade):
        if not trade.isclosed:
            return

        stock_code = trade.data._name
        state = self.states.get(stock_code)
        if not state:
            return

        buy_qty = state['total_buy_qty']
        buy_cost = state['total_buy_cost']
        sell_qty = state['sell_qty'] or buy_qty
        sell_proceeds = state['sell_proceeds']

        actual_buy_price = Decimal(str(round((buy_cost / buy_qty) if buy_qty > 0 else trade.price, 2)))
        actual_sell_price = Decimal(str(round((sell_proceeds / sell_qty) if sell_qty > 0 else trade.price, 2)))

        net_profit = float(trade.pnlcomm)
        profit_rate = (net_profit / buy_cost) if buy_cost > 0 else 0.0
        buy_date = state['buy_date'] or bt.num2date(trade.dtopen).date()
        sell_date = state['sell_date'] or bt.num2date(trade.dtclose).date()
        hold_days = state['hold_days'] if state['hold_days'] > 0 else (sell_date - buy_date).days

        self.trades_record.append({
            'stock_code': stock_code,
            'buy_date': buy_date,
            'sell_date': sell_date,
            'buy_price': actual_buy_price,
            'sell_price': actual_sell_price,
            'quantity': int(buy_qty),
            'hold_days': int(hold_days),
            'sell_reason': state.get('sell_reason') or 'timeout',
            'profit': round(Decimal(str(net_profit)), 2),
            'return_rate': Decimal(str(round(profit_rate, 4))),
            'min_diff_to_target': round(Decimal(str(state['last_closed_min_diff'])), 2)
            if state['last_closed_min_diff'] is not None else None,
            'min_diff_date': state['last_closed_min_diff_date'],
            'days_to_min_diff': state['last_closed_days_to_min_diff'],
        })

        # 在 notify_trade 完成后再清零状态，确保 hold_days / quantity 不归零
        self._reset_position_state(state)
