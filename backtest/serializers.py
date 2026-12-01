from rest_framework import serializers
from .models import PortfolioBacktest, TradeLog


class PortfolioBacktestListSerializer(serializers.ModelSerializer):
    """组合回测列表序列化器（精简字段，避免 N+1 查询与大载荷传输）"""

    class Meta:
        model = PortfolioBacktest
        exclude = ('equity_curve', 'params_json')


class PortfolioBacktestDetailSerializer(serializers.ModelSerializer):
    """组合回测详情序列化器（包含完整参数、净值曲线与高级绩效指标）"""

    class Meta:
        model = PortfolioBacktest
        fields = '__all__'


# 向后兼容别名
PortfolioBacktestSerializer = PortfolioBacktestListSerializer


class BacktestParamsSerializer(serializers.Serializer):
    """批处理回测的执行参数"""

    buy_timeout_days = serializers.IntegerField(default=10, min_value=1)
    hold_timeout_days = serializers.IntegerField(default=60, min_value=1)
    db_alias = serializers.ChoiceField(choices=['default'], default='default')
    total_capital = serializers.FloatField(default=1000000.0, min_value=1.0, help_text="初始总资金")
    capital_per_stock_ratio = serializers.FloatField(
        default=0.1, min_value=0.01, max_value=1.0, help_text="单只股票资金占比"
    )
    use_backtrader = serializers.BooleanField(default=False, help_text="是否使用Backtrader引擎")
    commission = serializers.FloatField(default=0.0003, min_value=0.0, max_value=0.1, help_text="佣金率")
    slippage = serializers.FloatField(default=0.0, min_value=0.0, max_value=0.05, help_text="单边滑点率")
    profit_target = serializers.FloatField(
        default=0.10, min_value=0.01, max_value=10.0, help_text="止盈目标 (0.10 = 10%)"
    )
    stop_loss = serializers.FloatField(
        default=0.05, min_value=0.01, max_value=1.0, help_text="止损阈值 (0.05 = 5%)"
    )
    lookback_days = serializers.IntegerField(default=15, min_value=1, max_value=120, help_text="连续涨停买点回溯天数")
    data_source = serializers.ChoiceField(
        choices=['tushare', 'oracle'],
        default='tushare',
        help_text="数据源：tushare(前复权) 或 oracle",
    )

    # 均线过滤与均线破位出场参数（默认关闭以向后兼容）
    enable_ma_price_filter = serializers.BooleanField(
        default=False, help_text="是否启用「价格在N日均线之上」过滤"
    )
    ma_price_period = serializers.IntegerField(
        default=30, min_value=2, max_value=500, help_text="单均线周期（交易日，默认30）"
    )
    enable_ma_cross_filter = serializers.BooleanField(
        default=False, help_text="是否启用「短期均线在长期均线之上」过滤"
    )
    ma_short_period = serializers.IntegerField(
        default=18, min_value=2, max_value=500, help_text="短期均线周期（交易日，默认18）"
    )
    ma_long_period = serializers.IntegerField(
        default=60, min_value=3, max_value=1000, help_text="长期均线周期（交易日，默认60）"
    )
    ma_logic = serializers.ChoiceField(
        choices=['and', 'or'],
        default='and',
        help_text="双条件同时开启时的组合逻辑：and(全部满足) 或 or(满足其一)",
    )
    ma_type = serializers.ChoiceField(
        choices=['sma', 'ema'],
        default='sma',
        help_text="均线计算方式：sma(简单移动平均) 或 ema(指数移动平均)",
    )
    enable_ma_exit = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="是否启用均线破位卖出（默认跟随均线过滤开关）",
    )
    enable_stop_loss = serializers.BooleanField(
        default=True, help_text="是否启用原有固定止损卖出"
    )
    enable_timeout_exit = serializers.BooleanField(
        default=True, help_text="是否启用原有持仓超时卖出"
    )

    def validate(self, data):
        if data.get('enable_ma_cross_filter'):
            short_p = data.get('ma_short_period', 18)
            long_p = data.get('ma_long_period', 60)
            if short_p >= long_p:
                raise serializers.ValidationError("短期均线周期 (ma_short_period) 必须小于长期均线周期 (ma_long_period)")
        return data


class BatchFiltersSerializer(serializers.Serializer):
    """批处理回测的过滤条件"""

    strategy_name = serializers.CharField(max_length=100, required=True, help_text="策略名称，用于标识本次回测")
    strategy_type = serializers.CharField(max_length=50, default='龙回头', help_text="策略类型（龙回头/连续涨停）")
    stock_code = serializers.CharField(
        max_length=20, required=False, allow_blank=True, allow_null=True, help_text="股票的 ts_code (可选)"
    )
    start_date = serializers.DateField(required=True, help_text="回测起始日期 (YYYY-MM-DD)")
    end_date = serializers.DateField(required=True, help_text="回测结束日期 (YYYY-MM-DD)")

    def validate_stock_code(self, value):
        if value is not None:
            value = value.strip()
        return value or None

    def validate(self, data):
        if data['start_date'] > data['end_date']:
            raise serializers.ValidationError("结束日期不能早于开始日期")
        return data


class BatchBacktestRequestSerializer(serializers.Serializer):
    """批处理回测的完整请求体验证器"""

    filters = BatchFiltersSerializer(required=True)
    backtest_params = BacktestParamsSerializer(required=True)


class TradeLogSerializer(serializers.ModelSerializer):
    """交易日志序列化器"""

    sell_reason_display = serializers.CharField(source='get_sell_reason_display', read_only=True)

    class Meta:
        model = TradeLog
        fields = '__all__'
