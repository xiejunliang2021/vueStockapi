from django.urls import path
from .views import (
    BatchPortfolioBacktestView,
    PortfolioBacktestDeleteView,
    PortfolioBacktestDetailView,
    PortfolioBacktestResultListView,
    PortfolioBacktestTaskStatusView,
    TradeLogListView,
)

app_name = 'backtest'

urlpatterns = [
    # 新的组合回测API
    path('portfolio/run/', BatchPortfolioBacktestView.as_view(), name='run-portfolio-backtest'),

    # 任务状态查询API
    path('portfolio/task/<str:task_id>/', PortfolioBacktestTaskStatusView.as_view(), name='portfolio-task-status'),

    # 新的组合回测结果查询API
    path('portfolio/results/', PortfolioBacktestResultListView.as_view(), name='list-portfolio-results'),

    # 回测详情API
    path('portfolio/<int:pk>/', PortfolioBacktestDetailView.as_view(), name='detail-portfolio-result'),

    # 获取指定回测的交易日志
    path('portfolio/<int:backtest_id>/trades/', TradeLogListView.as_view(), name='trade-logs'),

    # 删除指定的回测记录
    path('portfolio/<int:backtest_id>/delete/', PortfolioBacktestDeleteView.as_view(), name='delete-backtest'),
]
