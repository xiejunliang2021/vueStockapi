
import logging
from django.core.management.base import BaseCommand
from datetime import date
from decimal import Decimal
from backtest.services.backtrader_service import BacktraderBacktestService
from backtest.services.oracle_data_service import OracleDataService

class Command(BaseCommand):
    help = 'Run backtest task on 50 stocks'

    def handle(self, *args, **kwargs):
        strategy_name = "LimitBreakStrategy_50_Stocks_Dynamic_v1"
        start_date = date(2026, 1, 1)
        end_date = date(2026, 5, 19)
        initial_capital = Decimal('1000000')
        data_source = 'tushare'

        # 获取所有股票并取前50只
        oracle_service = OracleDataService()
        all_stocks = oracle_service.get_strategy_stocks_by_date_range(start_date=start_date, end_date=end_date)
        stock_ids = [s['stock_id'] for s in all_stocks[:50]]
        
        self.stdout.write(f"正在执行回测: {strategy_name}, 股票数: {len(stock_ids)}")

        service = BacktraderBacktestService()
        try:
            result = service.run_limit_break_backtest(
                strategy_name=strategy_name,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                data_source=data_source,
                stock_ids=stock_ids,  # 传入前50只
                stop_loss=0.04
            )
            self.stdout.write(self.style.SUCCESS(f"回测完成，结果ID: {result.get('result_id')}"))
        except Exception as e:
            self.stderr.write(self.style.ERROR(f"回测执行中断: {e}"))
