
from django.core.management.base import BaseCommand
from datetime import date
from decimal import Decimal
from backtest.services.backtrader_service import BacktraderBacktestService

class Command(BaseCommand):
    help = 'Test drawdown calculation with single stock'

    def handle(self, *args, **kwargs):
        service = BacktraderBacktestService()
        # 选择刚才日志中显示有回撤的瑞华泰 (688323.SH)
        result = service.run_limit_break_backtest(
            strategy_name="TestDrawdown_688323",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 4, 1),
            initial_capital=Decimal('1000000'),
            stock_ids=['688323.SH']
        )
        self.stdout.write(f"回测结果: {result}")
