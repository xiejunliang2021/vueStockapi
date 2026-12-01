from datetime import datetime
from decimal import Decimal
import logging
import traceback
from celery import shared_task

from utils.telegram import send_telegram_message
from .ma_filter import MAFilterConfig
from .models import PortfolioBacktest
from .services.backtest_service import BacktestService
from .services.backtrader_service import BacktraderBacktestService

logger = logging.getLogger(__name__)


def _escape_tg_markdown(text: str) -> str:
    """转义 Telegram Markdown v1 特殊字符，防止策略名中的下划线导致发送失败"""
    if not text:
        return ""
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def _mark_record_failure(task_id: str, error_msg: str):
    if not task_id:
        return
    try:
        PortfolioBacktest.objects.using('mysql').filter(task_id=task_id).update(
            status='FAILURE',
            error_message=error_msg[:4000],
        )
    except Exception as exc:
        logger.error(f"更新失败状态到 MySQL 时出错: {exc}")


@shared_task(bind=True)
def run_portfolio_backtest(self, filters, backtest_params, created_by_id=None):
    """
    执行组合回测异步任务（全参数透传 + 状态机更新 + 修复 TG 通知取值）
    """
    task_id = getattr(self.request, 'id', None)
    backtest_record = None
    if task_id:
        backtest_record = PortfolioBacktest.objects.using('mysql').filter(task_id=task_id).first()
        if backtest_record is not None:
            backtest_record.status = 'RUNNING'
            backtest_record.save(using='mysql', update_fields=['status'])

    try:
        strategy_name = filters['strategy_name']

        start_date = filters['start_date']
        if isinstance(start_date, str):
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()

        end_date = filters['end_date']
        if isinstance(end_date, str):
            end_date = datetime.strptime(end_date, '%Y-%m-%d').date()

        initial_capital = Decimal(str(backtest_params['total_capital']))
        capital_per_stock_ratio = Decimal(str(backtest_params['capital_per_stock_ratio']))
        buy_timeout_days = backtest_params.get('buy_timeout_days', 10)
        hold_timeout_days = backtest_params.get('hold_timeout_days', 60)
        db_alias = backtest_params.get('db_alias', 'default')
        strategy_type = filters.get('strategy_type', '龙回头')
        stock_code = filters.get('stock_code') or None
        commission = float(backtest_params.get('commission', 0.0003))
        slippage = float(backtest_params.get('slippage', 0.0))
        ma_config = MAFilterConfig.from_params(backtest_params)

        use_backtrader = backtest_params.get('use_backtrader', False)
        engine_name = 'Backtrader' if use_backtrader else '自定义引擎'

        logger.info(f"🚀 开始回测 ({engine_name}) | {strategy_name} ({strategy_type}) | {start_date} ~ {end_date}")

        if use_backtrader:
            backtest_service = BacktraderBacktestService()
            if strategy_type == '连续涨停':
                data_source = backtest_params.get('data_source', 'tushare')
                result = backtest_service.run_limit_break_backtest(
                    strategy_name=strategy_name,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    stock_code=stock_code,
                    profit_target=backtest_params.get('profit_target', 0.10),
                    stop_loss=backtest_params.get('stop_loss', 0.05),
                    max_hold_days=hold_timeout_days,
                    lookback_days=backtest_params.get('lookback_days', 15),
                    max_wait_days=100,
                    position_pct=float(capital_per_stock_ratio),
                    commission=commission,
                    slippage=slippage,
                    db_alias=db_alias,
                    data_source=data_source,
                    ma_config=ma_config,
                    task_id=task_id,
                    created_by_id=created_by_id,
                    backtest_record=backtest_record,
                )
            else:
                result = backtest_service.run_backtest(
                    strategy_name=strategy_name,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    capital_per_stock_ratio=capital_per_stock_ratio,
                    strategy_type=strategy_type,
                    buy_timeout_days=buy_timeout_days,
                    hold_timeout_days=hold_timeout_days,
                    stock_code=stock_code,
                    db_alias=db_alias,
                    commission=commission,
                    slippage=slippage,
                    ma_config=ma_config,
                    task_id=task_id,
                    created_by_id=created_by_id,
                    backtest_record=backtest_record,
                )
        else:
            backtest_service = BacktestService()
            result = backtest_service.run_backtest(
                strategy_name=strategy_name,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                capital_per_stock_ratio=capital_per_stock_ratio,
                strategy_type=strategy_type,
                buy_timeout_days=buy_timeout_days,
                hold_timeout_days=hold_timeout_days,
                stock_code=stock_code,
                commission=commission,
                slippage=slippage,
                db_alias=db_alias,
                ma_config=ma_config,
                task_id=task_id,
                created_by_id=created_by_id,
                backtest_record=backtest_record,
            )

        if result.get('status') == 'FAILURE':
            _mark_record_failure(task_id, result.get('message', '回测失败'))

        # 修复 TG 通知取值：从 result['metrics'] 读取，并转义策略名中的 Markdown 特殊字符
        try:
            status_icon = "✅" if result.get('status') == 'SUCCESS' else "⚠️"
            safe_name = _escape_tg_markdown(str(strategy_name))
            safe_type = _escape_tg_markdown(str(strategy_type))
            msg = f"{status_icon} *回测任务执行完毕* ({engine_name})\n"
            msg += f"策略: {safe_name} ({safe_type})\n"
            msg += f"区间: {start_date} ~ {end_date}\n"

            if result.get('status') == 'SUCCESS':
                metrics = result.get('metrics', {})
                total_return = float(metrics.get('total_return', 0)) * 100
                win_rate = float(metrics.get('win_rate', 0)) * 100
                max_dd = float(metrics.get('max_drawdown', 0)) * 100
                trade_count = int(metrics.get('total_trades', 0))
                msg += "状态: 成功\n"
                msg += f"总收益率: {total_return:.2f}%\n"
                msg += f"胜率: {win_rate:.2f}%\n"
                msg += f"最大回撤: {max_dd:.2f}%\n"
                msg += f"交易次数: {trade_count}次\n"
            else:
                msg += f"状态: {result.get('status', '未知')}\n"
                msg += f"信息: {_escape_tg_markdown(str(result.get('message', '无详细信息')))}\n"

            send_telegram_message(msg)
        except Exception as tg_e:
            logger.error(f"发送 Telegram 通知报错: {tg_e}")

        return result

    except Exception as e:
        error_msg = f"回测任务失败: {str(e)}\n{traceback.format_exc()}"
        logger.error(error_msg)
        _mark_record_failure(task_id, str(e))

        try:
            send_telegram_message(f"❌ *回测任务异常崩溃*\n错误: {_escape_tg_markdown(str(e))}")
        except Exception as tg_e:
            logger.error(f"发送 Telegram 错误通知失败: {tg_e}")

        return {'status': 'FAILURE', 'error': error_msg}
