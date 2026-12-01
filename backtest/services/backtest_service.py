"""
自定义组合回测服务层：无未来函数、完整 A 股交易规则与费率模拟
"""
from datetime import date, timedelta
from decimal import Decimal
import logging
from typing import Dict, List, Optional

from basic.services.strategy_service import (
    StrategyService,
    StrategySignal,
    _is_tradable_buy,
    _is_tradable_sell,
    compute_dynamic_take_profit,
)
from ..bt_common import calculate_portfolio_metrics, save_backtest_result
from ..ma_filter import MAFilterConfig, MAFilterEvaluator

logger = logging.getLogger(__name__)


class Position:
    """持仓信息（绑定触发该仓位的原始信号，避免按买入日反查信号失效）"""

    def __init__(
        self,
        stock_code: str,
        quantity: int,
        entry_price: Decimal,
        entry_date: date,
        buy_commission: Decimal,
        signal: Optional[StrategySignal] = None,
        strategy_type: str = '龙回头',
    ):
        self.stock_code = stock_code
        self.quantity = quantity
        self.entry_price = Decimal(str(entry_price))
        self.entry_date = entry_date
        self.buy_commission = Decimal(str(buy_commission))
        self.buy_cost = self.entry_price * self.quantity
        self.signal = signal
        self.strategy_type = strategy_type

    def get_value(self, current_price) -> Decimal:
        return self.quantity * Decimal(str(current_price))


class Portfolio:
    """投资组合（含 A 股佣金、最低5元、卖出印花税及滑点）"""

    def __init__(
        self,
        initial_capital: Decimal,
        commission_rate: float = 0.0003,
        stamp_duty: float = 0.0005,
        min_commission: float = 5.0,
        slippage: float = 0.0,
    ):
        self.initial_capital = Decimal(str(initial_capital))
        self.cash = Decimal(str(initial_capital))
        self.commission_rate = Decimal(str(commission_rate))
        self.stamp_duty = Decimal(str(stamp_duty))
        self.min_commission = Decimal(str(min_commission))
        self.slippage = Decimal(str(slippage))
        self.positions: Dict[str, Position] = {}
        self.last_known_prices: Dict[str, Decimal] = {}
        self.history: List[Dict] = []

    def _calc_buy_commission(self, turnover: Decimal) -> Decimal:
        if turnover <= 0:
            return Decimal('0')
        return max(turnover * self.commission_rate, self.min_commission)

    def _calc_sell_commission(self, turnover: Decimal) -> Decimal:
        if turnover <= 0:
            return Decimal('0')
        return max(turnover * self.commission_rate, self.min_commission) + turnover * self.stamp_duty

    def buy(
        self,
        stock_code: str,
        price: float,
        trade_date: date,
        capital_to_invest: Decimal,
        signal: Optional[StrategySignal] = None,
        strategy_type: str = '龙回头',
    ) -> bool:
        exec_price = Decimal(str(price)) * (Decimal('1') + self.slippage)
        if exec_price <= 0:
            return False

        usable_capital = min(capital_to_invest, self.cash)
        # 为佣金留出缓冲，确保扣除最低5元佣金后现金不为负
        max_shares = int((usable_capital / exec_price) // 100) * 100
        while max_shares >= 100:
            cost = exec_price * max_shares
            comm = self._calc_buy_commission(cost)
            if cost + comm <= self.cash:
                break
            max_shares -= 100

        if max_shares < 100:
            return False

        cost = exec_price * max_shares
        comm = self._calc_buy_commission(cost)
        self.cash -= (cost + comm)

        self.positions[stock_code] = Position(
            stock_code=stock_code,
            quantity=max_shares,
            entry_price=exec_price,
            entry_date=trade_date,
            buy_commission=comm,
            signal=signal,
            strategy_type=strategy_type,
        )
        self.last_known_prices[stock_code] = exec_price
        return True

    def sell(self, stock_code: str, price: float, trade_date: date, sell_reason: str = 'timeout') -> Optional[Dict]:
        if stock_code not in self.positions:
            return None

        position = self.positions.pop(stock_code)
        exec_price = Decimal(str(price)) * (Decimal('1') - self.slippage)
        proceeds = position.quantity * exec_price
        sell_comm = self._calc_sell_commission(proceeds)
        self.cash += (proceeds - sell_comm)

        profit = proceeds - position.buy_cost - position.buy_commission - sell_comm
        return_rate = (profit / position.buy_cost) if position.buy_cost > 0 else Decimal('0')
        hold_days = (trade_date - position.entry_date).days

        return {
            'stock_code': stock_code,
            'buy_date': position.entry_date,
            'buy_price': position.entry_price.quantize(Decimal('0.01')),
            'sell_date': trade_date,
            'sell_price': exec_price.quantize(Decimal('0.01')),
            'sell_reason': sell_reason,
            'quantity': position.quantity,
            'profit': profit.quantize(Decimal('0.01')),
            'return_rate': return_rate.quantize(Decimal('0.0001')),
            'strategy_type': position.strategy_type,
            'hold_days': hold_days,
        }

    def get_total_value(self, current_prices: Dict[str, Dict]) -> Decimal:
        stock_value = Decimal('0')
        for stock_code, position in self.positions.items():
            price_data = current_prices.get(stock_code, {})
            if price_data and 'close' in price_data:
                price = Decimal(str(price_data['close']))
                self.last_known_prices[stock_code] = price
            else:
                price = self.last_known_prices.get(stock_code, position.entry_price)
            stock_value += position.get_value(price)
        return self.cash + stock_value

    def record_daily_value(self, trade_date: date, current_prices: Dict):
        for code, bar in current_prices.items():
            if 'close' in bar:
                self.last_known_prices[code] = Decimal(str(bar['close']))
        total_value = self.get_total_value(current_prices)
        self.history.append({'date': trade_date, 'value': float(total_value)})


class DragonTurnStrategy:
    """龙回头策略（无未来函数 + 严格 T+1 + 均线过滤/破位出场 + 止损优先 + 真实撮合价）"""

    def __init__(
        self,
        buy_timeout_days: int = 10,
        hold_timeout_days: int = 60,
        ma_evaluator: Optional[MAFilterEvaluator] = None,
        enable_stop_loss: bool = True,
        enable_timeout_exit: bool = True,
    ):
        self.buy_timeout_days = buy_timeout_days
        self.hold_timeout_days = hold_timeout_days
        self.ma_evaluator = ma_evaluator
        self.enable_stop_loss = enable_stop_loss
        self.enable_timeout_exit = enable_timeout_exit

    def should_sell(
        self,
        position: Position,
        bar: Dict,
        current_date: date,
        is_last_bar: bool = False,
    ) -> tuple:
        if not bar:
            return False, '', 0.0

        # 严格 T+1：买入当日不可卖出
        if current_date <= position.entry_date:
            return False, '', 0.0

        signal = position.signal
        open_p = bar.get('open', 0.0)
        high_p = bar.get('high', 0.0)
        low_p = bar.get('low', 0.0)
        close_p = bar.get('close', 0.0)

        # 0. T-1 收盘均线破位 -> T 日开盘市价卖出（开盘即决定，优先级最高）
        if self.ma_evaluator and self.ma_evaluator.should_exit(position.stock_code, current_date):
            if _is_tradable_sell(bar):
                return True, 'ma_exit', open_p
            if is_last_bar:
                return True, 'end_of_backtest', close_p
            return False, '', 0.0

        # 1. 止损优先于止盈（止盈按实际成交价动态联动）
        if signal:
            if self.enable_stop_loss:
                stop_loss_pt = float(signal.stop_loss_point)
                if low_p <= stop_loss_pt and _is_tradable_sell(bar):
                    fill_price = open_p if open_p <= stop_loss_pt else stop_loss_pt
                    return True, 'stop_loss', fill_price

            take_profit_pt = compute_dynamic_take_profit(
                float(position.entry_price),
                float(signal.first_buy_point),
                float(signal.take_profit_point),
            )
            if high_p >= take_profit_pt and _is_tradable_sell(bar):
                fill_price = open_p if open_p >= take_profit_pt else take_profit_pt
                return True, 'take_profit', fill_price

        # 2. 持仓超时（按当日收盘价）
        if self.enable_timeout_exit:
            days_held = (current_date - position.entry_date).days
            if days_held >= self.hold_timeout_days and _is_tradable_sell(bar):
                return True, 'timeout', close_p

        # 3. 回测末日强制平仓
        if is_last_bar:
            return True, 'end_of_backtest', close_p

        return False, '', 0.0

    def should_buy(self, signal: StrategySignal, bar: Dict, current_date: date) -> tuple:
        if not bar:
            return False, 0.0

        # 严格消除未来函数：仅在信号日之后、截止日前检查买点
        buy_deadline = signal.signal_date + timedelta(days=self.buy_timeout_days)
        if not (signal.signal_date < current_date <= buy_deadline):
            return False, 0.0

        # 均线买入过滤（T-1 收盘校验，不满足则当日不买，保留在待买池继续观察）
        if self.ma_evaluator and not self.ma_evaluator.can_buy(signal.stock_code, current_date):
            return False, 0.0

        if not _is_tradable_buy(bar):
            return False, 0.0

        first_buy_pt = float(signal.first_buy_point)
        open_p = bar.get('open', 0.0)
        low_p = bar.get('low', 0.0)

        if low_p <= first_buy_pt:
            fill_price = open_p if open_p <= first_buy_pt else first_buy_pt
            return True, fill_price

        return False, 0.0


class BacktestService:
    """自定义组合回测服务（纯只读 Oracle，事务写 MySQL）"""

    def run_backtest(
        self,
        strategy_name: str,
        start_date: date,
        end_date: date,
        initial_capital: Decimal,
        capital_per_stock_ratio: Decimal,
        strategy_type: str = '龙回头',
        buy_timeout_days: int = 10,
        hold_timeout_days: int = 60,
        stock_code: Optional[str] = None,
        commission: float = 0.0003,
        slippage: float = 0.0,
        db_alias: str = 'default',
        ma_config: Optional[MAFilterConfig] = None,
        task_id: Optional[str] = None,
        created_by_id: Optional[int] = None,
        backtest_record=None,
    ) -> Dict:
        ma_config = ma_config or MAFilterConfig()
        strategy_service = StrategyService(db_alias=db_alias)

        signals = strategy_service.get_signals_for_backtest(
            start_date=start_date,
            end_date=end_date,
            strategy_type=strategy_type if strategy_type != '全部' else None,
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
                engine_type='custom',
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

        stock_codes = list({s.stock_code for s in signals})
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

        portfolio = Portfolio(
            initial_capital=initial_capital,
            commission_rate=commission,
            stamp_duty=0.0005,
            min_commission=5.0,
            slippage=slippage,
        )
        backtest_strategy = DragonTurnStrategy(
            buy_timeout_days=buy_timeout_days,
            hold_timeout_days=hold_timeout_days,
            ma_evaluator=ma_evaluator,
            enable_stop_loss=ma_config.enable_stop_loss,
            enable_timeout_exit=ma_config.enable_timeout_exit,
        )
        trade_logs: List[Dict] = []

        # 待买信号滚动池（不再只看当日 signals_by_date）
        signals_by_date: Dict[date, List[StrategySignal]] = {}
        for sig in signals:
            signals_by_date.setdefault(sig.signal_date, []).append(sig)
        pending_signals: Dict[str, Dict] = {}

        trading_days = sorted(d for d in price_data.keys() if d >= start_date)
        total_days = len(trading_days)

        for idx, trade_date in enumerate(trading_days, 1):
            is_last_bar = idx == total_days
            current_prices = price_data.get(trade_date, {})

            # 1. 激活 signal_date < trade_date <= deadline 的候选信号
            for sig_date, sig_list in list(signals_by_date.items()):
                if sig_date < trade_date:
                    for sig in sig_list:
                        deadline = min(sig.signal_date + timedelta(days=buy_timeout_days), end_date)
                        if trade_date <= deadline and sig.stock_code not in pending_signals and sig.stock_code not in portfolio.positions:
                            pending_signals[sig.stock_code] = {'signal': sig, 'deadline': deadline}
                    signals_by_date.pop(sig_date, None)

            # 2. 检查已持仓股票的卖出条件（T+1 已校验）
            for code in list(portfolio.positions.keys()):
                position = portfolio.positions[code]
                bar = current_prices.get(code, {})
                if not bar and is_last_bar:
                    fallback_close = float(portfolio.last_known_prices.get(code, position.entry_price))
                    bar = {'open': fallback_close, 'high': fallback_close, 'low': fallback_close, 'close': fallback_close, 'volume': 1}
                should_sell, sell_reason, sell_price = backtest_strategy.should_sell(
                    position, bar, trade_date, is_last_bar=is_last_bar
                )
                if should_sell:
                    trade_log = portfolio.sell(code, sell_price, trade_date, sell_reason=sell_reason)
                    if trade_log:
                        trade_logs.append(trade_log)

            # 3. 检查待买池买入条件（仅在 [start_date, end_date] 内开新仓）
            if start_date <= trade_date <= end_date:
                total_val = portfolio.get_total_value(current_prices)
                for code in list(pending_signals.keys()):
                    entry = pending_signals[code]
                    if trade_date > entry['deadline']:
                        pending_signals.pop(code, None)
                        continue
                    if code in portfolio.positions:
                        pending_signals.pop(code, None)
                        continue
                    bar = current_prices.get(code, {})
                    should_buy, buy_price = backtest_strategy.should_buy(entry['signal'], bar, trade_date)
                    if should_buy:
                        capital_to_invest = total_val * capital_per_stock_ratio
                        if portfolio.buy(
                            code,
                            buy_price,
                            trade_date,
                            capital_to_invest,
                            signal=entry['signal'],
                            strategy_type=entry['signal'].strategy_type,
                        ):
                            pending_signals.pop(code, None)

            # 4. 记录当日收盘净值
            portfolio.record_daily_value(trade_date, current_prices)

        metrics = calculate_portfolio_metrics(portfolio.history, trade_logs, initial_capital)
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
            engine_type='custom',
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
