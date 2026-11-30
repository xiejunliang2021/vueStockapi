"""
Tushare 数据服务
使用 Tushare pro_bar 获取真实前复权日线数据，结合 stk_limit 获取精确涨跌停价格，并支持限频退避与 Oracle 回退。
"""
import time
import logging
from datetime import datetime, timedelta, date
from typing import Optional

import pandas as pd
import tushare as ts

from .oracle_data_service import _board_limit_threshold

logger = logging.getLogger(__name__)


class TushareDataService:
    """Tushare 数据服务类，封装股票前复权数据查询"""

    def __init__(self, token: Optional[str] = None, min_interval: float = 0.15, max_retries: int = 3):
        if token:
            ts.set_token(token)
        self.pro = ts.pro_api()
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._last_call_ts = 0.0
        logger.info("Tushare 数据服务初始化成功")

    def _throttle(self):
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call_ts = time.monotonic()

    def _call_with_backoff(self, fn, *args, **kwargs):
        for attempt in range(self.max_retries):
            self._throttle()
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                if attempt == self.max_retries - 1:
                    raise
                wait_seconds = 0.8 * (2 ** attempt)
                logger.warning(f"Tushare 调用失败 (第{attempt + 1}次)，{wait_seconds:.1f}s 后重试: {exc}")
                time.sleep(wait_seconds)
        return None

    def get_stock_daily_data(
        self,
        stock_id: str,
        anchor_date: Optional[date] = None,
        days_before: int = 100,
        days_after: int = 60,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Optional[pd.DataFrame]:
        """
        获取指定股票的真实前复权日线数据及涨跌停状态
        """
        if start_date is None or end_date is None:
            if anchor_date is None:
                logger.error("必须提供 anchor_date 或 start_date/end_date")
                return None
            if isinstance(anchor_date, datetime):
                anchor_date = anchor_date.date()
            elif isinstance(anchor_date, str):
                try:
                    anchor_date = datetime.strptime(anchor_date, '%Y-%m-%d').date()
                except ValueError:
                    logger.error(f'日期格式错误: {anchor_date}')
                    return None
            query_start = anchor_date - timedelta(days=int(days_before * 1.5))
            query_end = min(anchor_date + timedelta(days=int(days_after * 1.5)), datetime.now().date())
            slice_by_anchor = True
        else:
            query_start = start_date
            query_end = min(end_date, datetime.now().date())
            slice_by_anchor = False

        start_date_str = query_start.strftime('%Y%m%d')
        end_date_str = query_end.strftime('%Y%m%d')

        logger.info(f'从 Tushare pro_bar(qfq) 查询 {stock_id} 数据: {query_start} 至 {query_end}')

        try:
            df = self._call_with_backoff(
                ts.pro_bar,
                ts_code=stock_id,
                api=self.pro,
                start_date=start_date_str,
                end_date=end_date_str,
                adj='qfq',
                adjfactor=True,
            )

            if df is None or df.empty:
                logger.warning(f'未找到 {stock_id} 在 {query_start} 至 {query_end} 的前复权数据')
                return None

            df = df.copy()
            df['trade_date_str'] = df['trade_date'].astype(str)
            df['trade_date'] = pd.to_datetime(df['trade_date_str'], format='%Y%m%d')
            df = df.sort_values('trade_date').drop_duplicates(subset=['trade_date'], keep='last')
            df = df.rename(columns={'vol': 'volume'})

            # 获取交易所精确涨跌停价格，并按复权因子同步缩放至前复权基准
            df_limit = None
            try:
                df_limit = self._call_with_backoff(
                    self.pro.stk_limit,
                    ts_code=stock_id,
                    start_date=start_date_str,
                    end_date=end_date_str,
                    fields='trade_date,up_limit,down_limit',
                )
            except Exception as limit_exc:
                logger.warning(f'获取 {stock_id} stk_limit 失败，将使用板块比例兜底: {limit_exc}')

            if df_limit is not None and not df_limit.empty and 'adj_factor' in df.columns:
                df_limit = df_limit.copy()
                df_limit['trade_date_str'] = df_limit['trade_date'].astype(str)
                df_limit = df_limit.drop_duplicates(subset=['trade_date_str'], keep='last')
                df = df.merge(
                    df_limit[['trade_date_str', 'up_limit', 'down_limit']],
                    on='trade_date_str',
                    how='left',
                )
                latest_factor = float(df['adj_factor'].iloc[-1]) or 1.0
                qfq_scale = df['adj_factor'].astype(float) / latest_factor
                df['limit_up_price'] = (df['up_limit'].fillna(0).astype(float) * qfq_scale).round(4)
                df['limit_down_price'] = (df['down_limit'].fillna(0).astype(float) * qfq_scale).round(4)
            else:
                df['limit_up_price'] = 0.0
                df['limit_down_price'] = 0.0

            df = df[['trade_date', 'open', 'high', 'low', 'close', 'volume', 'limit_up_price', 'limit_down_price']]
            for col in ['open', 'high', 'low', 'close', 'limit_up_price', 'limit_down_price']:
                df[col] = df[col].astype(float)
            df['volume'] = df['volume'].fillna(0).astype(int)
            df.set_index('trade_date', inplace=True)

            # 精确涨停判定（前复权收盘价 vs 同比例缩放的涨停价），缺失时按板块比例兜底
            has_limit = df['limit_up_price'] > 0
            exact_up = df['close'] >= (df['limit_up_price'] - 0.015)
            pct_chg = (df['close'] - df['close'].shift(1)) / df['close'].shift(1)
            fallback_up = pct_chg > _board_limit_threshold(stock_id)
            df['up_limit'] = exact_up.where(has_limit, fallback_up).fillna(False).astype(int)

            if slice_by_anchor and anchor_date is not None:
                try:
                    anchor_idx = df.index.get_loc(pd.Timestamp(anchor_date))
                except KeyError:
                    diffs = abs((df.index - pd.Timestamp(anchor_date)).days)
                    anchor_idx = int(diffs.argmin())
                start_idx = max(0, anchor_idx - days_before)
                end_idx = min(len(df) - 1, anchor_idx + days_after)
                df = df.iloc[start_idx:end_idx + 1]

            return df[['open', 'high', 'low', 'close', 'volume', 'up_limit', 'limit_up_price', 'limit_down_price']]

        except Exception as e:
            logger.error(f'从 Tushare 获取日线数据失败 ({stock_id}): {e}')
            return None
