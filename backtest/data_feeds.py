"""
自定义 Backtrader 数据源
支持精确涨跌停价格与涨停标记字段
"""
import backtrader as bt


class AStockPandasData(bt.feeds.PandasData):
    """A股标准 Pandas 数据源，包含精确涨跌停价"""

    lines = ('limit_up_price', 'limit_down_price')

    params = (
        ('datetime', None),
        ('open', 'open'),
        ('high', 'high'),
        ('low', 'low'),
        ('close', 'close'),
        ('volume', 'volume'),
        ('limit_up_price', 'limit_up_price'),
        ('limit_down_price', 'limit_down_price'),
        ('openinterest', -1),
    )


class LimitBreakDataFeed(bt.feeds.PandasData):
    """
    连续涨停策略专用数据源
    扩展标准 PandasData，添加 up_limit 标记与精确涨跌停价字段
    """

    lines = ('up_limit', 'limit_up_price', 'limit_down_price')

    params = (
        ('datetime', None),
        ('open', 'open'),
        ('high', 'high'),
        ('low', 'low'),
        ('close', 'close'),
        ('volume', 'volume'),
        ('up_limit', 'up_limit'),
        ('limit_up_price', 'limit_up_price'),
        ('limit_down_price', 'limit_down_price'),
        ('openinterest', -1),
    )
