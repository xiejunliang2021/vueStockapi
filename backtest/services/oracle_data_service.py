"""
Oracle 数据服务
使用 Django ORM 从 Oracle 数据库查询股票数据
"""
import pandas as pd
from datetime import datetime, timedelta, date
from typing import Dict, List, Optional
import logging

from django.db.models import Q
from basic.models import Code, StockDailyData, PolicyDetails
from basic.services.strategy_service import _chunked

logger = logging.getLogger(__name__)


def _board_limit_threshold(ts_code: str) -> float:
    """根据板块返回涨停判定兜底比例（仅在库内缺少 up_limit 时使用）"""
    if ts_code.startswith(('30', '688')):
        return 0.195
    if ts_code.endswith('.BJ'):
        return 0.295
    return 0.095


def _compute_up_limit_flag(df: pd.DataFrame, ts_code: str) -> pd.Series:
    """优先依据交易所精确涨停价判定涨停标记，缺失时按板块比例兜底"""
    has_exact_limit = df['limit_up_price'] > 0
    exact_flag = df['close'] >= (df['limit_up_price'] - 0.005)
    pct_change = (df['close'] - df['close'].shift(1)) / df['close'].shift(1)
    fallback_flag = pct_change > _board_limit_threshold(ts_code)
    return exact_flag.where(has_exact_limit, fallback_flag).fillna(False).astype(int)


class OracleDataService:
    """Oracle 数据服务类，封装股票数据查询"""

    def __init__(self, db_alias: str = 'default'):
        self.db_alias = db_alias

    def get_strategy_stocks(
        self,
        strategy_type: str = 'L',
        current_status: str = 'L',
        limit: Optional[int] = None,
        stock_code: Optional[str] = None,
        exclude_st: bool = True,
        exclude_non_mainboard: bool = True,
    ) -> List[dict]:
        """获取策略相关股票列表"""
        logger.info(f"查询策略股票: strategy_type={strategy_type}, status={current_status}, db={self.db_alias}")

        query = PolicyDetails.objects.using(self.db_alias).filter(
            current_status=current_status
        )

        if strategy_type and strategy_type != 'L':
            query = query.filter(strategy_type=strategy_type)

        if stock_code:
            query = query.filter(stock__ts_code=stock_code)

        if exclude_st:
            query = query.filter(~Q(stock__name__icontains='ST'))

        if exclude_non_mainboard:
            query = query.filter(
                ~(
                    Q(stock__ts_code__startswith='30')
                    | Q(stock__ts_code__startswith='688')
                    | Q(stock__ts_code__endswith='.BJ')
                )
            )

        query = query.select_related('stock').order_by('-id')

        if limit:
            query = query[:limit]

        stocks = []
        for policy in query:
            stocks.append({
                'id': policy.id,
                'stock_name': policy.stock.name,
                'strategy_type': policy.strategy_type,
                'stock_id': policy.stock.ts_code,
                'date': policy.date,
            })

        logger.info(f"找到 {len(stocks)} 只股票")
        return stocks

    def get_strategy_stocks_by_date_range(
        self,
        start_date: date,
        end_date: date,
        limit: Optional[int] = None,
        stock_code: Optional[str] = None,
        exclude_st: bool = True,
        exclude_non_mainboard: bool = True,
    ) -> List[dict]:
        """根据日期范围获取策略相关股票列表（支持股票代码与板块过滤）"""
        logger.info(f"查询策略股票: date_range={start_date}~{end_date}, stock_code={stock_code}, db={self.db_alias}")

        query = PolicyDetails.objects.using(self.db_alias).filter(
            date__gte=start_date,
            date__lte=end_date,
        )

        if stock_code:
            query = query.filter(stock__ts_code=stock_code)

        if exclude_st:
            query = query.filter(~Q(stock__name__icontains='ST'))

        if exclude_non_mainboard:
            query = query.filter(
                ~(
                    Q(stock__ts_code__startswith='30')
                    | Q(stock__ts_code__startswith='688')
                    | Q(stock__ts_code__endswith='.BJ')
                )
            )

        query = query.select_related('stock').order_by('date')

        if limit:
            query = query[:limit]

        stocks = []
        for policy in query:
            stocks.append({
                'id': policy.id,
                'stock_name': policy.stock.name,
                'strategy_type': policy.strategy_type,
                'stock_id': policy.stock.ts_code,
                'date': policy.date,
            })

        logger.info(f"在日期范围 {start_date}~{end_date} 找到 {len(stocks)} 条策略记录")
        return stocks

    def _build_dataframe(self, records: List[dict], stock_id: str) -> Optional[pd.DataFrame]:
        if not records:
            return None
        df = pd.DataFrame(records)
        df['trade_date'] = pd.to_datetime(df['trade_date'])
        for col in ['open', 'high', 'low', 'close']:
            df[col] = df[col].astype(float)
        df['volume'] = df['volume'].fillna(0).astype(int)
        df['limit_up_price'] = df['up_limit'].fillna(0).astype(float)
        df['limit_down_price'] = df['down_limit'].fillna(0).astype(float)
        df.sort_values('trade_date', inplace=True)
        df.drop_duplicates(subset=['trade_date'], keep='last', inplace=True)
        df.set_index('trade_date', inplace=True)
        df['up_limit'] = _compute_up_limit_flag(df, stock_id)
        return df[['open', 'high', 'low', 'close', 'volume', 'up_limit', 'limit_up_price', 'limit_down_price']]

    def get_stock_daily_data(
        self,
        stock_id: str,
        anchor_date: Optional[date] = None,
        days_before: int = 60,
        days_after: int = 60,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Optional[pd.DataFrame]:
        """获取指定股票的日线数据（包含精确涨跌停价）"""
        if start_date is None or end_date is None:
            if anchor_date is None:
                logger.error("必须提供 anchor_date 或 start_date/end_date")
                return None
            if isinstance(anchor_date, datetime):
                anchor_date = anchor_date.date()
            elif isinstance(anchor_date, str):
                for fmt in ('%Y-%m-%d', '%Y-%m-%d %H:%M:%S'):
                    try:
                        anchor_date = datetime.strptime(anchor_date, fmt).date()
                        break
                    except ValueError:
                        continue
                else:
                    logger.error(f'日期格式错误: {anchor_date}')
                    return None
            start_date = anchor_date - timedelta(days=int(days_before * 1.5))
            end_date = min(anchor_date + timedelta(days=int(days_after * 1.5)), datetime.now().date())

        try:
            daily_data = list(
                StockDailyData.objects.using(self.db_alias)
                .filter(
                    stock__ts_code=stock_id,
                    trade_date__gte=start_date,
                    trade_date__lte=end_date,
                )
                .order_by('trade_date')
                .values('trade_date', 'open', 'high', 'low', 'close', 'volume', 'up_limit', 'down_limit')
            )

            if not daily_data:
                logger.warning(f'未找到 {stock_id} 在 {start_date} 至 {end_date} 的数据')
                return None

            return self._build_dataframe(daily_data, stock_id)

        except Exception as e:
            logger.error(f'获取日线数据失败 ({stock_id}): {e}')
            return None

    def get_batch_stock_daily_data(
        self,
        stock_ids: List[str],
        start_date: date,
        end_date: date,
    ) -> Dict[str, pd.DataFrame]:
        """批量获取多只股票的日线 DataFrame（分片查询避免 ORA-01795）"""
        unique_ids = list(dict.fromkeys(stock_ids))
        if not unique_ids:
            return {}

        grouped: Dict[str, List[dict]] = {}
        for chunk in _chunked(unique_ids):
            rows = (
                StockDailyData.objects.using(self.db_alias)
                .filter(
                    stock__ts_code__in=chunk,
                    trade_date__gte=start_date,
                    trade_date__lte=end_date,
                )
                .order_by('trade_date')
                .values('stock__ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'volume', 'up_limit', 'down_limit')
            )
            for row in rows:
                sid = row.pop('stock__ts_code')
                grouped.setdefault(sid, []).append(row)

        result: Dict[str, pd.DataFrame] = {}
        for sid, rows in grouped.items():
            df = self._build_dataframe(rows, sid)
            if df is not None and not df.empty:
                result[sid] = df
        return result

    def get_stock_info(self, stock_id: str) -> Optional[dict]:
        """获取股票基本信息"""
        try:
            code = Code.objects.using(self.db_alias).get(ts_code=stock_id)
            return {
                'ts_code': code.ts_code,
                'symbol': code.symbol,
                'name': code.name,
                'area': code.area,
                'industry': code.industry,
                'market': code.market,
            }
        except Code.DoesNotExist:
            logger.warning(f'股票代码不存在: {stock_id}')
            return None
        except Exception as e:
            logger.error(f'查询股票信息失败: {e}')
            return None
