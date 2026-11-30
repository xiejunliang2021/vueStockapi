"""
连续涨停策略 - Backtrader 实现 (支持二次买入与动态止盈止损)
"""
import backtrader as bt
import logging
from datetime import date
import datetime
from decimal import Decimal

logger = logging.getLogger(__name__)

class LimitBreakStrategy(bt.Strategy):
    params = dict(
        profit_target=0.10,     # 止盈目标: 10%
        stop_loss=0.05,        # 止损: -5%（作为正数传入，内部取负）
        max_hold_days=30,      # 最大持仓天数
        lookback_days=20,      # 买点计算回溯天数: 20天
        max_wait_days=100,     # 买点等待最大天数
        debug_mode=True,       # 调试模式:是否打印所有形态检测日志
        position_pct=0.02,      # 每次买入占总资金的比例（2%）
    )

    def __init__(self):
        self.order = None              # 当前订单
        
        self.buy_price = None          # 首次买入价
        self.buy_quantity_first = 0    # 首次买入数量
        self.buy_quantity_second = 0   # 二次买入数量
        self.current_total_quantity = 0 # 当前持仓总数量
        self.avg_buy_price = None      # 平均持仓成本

        self.buy_stage = 0             # 0:无仓, 1:已买首笔, 2:已加仓
        
        self.buy_date = None           # 首次买入日期
        self.sell_date = None          # 卖出决定日期
        self.sell_reason = None        # 卖出原因
        self.hold_days = 0             # 持仓天数

        # 买点状态机
        self.target_buy_price = None   # 目标买入价格(买点)
        self.pattern_found_date = None # 形态确认日期
        
        # 买点差值跟踪
        self.min_diff_to_target = None
        self.min_diff_date = None
        self.days_to_min_diff = None
        
        self.trades_record = []        # 交易记录列表
        self.daily_values = []         # 每日资金记录
        self.limit = 0.096             # 涨停板比例

    def log(self, msg, level=logging.INFO, dt=None):
        dt = dt or self.datas[0].datetime.date(0)
        message = f'[{dt.isoformat()}] {msg}'
        logger.log(level, message)

    def next(self):
        current_date = self.datas[0].datetime.date(0)
        current_price = self.data.close[0]

        # 记录每日账户总价值
        self.daily_values.append({
            'date': current_date,
            'value': self.broker.getvalue()
        })

        if self.position:
            self.hold_days += 1
            
            # 计算当前盈亏率 (基于平均持仓成本)
            if self.avg_buy_price:
                profit_rate = (current_price - self.avg_buy_price) / self.avg_buy_price
                self.log(f'持仓检查 | 当前价:{current_price:.2f} | 均价:{self.avg_buy_price:.2f} | 盈亏率:{profit_rate:.2%} | 持仓天数:{self.hold_days}', level=logging.DEBUG)

                # 1. 二次买入检查 (仅在首次买入后触发)
                if self.buy_stage == 1 and current_price <= self.buy_price * 0.90:
                    self.log(f'📉 触发二次买入 | 当前价:{current_price:.2f} | 首次买入价:{self.buy_price:.2f} | 9折价:{self.buy_price * 0.90:.2f}', level=logging.WARNING)
                    
                    # 买入与首次买入同等数量的股票
                    if self.buy_quantity_first > 0:
                        size = self.buy_quantity_first
                        self.log(f'二次买入数量: {size}股', level=logging.INFO)
                        self.buy(size=size)
                        self.buy_stage = 2 # 标记为已加仓
                    else:
                        self.log(f'无法二次买入，首次买入数量为0', level=logging.ERROR)
                    return # 本周期只进行一次操作

                # 2. 止损检查 (优先级最高)
                if profit_rate <= -self.p.stop_loss:
                    self.sell_reason = '止损'
                    self.sell_date = current_date
                    self.log(f'🛑 止损卖出 | 亏损率: {profit_rate:.2%} | 止损线: {-self.p.stop_loss:.2%} | 价格: {current_price:.2f}', level=logging.WARNING)
                    self.close()
                    return

                # 3. 止盈检查
                if profit_rate >= self.p.profit_target:
                    self.sell_reason = '止盈'
                    self.sell_date = current_date
                    self.log(f'💰 止盈卖出 | 收益率: {profit_rate:.2%} | 止盈线: {self.p.profit_target:.2%} | 价格: {current_price:.2f}', level=logging.WARNING)
                    self.close()
                    return

            # 4. 超期检查
            if self.hold_days >= self.p.max_hold_days:
                self.sell_reason = f'超期({self.hold_days}天)'
                self.sell_date = current_date
                self.log(f'⏰ 超期卖出 | 持仓 {self.hold_days} 天 | 价格: {current_price:.2f}', level=logging.WARNING)
                self.close()
                return

        else: # 未持仓
            # 情况1: 已经有买点，等待价格触发
            if self.target_buy_price is not None:
                # 计算等待天数
                wait_days = (current_date - self.pattern_found_date).days
                
                # 检查是否超时
                if wait_days > self.p.max_wait_days:
                    self.log(f'买点等待超时({wait_days}天),放弃该买点 | 买点价格:{self.target_buy_price:.2f} | 当前价格:{current_price:.2f}', level=logging.INFO)
                    self.target_buy_price = None
                    self.pattern_found_date = None
                    return
                
                # 检查是否达到买点(当天最低价 <= 买点价格)
                current_low = self.data.low[0]  # 当天最低价
                current_open = self.data.open[0]  # 当天开盘价
                
                if current_low <= self.target_buy_price:
                    # 触发买入,优先使用开盘价(如果开盘价<买点)
                    if current_open < self.target_buy_price:
                        actual_buy_price = current_open
                        buy_reason = "开盘价触发"
                    else:
                        actual_buy_price = self.target_buy_price
                        buy_reason = "买点价格触发"
                    
                    self.buy_price = actual_buy_price  # 记录实际买入价 (首次买入价)
                    self.buy_date = current_date
                    self.hold_days = 0
                    self.sell_reason = None
                    self.log(f'价格触发买点! ({buy_reason}) | 买点:{self.target_buy_price:.2f} | 开盘:{current_open:.2f} | 最低:{current_low:.2f} | 收盘:{current_price:.2f} | 成交价:{actual_buy_price:.2f} | 等待天数:{wait_days}天', level=logging.WARNING)
                    
                    # 计算买入股数：使用总资金的position_pct比例
                    total_value = self.broker.getvalue()  # 当前总资金
                    buy_amount = total_value * self.p.position_pct  # 本次买入金额
                    size = int(buy_amount / actual_buy_price)  # 买入股数（向下取整）
                    
                    if size > 0:
                        self.log(f'买入股数计算 | 总资金:{total_value:.2f} | 买入金额:{buy_amount:.2f} | 买入价:{actual_buy_price:.2f} | 股数:{size}', level=logging.DEBUG)
                        self.buy(price=actual_buy_price, size=size, exectype=bt.Order.Limit)
                    else:
                        self.log(f'资金不足,无法买入 | 总资金:{total_value:.2f} | 需要金额:{buy_amount:.2f}', level=logging.ERROR)
                    
                    # 买入当天也更新一次最小差值（在清除买点状态前）
                    diff = current_low - self.target_buy_price
                    if self.min_diff_to_target is None or diff < self.min_diff_to_target:
                        self.min_diff_to_target = diff
                        self.min_diff_date = current_date
                        self.days_to_min_diff = (current_date - self.pattern_found_date).days
                        self.log(f'买入日更新最小差值 | 差值:{diff:.2f} | 距买点确定:{self.days_to_min_diff}天', level=logging.DEBUG)
                    
                    # 买入后清除买点状态
                    self.target_buy_price = None
                    self.pattern_found_date = None
                else:
                    # 未触发,继续等待
                    diff = current_low - self.target_buy_price  # 当天最低价 - 买点
                    if self.min_diff_to_target is None or diff < self.min_diff_to_target:
                        self.min_diff_to_target = diff
                        self.min_diff_date = current_date
                        self.days_to_min_diff = (current_date - self.pattern_found_date).days
                        self.log(f'更新最小差值 | 差值:{diff:.2f} | 日期:{current_date} | 距买点确定:{self.days_to_min_diff}天', level=logging.DEBUG)
                    
                    self.log(f'等待买点触发 | 买点:{self.target_buy_price:.2f} | 开盘:{current_open:.2f} | 最低:{current_low:.2f} | 收盘:{current_price:.2f} | 差异:{((current_low - self.target_buy_price) / self.target_buy_price * 100):+.2f}% | 已等待:{wait_days}天', level=logging.DEBUG)
            
            # 情况2: 尚未确定买点,检查形态
            else:
                if self.check_pattern():
                    buy_point = self.calculate_buy_price()
                    if buy_point:
                        self.target_buy_price = buy_point
                        self.pattern_found_date = current_date
                        # 初始化买点差值跟踪
                        self.min_diff_to_target = None
                        self.min_diff_date = None
                        self.days_to_min_diff = None
                        self.log(f'形态确认,买点已设定! | 买点价格:{buy_point:.2f} | 确认日期:{self.pattern_found_date} | 当前价:{current_price:.2f}', level=logging.WARNING)


    def check_pattern(self):
        current_date = self.datas[0].datetime.date(0)
        if self.p.debug_mode:
            self.log(f'检查形态...', level=logging.DEBUG)

        if len(self.data) < 5:
            if self.p.debug_mode:
                self.log(f'数据不足,只有{len(self.data)}根K线', level=logging.DEBUG)
            return False

        day0_open = self.data.open[0]
        day0_close = self.data.close[0]
        day1_open = self.data.open[-1]
        day1_close = self.data.close[-1]
        day2_close = self.data.close[-2]

        day0_is_bearish = day0_close < day0_open
        day1_is_bearish = day1_close < day1_open
        day1_lower_than_day2 = day1_close < day2_close

        if self.p.debug_mode:
            self.log(f'今天: 开{day0_open:.2f} 收{day0_close:.2f} 阴线:{day0_is_bearish}', level=logging.DEBUG)
            self.log(f'昨天: 开{day1_open:.2f} 收{day1_close:.2f} 阴线:{day1_is_bearish}', level=logging.DEBUG)
            self.log(f'前天: 收{day2_close:.2f}, 昨天<前天:{day1_lower_than_day2}', level=logging.DEBUG)

        if not (day0_is_bearish and day1_is_bearish and day1_lower_than_day2):
            if self.p.debug_mode:
                self.log(f'不满足连续下跌条件 | 今天阴线:{day0_is_bearish}, 昨天阴线:{day1_is_bearish}, 昨天<前天:{day1_lower_than_day2}', level=logging.DEBUG)
            return False

        self.log(f'✓ 连续两天阴线下跌 | 今天(阴线): 开{day0_open:.2f}→收{day0_close:.2f} | 昨天(阴线): 开{day1_open:.2f}→收{day1_close:.2f} | 前天: 收{day2_close:.2f}', level=logging.INFO)

        limit_count = 0
        idx = -2
        limit_details = []

        while abs(idx) <= len(self.data):
            is_limit = self.data.up_limit[idx] == 1
            close_price = self.data.close[idx]

            if is_limit:
                limit_count += 1
                limit_details.append(f"前{abs(idx)}天(收:{close_price:.2f}, up_limit=1)")
                idx -= 1
            else:
                if self.p.debug_mode:
                    self.log(f'前{abs(idx)}天非涨停: 收{close_price:.2f}, up_limit={self.data.up_limit[idx]}', level=logging.DEBUG)
                break

        self.log(f'涨停天数: {limit_count} 天', level=logging.INFO)
        if limit_details:
            self.log(f"详情: {', '.join(limit_details[:3])}", level=logging.INFO)

        if limit_count >= 2:
            self.log(f'✅ 满足买点形态：{limit_count}天涨停 + 2天连续阴线下跌', level=logging.INFO)
            return True
        else:
            self.log(f'涨停天数不足2天({limit_count}天)，不满足条件', level=logging.INFO)
            return False

    def calculate_buy_price(self):
        current_date = self.datas[0].datetime.date(0)
        self.log(f'📊 开始计算买点价格', level=logging.INFO)
        
        first_limit_idx = None
        idx = -2
        
        while idx >= -len(self.data):
            is_limit = self.data.up_limit[idx] == 1
            
            if is_limit:
                first_limit_idx = idx
                idx -= 1
            else:
                break

        if first_limit_idx is None:
            self.log(f'❌ 未找到涨停日，无法计算买点', level=logging.WARNING)
            return None
        
        t0_idx = first_limit_idx
        t0_date = self.datas[0].datetime.date(t0_idx)
        t0_close = self.data.close[t0_idx]
        
        self.log(f'✅ 第一个涨停日 t0: 前{abs(t0_idx)}天 | 日期:{t0_date} | 收盘:{t0_close:.2f}', level=logging.INFO)
        
        lookback_start_idx = t0_idx - self.p.lookback_days
        lookback_end_idx = t0_idx - 1
        
        self.log(f'🔍 检查回溯区间: 前{abs(lookback_start_idx)}天 至 前{abs(lookback_end_idx)}天 (共{self.p.lookback_days}天)', level=logging.DEBUG)
        
        if abs(lookback_start_idx) >= len(self.data):
            self.log(f'⚠️ 数据不足，无法回溯{self.p.lookback_days}天', level=logging.WARNING)
            return None
        
        has_limit_in_lookback = False
        limit_dates_in_lookback = []
        
        for i in range(lookback_start_idx, lookback_end_idx + 1):
            if abs(i) >= len(self.data):
                break
            
            if self.data.up_limit[i] == 1:
                has_limit_in_lookback = True
                limit_dates_in_lookback.append(self.datas[0].datetime.date(i))
        
        if has_limit_in_lookback:
            self.log(f'📈 场景B: 回溯区间内发现 {len(limit_dates_in_lookback)} 个涨停日', level=logging.INFO)
            if self.p.debug_mode and limit_dates_in_lookback:
                self.log(f'涨停日期: {limit_dates_in_lookback[:5]}', level=logging.DEBUG)
            
            close_prices = []
            for i in range(lookback_start_idx, lookback_end_idx + 1):
                if abs(i) >= len(self.data):
                    break
                close_prices.append(self.data.close[i])
            
            if not close_prices:
                self.log(f'❌ 场景B: 无法获取收盘价数据', level=logging.WARNING)
                return None
            
            buy_price = sum(close_prices) / len(close_prices)
            
            self.log(f'💰 场景B买点计算 | 样本数:{len(close_prices)}天 | 收盘价范围:[{min(close_prices):.2f}, {max(close_prices):.2f}] | 平均值:{buy_price:.2f}', level=logging.INFO)
            
        else:
            self.log(f'📉 场景A: 回溯区间内无涨停', level=logging.INFO)
            
            high_prices = []
            for i in range(t0_idx - 3, t0_idx):
                if abs(i) >= len(self.data):
                    break
                high_price = self.data.high[i]
                high_prices.append(high_price)
                self.log(f'  前{abs(i)}天最高价: {high_price:.2f}', level=logging.DEBUG)
            
            if not high_prices:
                self.log(f'❌ 场景A: 无法获取前3天最高价', level=logging.WARNING)
                return None
            
            buy_price = max(high_prices)
            
            self.log(f'💰 场景A买点计算 | 前3天最高价:{high_prices} | 最大值:{buy_price:.2f}', level=logging.INFO)
        
        return buy_price

    def notify_order(self, order):
        if order.status in [order.Submitted, order.Accepted]:
            return

        if order.status in [order.Completed]:
            if order.isbuy():
                # 首次买入
                if self.buy_stage == 0:
                    self.buy_price = order.executed.price
                    self.buy_quantity_first = order.executed.size
                    self.buy_stage = 1
                    self.avg_buy_price = order.executed.price
                    self._last_avg_buy_price = self.avg_buy_price
                    self.current_total_quantity = order.executed.size
                    self.log(f'✅ 首次买入成交 | 价格:{order.executed.price:.2f} | 数量:{order.executed.size}股 | 总量:{self.current_total_quantity} | 均价:{self.avg_buy_price:.2f}', level=logging.INFO)
                # 二次买入 (加仓)
                elif self.buy_stage == 2:
                    self.buy_quantity_second += order.executed.size
                    new_total_value = self.current_total_quantity * self.avg_buy_price + order.executed.size * order.executed.price
                    self.current_total_quantity += order.executed.size
                    self.avg_buy_price = new_total_value / self.current_total_quantity
                    self._last_avg_buy_price = self.avg_buy_price
                    self.log(f'✅ 二次买入成交 | 价格:{order.executed.price:.2f} | 数量:{order.executed.size}股 | 总量:{self.current_total_quantity} | 均价:{self.avg_buy_price:.2f}', level=logging.INFO)
                else:
                    self.log(f'警告: 未知买入阶段 {self.buy_stage}', level=logging.WARNING)

            elif order.issell():
                self.sell_price = order.executed.price
                self.log(f'💸 卖出成交 | 价格:{order.executed.price:.2f} | 数量:{order.executed.size}股 | 收益:{order.executed.pnl:.2f}', level=logging.INFO)
                
                # 记录卖出前的平均买入价，用于交易记录（由于之后可能会重置）
                if getattr(self, 'avg_buy_price', None) is not None:
                    self._last_avg_buy_price = self.avg_buy_price
                
                # 卖出后重置所有持仓相关状态
                self.buy_price = None
                self.buy_quantity_first = 0
                self.buy_quantity_second = 0
                self.current_total_quantity = 0
                self.avg_buy_price = None
                self.buy_stage = 0
                self.buy_date = None
                self.hold_days = 0

        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            if order.status == order.Margin:
                self.log(f'订单失败: 资金不足', level=logging.ERROR)
            else:
                self.log(f'订单失败: {order.getstatusname()}', level=logging.ERROR)
            # 如果是买入订单失败且当前无持仓，重置买点状态
            if order.isbuy() and not self.position:
                self.target_buy_price = None
                self.pattern_found_date = None

        self.order = None

    def notify_trade(self, trade):
        if trade.isclosed:
            # 直接使用 trade 对象的信息
            quantity = abs(trade.size) # 这里 trade.size 在 notify_trade 中是闭仓后的规模，通常是买入总和
            
            # Backtrader 的 trade 对象特性：
            # trade.price 在交易完成时，代表的是建仓（买入）时的平均价格
            actual_buy_price = Decimal(str(trade.price))
            
            # 卖出价可以使用之前在 notify_order 记录的 sell_price
            if getattr(self, 'sell_price', None) is not None:
                actual_sell_price = Decimal(str(self.sell_price))
            else:
                # 备用方案：通过盈亏反推卖出价
                actual_sell_price = actual_buy_price + (Decimal(str(trade.pnl)) / Decimal(str(quantity))) if quantity > 0 else Decimal('0.0')

            # 确保这些变量都是Decimal类型
            gross_profit = Decimal(str(trade.pnl))
            commission_rate = Decimal('0.0003')
            buy_cost = actual_buy_price * Decimal(str(quantity))
            sell_value = Decimal(str(actual_sell_price)) * Decimal(str(quantity))
            commission = (buy_cost + sell_value) * commission_rate
            
            profit = gross_profit
            profit_rate = (profit / buy_cost) if buy_cost != Decimal('0.0') else Decimal('0.0')

            
            trade_record = {
                'buy_date': bt.num2date(trade.dtopen).date().strftime('%Y-%m-%d'),
                'sell_date': bt.num2date(trade.dtclose).date().strftime('%Y-%m-%d'),
                'buy_price': round(actual_buy_price, 2),
                'sell_price': round(actual_sell_price, 2),
                'quantity': quantity,
                'hold_days': self.hold_days,
                'sell_reason': self.sell_reason or '未知',
                'profit': round(profit, 2),
                'return_rate': profit_rate,
                'min_diff_to_target': round(self.min_diff_to_target, 2) if self.min_diff_to_target is not None else None,
                'min_diff_date': self.min_diff_date.strftime('%Y-%m-%d') if self.min_diff_date else None,
                'days_to_min_diff': self.days_to_min_diff if self.days_to_min_diff is not None else None
            }
            self.log(f"DEBUG: trade_record created={trade_record}", level=logging.DEBUG)
            self.trades_record.append(trade_record)
            
            self.log(f'💰 交易完成 | 买入:{actual_buy_price:.2f} | 卖出:{actual_sell_price:.2f} | 数量:{quantity}股 | 盈亏:{profit:.2f} | 收益率:{profit_rate*100:.2f}% | 原因:{self.sell_reason}', level=logging.INFO)
