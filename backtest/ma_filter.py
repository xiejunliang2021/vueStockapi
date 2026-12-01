"""
均线过滤与均线破位出场模块（无未来函数，支持 SMA / EMA 与单/双均线组合）

核心原则：
1. 严格无未来函数：交易日 T 开盘前仅使用严格早于 T 的最近一个有效交易日 (T-1) 的收盘价与均线值。
2. 停牌隔离：仅使用 volume > 0 的真实交易日计算均线，避免停牌前值填充拉平均线。
3. 引擎一致：自定义回测引擎与 Backtrader 引擎共用同一套 MAFilterEvaluator，确保判断结果完全一致。
"""
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Tuple

import pandas as pd


@dataclass(frozen=True)
class MAFilterConfig:
    """均线过滤与出场规则配置"""

    enable_ma_price_filter: bool = False
    ma_price_period: int = 30
    enable_ma_cross_filter: bool = False
    ma_short_period: int = 18
    ma_long_period: int = 60
    ma_logic: str = 'and'               # 'and' | 'or'
    ma_type: str = 'sma'                # 'sma' | 'ema'
    enable_ma_exit: Optional[bool] = None
    enable_stop_loss: bool = True
    enable_timeout_exit: bool = True

    @property
    def has_ma_filter(self) -> bool:
        return bool(self.enable_ma_price_filter or self.enable_ma_cross_filter)

    @property
    def should_ma_exit(self) -> bool:
        if not self.has_ma_filter:
            return False
        if self.enable_ma_exit is None:
            return True
        return bool(self.enable_ma_exit)

    @property
    def max_period(self) -> int:
        periods: List[int] = []
        if self.enable_ma_price_filter:
            periods.append(int(self.ma_price_period))
        if self.enable_ma_cross_filter:
            periods.append(int(self.ma_short_period))
            periods.append(int(self.ma_long_period))
        return max(periods) if periods else 0

    @property
    def warmup_calendar_days(self) -> int:
        """为确保 start_date 当日可计算出最长周期均线所需向前预热的自然日数"""
        if self.max_period <= 0:
            return 0
        # 交易日约占自然日 2/3，预留 2 倍 + 30 天缓冲覆盖节假日与停牌
        return self.max_period * 2 + 30

    def to_params_dict(self) -> Dict:
        return {
            'enable_ma_price_filter': self.enable_ma_price_filter,
            'ma_price_period': self.ma_price_period,
            'enable_ma_cross_filter': self.enable_ma_cross_filter,
            'ma_short_period': self.ma_short_period,
            'ma_long_period': self.ma_long_period,
            'ma_logic': self.ma_logic,
            'ma_type': self.ma_type,
            'enable_ma_exit': self.should_ma_exit if self.has_ma_filter else False,
            'enable_stop_loss': self.enable_stop_loss,
            'enable_timeout_exit': self.enable_timeout_exit,
        }

    @classmethod
    def from_params(cls, params: Optional[Dict] = None) -> 'MAFilterConfig':
        if not params:
            return cls()
        return cls(
            enable_ma_price_filter=bool(params.get('enable_ma_price_filter', False)),
            ma_price_period=int(params.get('ma_price_period', 30)),
            enable_ma_cross_filter=bool(params.get('enable_ma_cross_filter', False)),
            ma_short_period=int(params.get('ma_short_period', 18)),
            ma_long_period=int(params.get('ma_long_period', 60)),
            ma_logic=str(params.get('ma_logic', 'and')).lower(),
            ma_type=str(params.get('ma_type', 'sma')).lower(),
            enable_ma_exit=params.get('enable_ma_exit', None),
            enable_stop_loss=bool(params.get('enable_stop_loss', True)),
            enable_timeout_exit=bool(params.get('enable_timeout_exit', True)),
        )


def _compute_ma(series: pd.Series, period: int, ma_type: str) -> pd.Series:
    if ma_type == 'ema':
        return series.ewm(span=period, adjust=False, min_periods=period).mean()
    return series.rolling(window=period, min_periods=period).mean()


def _to_date(val) -> date:
    if isinstance(val, pd.Timestamp):
        return val.date()
    if hasattr(val, 'date') and callable(val.date):
        return val.date()
    return val


class MAFilterEvaluator:
    """
    预计算每只股票各有效交易日收盘时的均线条件状态，
    提供 O(log N) 的 T-1 收盘查询接口：can_buy(stock_code, T) / should_exit(stock_code, T)。
    """

    def __init__(self, config: MAFilterConfig):
        self.config = config
        # {stock_code: (sorted_dates, satisfied_list, valid_ma_list)}
        self._cache: Dict[str, Tuple[List[date], List[bool], List[bool]]] = {}

    def _build_for_stock(self, stock_code: str, date_close_pairs: List[Tuple[date, float]]):
        if not date_close_pairs or not self.config.has_ma_filter:
            return

        # 按日期升序去重（同日保留最后一条）
        dedup: Dict[date, float] = {}
        for dt, close_val in date_close_pairs:
            dedup[_to_date(dt)] = float(close_val)
        sorted_dates = sorted(dedup.keys())
        closes = pd.Series([dedup[d] for d in sorted_dates], dtype='float64')

        ma_price = (
            _compute_ma(closes, self.config.ma_price_period, self.config.ma_type)
            if self.config.enable_ma_price_filter
            else None
        )
        ma_short = (
            _compute_ma(closes, self.config.ma_short_period, self.config.ma_type)
            if self.config.enable_ma_cross_filter
            else None
        )
        ma_long = (
            _compute_ma(closes, self.config.ma_long_period, self.config.ma_type)
            if self.config.enable_ma_cross_filter
            else None
        )

        satisfied_list: List[bool] = []
        valid_ma_list: List[bool] = []
        use_or = self.config.ma_logic == 'or'

        for i in range(len(sorted_dates)):
            conds: List[bool] = []
            valid_flags: List[bool] = []

            if ma_price is not None:
                mp = ma_price.iloc[i]
                is_valid = pd.notna(mp)
                valid_flags.append(is_valid)
                conds.append(bool(is_valid and closes.iloc[i] > mp))

            if ma_short is not None and ma_long is not None:
                ms = ma_short.iloc[i]
                ml = ma_long.iloc[i]
                is_valid = pd.notna(ms) and pd.notna(ml)
                valid_flags.append(is_valid)
                conds.append(bool(is_valid and ms > ml))

            all_valid = all(valid_flags) if valid_flags else False
            if not conds:
                satisfied = True
            elif use_or:
                satisfied = any(conds)
            else:
                satisfied = all(conds)

            satisfied_list.append(satisfied)
            valid_ma_list.append(all_valid)

        self._cache[stock_code] = (sorted_dates, satisfied_list, valid_ma_list)

    @classmethod
    def from_price_data(
        cls,
        price_data: Dict[date, Dict[str, Dict]],
        config: MAFilterConfig,
    ) -> 'MAFilterEvaluator':
        """
        从 StrategyService.get_price_data 返回的 {trade_date: {stock_code: bar}} 构建评估器。
        """
        evaluator = cls(config)
        if not config.has_ma_filter or not price_data:
            return evaluator

        by_stock: Dict[str, List[Tuple[date, float]]] = {}
        for trade_date, day_bars in price_data.items():
            for code, bar in day_bars.items():
                if not bar:
                    continue
                if bar.get('volume', 0) <= 0:
                    continue
                close_val = bar.get('close')
                if close_val is None or close_val <= 0:
                    continue
                by_stock.setdefault(code, []).append((_to_date(trade_date), float(close_val)))

        for code, pairs in by_stock.items():
            evaluator._build_for_stock(code, pairs)
        return evaluator

    @classmethod
    def from_dataframes(
        cls,
        raw_dfs: Dict[str, pd.DataFrame],
        config: MAFilterConfig,
    ) -> 'MAFilterEvaluator':
        """
        从 {stock_code: DataFrame(index=trade_date, cols=['close', 'volume', ...])} 构建评估器。
        """
        evaluator = cls(config)
        if not config.has_ma_filter or not raw_dfs:
            return evaluator

        for code, df in raw_dfs.items():
            if df is None or df.empty or 'close' not in df.columns:
                continue
            sub = df
            if 'volume' in sub.columns:
                sub = sub[sub['volume'] > 0]
            sub = sub[sub['close'] > 0]
            if sub.empty:
                continue
            pairs = [(_to_date(idx), float(val)) for idx, val in zip(sub.index, sub['close'])]
            evaluator._build_for_stock(code, pairs)
        return evaluator

    def _get_prev_status(self, stock_code: str, current_date: date) -> Tuple[Optional[bool], bool]:
        """
        返回 (T-1收盘是否满足均线条件, T-1均线是否已就绪非NaN)。
        若无严格早于 current_date 的交易日，返回 (None, False)。
        """
        entry = self._cache.get(stock_code)
        if not entry:
            return None, False
        sorted_dates, satisfied_list, valid_ma_list = entry
        idx = bisect_left(sorted_dates, _to_date(current_date)) - 1
        if idx < 0:
            return None, False
        return satisfied_list[idx], valid_ma_list[idx]

    def can_buy(self, stock_code: str, current_date: date) -> bool:
        """
        交易日 T 开盘前校验是否满足均线买入过滤条件。
        未开启均线过滤时始终返回 True；开启后若历史不足或条件不满足则返回 False。
        """
        if not self.config.has_ma_filter:
            return True
        satisfied, _ = self._get_prev_status(stock_code, current_date)
        return bool(satisfied)

    def should_exit(self, stock_code: str, current_date: date) -> bool:
        """
        交易日 T 开盘前校验是否因 T-1 收盘均线破位触发开盘卖出。
        未开启均线出场或均线尚未就绪(NaN)时返回 False。
        """
        if not self.config.should_ma_exit:
            return False
        satisfied, has_valid_ma = self._get_prev_status(stock_code, current_date)
        if satisfied is None or not has_valid_ma:
            return False
        return not satisfied
