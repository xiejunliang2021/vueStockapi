import uuid
from celery.result import AsyncResult
from rest_framework import status
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import PortfolioBacktest, TradeLog
from .serializers import (
    BatchBacktestRequestSerializer,
    PortfolioBacktestDetailSerializer,
    PortfolioBacktestListSerializer,
    TradeLogSerializer,
)
from .tasks import run_portfolio_backtest


class PortfolioBacktestResultListView(ListAPIView):
    """获取所有组合回测结果的列表视图（精简字段，无 N+1）"""

    queryset = PortfolioBacktest.objects.all()
    serializer_class = PortfolioBacktestListSerializer
    filterset_fields = ['strategy_name', 'strategy_type', 'status', 'start_date', 'end_date']
    permission_classes = [IsAuthenticated]


class PortfolioBacktestDetailView(RetrieveAPIView):
    """获取指定组合回测的完整详情（含参数快照、净值曲线与高级绩效指标）"""

    queryset = PortfolioBacktest.objects.all()
    serializer_class = PortfolioBacktestDetailSerializer
    permission_classes = [IsAuthenticated]


class BatchPortfolioBacktestView(APIView):
    """提交异步组合回测任务"""

    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = BatchBacktestRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        validated_data = serializer.validated_data
        filters = dict(validated_data['filters'])
        backtest_params = dict(validated_data['backtest_params'])

        task_id = str(uuid.uuid4())
        use_backtrader = backtest_params.get('use_backtrader', False)
        engine_type = 'backtrader' if use_backtrader else 'custom'
        strategy_type = filters.get('strategy_type', '龙回头')

        # 预落库 PENDING 状态记录，避免前端轮询竞态
        PortfolioBacktest.objects.using('mysql').create(
            strategy_name=filters['strategy_name'],
            task_id=task_id,
            status='PENDING',
            engine_type=engine_type,
            strategy_type=strategy_type,
            created_by_id=request.user.id,
            start_date=filters['start_date'],
            end_date=filters['end_date'],
            initial_capital=backtest_params['total_capital'],
            capital_per_stock_ratio=backtest_params['capital_per_stock_ratio'],
            params_json={
                'filters': {
                    **filters,
                    'start_date': filters['start_date'].isoformat(),
                    'end_date': filters['end_date'].isoformat(),
                },
                'backtest_params': backtest_params,
            },
        )

        # 日期序列化后传入 Celery
        task_filters = {
            **filters,
            'start_date': filters['start_date'].isoformat(),
            'end_date': filters['end_date'].isoformat(),
        }

        run_portfolio_backtest.apply_async(
            kwargs={
                'filters': task_filters,
                'backtest_params': backtest_params,
                'created_by_id': request.user.id,
            },
            task_id=task_id,
        )

        return Response(
            {"message": "组合回测任务已启动", "task_id": task_id},
            status=status.HTTP_202_ACCEPTED,
        )


class PortfolioBacktestTaskStatusView(APIView):
    """查询回测异步任务状态与结果摘要"""

    permission_classes = [IsAuthenticated]

    def get(self, request, task_id, *args, **kwargs):
        record = PortfolioBacktest.objects.using('mysql').filter(task_id=task_id).first()
        async_res = AsyncResult(task_id)

        if record is None and async_res.state == 'PENDING':
            return Response(
                {"task_id": task_id, "status": "PENDING", "result_id": None},
                status=status.HTTP_200_OK,
            )

        payload = {
            "task_id": task_id,
            "status": record.status if record else async_res.state,
            "result_id": record.id if record else None,
            "error_message": record.error_message if record else None,
        }
        if record and record.status == 'SUCCESS':
            payload["summary"] = {
                "total_return": float(record.total_return),
                "annual_return": float(record.annual_return) if record.annual_return is not None else None,
                "max_drawdown": float(record.max_drawdown) if record.max_drawdown is not None else None,
                "sharpe_ratio": float(record.sharpe_ratio) if record.sharpe_ratio is not None else None,
                "win_rate": float(record.win_rate) if record.win_rate is not None else None,
                "total_trades": record.total_trades,
            }
        return Response(payload, status=status.HTTP_200_OK)


class TradeLogListView(ListAPIView):
    """获取指定回测的交易日志列表"""

    serializer_class = TradeLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        backtest_id = self.kwargs.get('backtest_id')
        return TradeLog.objects.filter(portfolio_backtest_id=backtest_id)


class PortfolioBacktestDeleteView(APIView):
    """删除指定的回测记录（校验创建者或管理员权限）"""

    permission_classes = [IsAuthenticated]

    def delete(self, request, backtest_id, *args, **kwargs):
        try:
            backtest = PortfolioBacktest.objects.get(id=backtest_id)
            is_owner = backtest.created_by_id is not None and backtest.created_by_id == request.user.id
            is_admin = bool(request.user.is_staff or request.user.is_superuser)
            if not (is_owner or is_admin):
                return Response(
                    {"error": "无权删除他人的回测记录"},
                    status=status.HTTP_403_FORBIDDEN,
                )

            strategy_name = backtest.strategy_name
            backtest.delete()
            return Response(
                {"message": f"回测记录 '{strategy_name}' 已删除"},
                status=status.HTTP_200_OK,
            )
        except PortfolioBacktest.DoesNotExist:
            return Response(
                {"error": "回测记录不存在"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": f"删除失败: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
