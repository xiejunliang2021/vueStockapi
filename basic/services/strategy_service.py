"""
策略服务层：封装策略数据访问和业务逻辑
"""
from typing import List, Dict, Optional
from datetime import date, timedelta
from django.db.models import Q
from ..models import PolicyDetails, StockDailyData, Code
import logging
from decimal import Decimal

logger = logging.getLogger(__name__)

ORACLE_IN_CHUNK_SIZE = 800


def _chunked(items: List[str], size: int = ORACLE_IN_CHUNK_SIZE):
    """将列表按指定大小分片，避免 Oracle ORA-01795 (IN 子句超过 1000 项)"""
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _build_in_q(field_name: str, values: List[str]) -> Q:
    """构建分片 IN 查询条件，规避 Oracle ORA-01795"""
    q = Q()
    for chunk in _chunked(list(values)):
        q |= Q(**{f"{field_name}__in": chunk})
    return q


def _is_tradable_buy(bar: Dict) -> bool:
    """检查当日是否可买入：未停牌（成交量>0）且非一字涨停"""
    if not bar or bar.get('volume', 0) <= 0:
        return False
    up_limit = bar.get('up_limit', 0) or 0
    if up_limit > 0 and bar.get('high', 0) == bar.get('low', 0) and bar.get('low', 0) >= up_limit - 1e-4:
        return False
    return True


def _is_tradable_sell(bar: Dict) -> bool:
    """检查当日是否可卖出：未停牌（成交量>0）且非一字跌停"""
    if not bar or bar.get('volume', 0) <= 0:
        return False
    down_limit = bar.get('down_limit', 0) or 0
    if down_limit > 0 and bar.get('high', 0) == bar.get('low', 0) and bar.get('high', 0) <= down_limit + 1e-4:
        return False
    return True


def compute_dynamic_take_profit(
    actual_buy_price: float,
    first_buy_point: float,
    signal_take_profit: float,
) -> float:
    """按实际买入成交价与信号原定止盈幅度动态联动计算止盈价"""
    if actual_buy_price > 0 and first_buy_point > 0 and signal_take_profit > 0:
        tp_ratio = signal_take_profit / first_buy_point
        return round(actual_buy_price * tp_ratio, 2)
    return signal_take_profit


class StrategySignal:
    """策略信号数据传输对象（DTO）"""

    def __init__(self, signal_dict):
        self.stock_code = signal_dict['stock_code']
        self.stock_name = signal_dict['stock_name']
        self.signal_date = signal_dict['signal_date']
        self.first_buy_point = Decimal(str(signal_dict['first_buy_point']))
        self.second_buy_point = Decimal(str(signal_dict.get('second_buy_point', 0)))
        self.stop_loss_point = Decimal(str(signal_dict['stop_loss_point']))
        self.take_profit_point = Decimal(str(signal_dict['take_profit_point']))
        self.strategy_type = signal_dict.get('strategy_type', '龙回头')
        self.policy_id = signal_dict.get('policy_id')

    def to_dict(self):
        return {
            'stock_code': self.stock_code,
            'stock_name': self.stock_name,
            'signal_date': self.signal_date,
            'first_buy_point': float(self.first_buy_point),
            'second_buy_point': float(self.second_buy_point),
            'stop_loss_point': float(self.stop_loss_point),
            'take_profit_point': float(self.take_profit_point),
            'strategy_type': self.strategy_type,
        }


class StrategyService:
    """策略服务类"""

    def __init__(self, db_alias: str = 'default'):
        self.db_alias = db_alias

    def get_signals_for_backtest(
        self,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        strategy_type: Optional[str] = None,
        status: Optional[str] = None,
        stock_codes: Optional[List[str]] = None,
        stock_code: Optional[str] = None,
        exclude_st: bool = True,
        exclude_cyb: bool = True,
        limit: Optional[int] = None
    ) -> List[StrategySignal]:
        """
        获取回测所需的策略信号（数据库端关联过滤，避免 ORA-01795）
        """
        logger.info(f"获取策略信号: {start_date} 到 {end_date}, 状态: {status}, db={self.db_alias}")

        query = Q()

        if start_date and end_date:
            query &= Q(date__range=(start_date, end_date))
        elif start_date:
            query &= Q(date__gte=start_date)
        elif end_date:
            query &= Q(date__lte=end_date)

        if strategy_type and strategy_type != '全部':
            query &= Q(strategy_type=strategy_type)

        if status:
            query &= Q(current_status=status)

        if stock_code:
            query &= Q(stock__ts_code=stock_code)

        if stock_codes:
            query &= _build_in_q('stock__ts_code', list(stock_codes))

        if exclude_st:
            query &= ~Q(stock__name__icontains='ST')

        if exclude_cyb:
            # 统一排除创业板(300/301)、科创板(688)及北交所(.BJ)
            query &= ~(
                Q(stock__ts_code__startswith='30')
                | Q(stock__ts_code__startswith='688')
                | Q(stock__ts_code__endswith='.BJ')
            )

        signals_qs = (
            PolicyDetails.objects.using(self.db_alias)
            .filter(query)
            .select_related('stock')
            .order_by('date')
        )

        if limit:
            signals_qs = signals_qs[:limit]

        signals = []
        for policy in signals_qs:
            signal_dict = {
                'stock_code': policy.stock.ts_code,
                'stock_name': policy.stock.name,
                'signal_date': policy.date,
                'first_buy_point': policy.first_buy_point,
                'second_buy_point': policy.second_buy_point or 0,
                'stop_loss_point': policy.stop_loss_point,
                'take_profit_point': policy.take_profit_point,
                'strategy_type': policy.strategy_type,
                'policy_id': policy.id,
            }
            signals.append(StrategySignal(signal_dict))

        logger.info(f"找到 {len(signals)} 个策略信号")
        return signals

    def get_price_data(
        self,
        stock_codes: List[str],
        start_date: date,
        end_date: date
    ) -> Dict[date, Dict[str, Dict]]:
        """
        获取指定股票在指定时间范围的完整 OHLCV + 涨跌停价格数据（分片查询规避 ORA-01795）

        Returns:
            {date: {stock_code: {'open', 'high', 'low', 'close', 'volume', 'up_limit', 'down_limit'}}}
        """
        unique_codes = list(dict.fromkeys(stock_codes))
        if not unique_codes:
            return {}

        logger.info(f"获取 {len(unique_codes)} 只股票的价格数据 ({start_date} ~ {end_date}, db={self.db_alias})")

        price_map: Dict[date, Dict[str, Dict]] = {}
        record_count = 0

        for chunk in _chunked(unique_codes):
            daily_data = (
                StockDailyData.objects.using(self.db_alias)
                .filter(
                    stock__ts_code__in=chunk,
                    trade_date__range=(start_date, end_date),
                )
                .values(
                    'trade_date',
                    'stock__ts_code',
                    'open',
                    'high',
                    'low',
                    'close',
                    'volume',
                    'up_limit',
                    'down_limit',
                )
            )

            for record in daily_data:
                trade_date = record['trade_date']
                stock_code = record['stock__ts_code']

                if trade_date not in price_map:
                    price_map[trade_date] = {}

                price_map[trade_date][stock_code] = {
                    'open': float(record['open']),
                    'high': float(record['high']),
                    'low': float(record['low']),
                    'close': float(record['close']),
                    'volume': int(record['volume'] or 0),
                    'up_limit': float(record['up_limit'] or 0),
                    'down_limit': float(record['down_limit'] or 0),
                }
                record_count += 1

        logger.info(f"获取到 {record_count} 条价格记录，覆盖 {len(price_map)} 个交易日")
        return price_map

    def track_active_signals(
        self,
        as_of_date: date,
        lookback_days: int = 120,
        buy_timeout_days: int = 10,
        hold_timeout_days: int = 60,
    ) -> Dict[str, int]:
        """
        独立且不受模拟资金约束的活跃信号跟踪器（仅供每日收盘后定时任务使用）。
        批量读取活跃 PolicyDetails('L') 与区间日线，精准更新买卖点时间与最终状态。
        """
        start_window = as_of_date - timedelta(days=lookback_days)
        active_policies = list(
            PolicyDetails.objects.using(self.db_alias)
            .filter(current_status='L', date__gte=start_window, date__lte=as_of_date)
            .select_related('stock')
            .order_by('date')
        )

        if not active_policies:
            logger.info("没有需要跟踪的活跃 PolicyDetails 记录")
            return {'total': 0, 'updated': 0, 'succeeded': 0, 'failed': 0}

        stock_codes = list({p.stock.ts_code for p in active_policies})
        min_date = min(p.date for p in active_policies)
        price_map = self.get_price_data(stock_codes, min_date, as_of_date)
        trading_days = sorted(price_map.keys())

        updated = 0
        succeeded = 0
        failed = 0

        for policy in active_policies:
            code = policy.stock.ts_code
            signal_date = policy.date
            buy_deadline = signal_date + timedelta(days=buy_timeout_days)
            first_buy_pt = float(policy.first_buy_point)
            second_buy_pt = float(policy.second_buy_point or 0)
            stop_loss_pt = float(policy.stop_loss_point)
            take_profit_pt = float(policy.take_profit_point)

            entry_date = policy.first_buy_time
            entry_price = float(policy.holding_price) if policy.holding_price and policy.holding_price > 0 else None
            second_buy_date = policy.second_buy_time
            changed = False

            for trade_date in trading_days:
                if trade_date <= signal_date:
                    continue
                bar = price_map.get(trade_date, {}).get(code)
                if not bar:
                    continue

                if entry_date is None:
                    if trade_date > buy_deadline:
                        policy.current_status = 'F'
                        policy.holding_profit = Decimal('0')
                        changed = True
                        failed += 1
                        break

                    if bar['low'] <= first_buy_pt and _is_tradable_buy(bar):
                        fill_price = bar['open'] if bar['open'] <= first_buy_pt else first_buy_pt
                        entry_date = trade_date
                        entry_price = fill_price
                        policy.first_buy_time = trade_date
                        policy.holding_price = Decimal(str(round(fill_price, 2)))
                        changed = True
                    continue

                # 已买入后，严格 T+1：买入次日起检查卖出/加仓
                if trade_date <= entry_date:
                    continue

                if second_buy_pt > 0 and second_buy_date is None and bar['low'] <= second_buy_pt and _is_tradable_buy(bar):
                    second_buy_date = trade_date
                    policy.second_buy_time = trade_date
                    changed = True

                # 止损优先于止盈，避免乐观偏差（止盈按实际成交价动态联动）
                effective_tp_pt = compute_dynamic_take_profit(
                    entry_price or first_buy_pt,
                    first_buy_pt,
                    take_profit_pt,
                )
                sell_reason = None
                sell_price = None
                if bar['low'] <= stop_loss_pt:
                    sell_reason = 'stop_loss'
                    sell_price = bar['open'] if bar['open'] <= stop_loss_pt else stop_loss_pt
                elif bar['high'] >= effective_tp_pt:
                    sell_reason = 'take_profit'
                    sell_price = bar['open'] if bar['open'] >= effective_tp_pt else effective_tp_pt
                elif (trade_date - entry_date).days >= hold_timeout_days:
                    sell_reason = 'timeout'
                    sell_price = bar['close']

                if sell_reason and _is_tradable_sell(bar):
                    profit_pct = ((sell_price / entry_price) - 1.0) * 100.0 if entry_price else 0.0
                    policy.holding_profit = Decimal(str(round(profit_pct, 2)))
                    if sell_reason == 'take_profit':
                        policy.take_profit_time = trade_date
                        policy.current_status = 'S'
                        succeeded += 1
                    else:
                        if sell_reason == 'stop_loss':
                            policy.stop_loss_time = trade_date
                        policy.current_status = 'F'
                        failed += 1
                    changed = True
                    break

            # 若仍未买入且截止日期已过
            if entry_date is None and policy.current_status == 'L' and as_of_date > buy_deadline:
                policy.current_status = 'F'
                policy.holding_profit = Decimal('0')
                changed = True
                failed += 1

            if changed:
                try:
                    policy.save(using=self.db_alias)
                    updated += 1
                except Exception as exc:
                    logger.error(f"保存策略跟踪状态失败 ({code} @ {signal_date}): {exc}")

        summary = {
            'total': len(active_policies),
            'updated': updated,
            'succeeded': succeeded,
            'failed': failed,
        }
        logger.info(f"活跃信号跟踪完成: {summary}")
        return summary

    def update_strategy_result(
        self,
        stock_code: str,
        signal_date: date,
        result_type: str,
        execution_date: date,
        profit_rate: Optional[float] = None
    ):
        """
        更新单条策略执行结果（保留用于显式信号维护，回测默认不再调用以免污染线上表）
        """
        try:
            from django.db import connections

            conn = connections[self.db_alias]
            try:
                conn.ensure_connection()
            except Exception as conn_err:
                logger.warning(f"数据库连接检查失败，尝试重连: {conn_err}")
                conn.close()
                conn.connect()

            policy = PolicyDetails.objects.using(self.db_alias).get(
                stock__ts_code=stock_code,
                date=signal_date
            )

            if result_type == 'first_buy':
                policy.first_buy_time = execution_date
            elif result_type == 'second_buy':
                policy.second_buy_time = execution_date
            elif result_type == 'take_profit':
                policy.take_profit_time = execution_date
                policy.current_status = 'S'
            elif result_type in ['stop_loss', 'timeout']:
                if result_type == 'stop_loss':
                    policy.stop_loss_time = execution_date
                policy.current_status = 'F'

            if profit_rate is not None:
                policy.holding_profit = Decimal(str(profit_rate * 100))

            policy.save(using=self.db_alias)

        except PolicyDetails.DoesNotExist:
            logger.warning(f"策略不存在: {stock_code} @ {signal_date}")
        except Exception as e:
            logger.error(f"更新策略结果失败: {e}")
