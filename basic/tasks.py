from celery import shared_task, chain
from .models import (
    Code, 
    StockDailyData, 
    PolicyDetails, 
    StrategyStats, 
    TradingCalendar, 
    StockAnalysis
)
from .utils import StockDataFetcher
from .analysis import ContinuousLimitStrategy
from .views import ManualStrategyAnalysisView
from datetime import datetime, timedelta
from utils.telegram import send_telegram_message
import logging
from celery.exceptions import MaxRetriesExceededError
from django_celery_results.models import TaskResult
from django.core.cache import cache
from contextlib import contextmanager
import time
import traceback
from django.conf import settings
from decouple import config
from django.utils import timezone
from decimal import Decimal

# 引入 Backtrader 回测服务
try:
    from backtest.services.backtrader_service import BacktraderBacktestService
except ImportError:
    BacktraderBacktestService = None

logger = logging.getLogger(__name__)

@contextmanager
def task_lock(lock_id, timeout=3600):
    """使用 Redis 实现的分布式锁"""
    lock_id = f'lock_{lock_id}'
    timeout_at = time.monotonic() + timeout
    try:
        while time.monotonic() < timeout_at:
            if cache.add(lock_id, 'lock', timeout):
                yield True
                break
            time.sleep(0.1)
        else:
            yield False
    finally:
        cache.delete(lock_id)

@shared_task
def update_daily_data_and_signals():
    """更新每日数据并分析股票模式"""
    logger.info("Starting update_daily_data_and_signals task")
    try:
        # 获取当前日期（使用时区感知的时间）
        current_date = timezone.now().date()
        
        # 检查是否为交易日
        is_trading_day = TradingCalendar.objects.filter(
            date=current_date,
            is_trading_day=True
        ).exists()
        
        if not is_trading_day:
            logger.info(f"{current_date} 不是交易日，跳过更新")
            return "Not a trading day"
        
        # 创建 StockDataFetcher 实例
        fetcher = StockDataFetcher()
        
        # 直接分析当前日期的模式
        analysis_result = fetcher.analyze_stock_pattern(current_date.strftime('%Y-%m-%d'))
        
        if analysis_result.get('status') == 'success':
            success_count = 0
            for stock_data in analysis_result.get('data', []):
                try:
                    stock = Code.objects.get(ts_code=stock_data['stock'])
                    StockAnalysis.objects.create(
                        stock=stock,
                        analysis_date=current_date,
                        pattern=stock_data.get('pattern', '龙回头'),
                        signal=stock_data.get('signal', 'buy'),
                    )
                    success_count += 1
                    logger.info(f"Saved analysis for stock {stock.ts_code}")
                except Exception as e:
                    logger.error(f"Error saving analysis for stock {stock_data['stock']}: {str(e)}")
            
            logger.info(f"Task completed. Saved {success_count} analyses")
            
            # 发送 Telegram 通知
            try:
                msg = f"✅ **每日数据更新与分析完成**\n"
                msg += f"日期: {current_date}\n"
                msg += f"成功保存: {success_count} 条分析结果"
                send_telegram_message(msg)
            except Exception as tg_e:
                logger.error(f"发送 Telegram 通知失败: {tg_e}")
                
            return f"Analysis completed successfully. Saved {success_count} results"
        else:
            error_msg = analysis_result.get('message', 'Unknown error')
            logger.error(f"Analysis failed: {error_msg}")
            return f"Analysis failed: {error_msg}"
            
    except Exception as e:
        logger.error(f"Task failed: {str(e)}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise

@shared_task(bind=True, max_retries=3)
def daily_data_update(self):
    """每日更新股票数据"""
    logger.info("开始执行每日数据更新任务")
    try:
        with task_lock('daily_data_update', timeout=3600) as acquired:
            if not acquired:
                logger.warning('Another daily_data_update task is already running')
                return "Task already running"
            
            # 获取当前日期（使用时区感知的时间）
            today = timezone.now().date()
            
            # 检查是否为交易日
            trading_day = TradingCalendar.objects.filter(
                date=today,
                is_trading_day=True
            ).exists()
            
            if not trading_day:
                logger.info(f"{today} 不是交易日，跳过更新")
                return "Not a trading day"
            
            # 更新日线数据
            try:
                fetcher = StockDataFetcher()
                result = fetcher.update_all_stocks_daily_data(trade_date=today.strftime('%Y-%m-%d'))
                
                if result.get('status') == 'success':
                    logger.info(f"成功更新 {result.get('total_saved', 0)} 条日线数据")
                    return f"Successfully updated {result.get('total_saved', 0)} records"
                else:
                    logger.warning(f"更新日线数据失败: {result.get('message')}")
                    return f"Failed: {result.get('message')}"
            except Exception as fetch_error:
                # 捕获数据获取错误，但不重试数据库连接错误
                if "DPY-4027" in str(fetch_error) or "tnsnames.ora" in str(fetch_error):
                    logger.error(f"Oracle 连接配置错误: {str(fetch_error)}")
                    return f"Oracle connection error: {str(fetch_error)}"
                logger.error(f"数据获取错误: {str(fetch_error)}")
                raise
            
    except Exception as e:
        # 避免数据库连接错误导致的无限重试
        if "DPY-4027" in str(e) or "tnsnames.ora" in str(e):
            logger.error(f"Oracle 连接配置错误: {str(e)}")
            return f"Oracle connection error: {str(e)}"
        
        logger.error(f"每日数据更新任务错误: {str(e)}")
        # 只有在非数据库连接错误时才重试
        if self.request.retries < self.max_retries:
            logger.info(f"重试任务 ({self.request.retries+1}/{self.max_retries})")
            self.retry(countdown=300, exc=e)
        else:
            logger.error(f"每日数据更新任务重试次数超限: {str(e)}")
            return f"Max retries exceeded: {str(e)}"

@shared_task
def analyze_stock_patterns():
    """分析股票模式并生成策略结果"""
    logger.info("开始分析股票模式并生成策略结果")
    try:
        # 获取当前日期（使用时区感知的时间）
        today = timezone.now().date()

        # 分布式锁：防止同一天重复执行
        with task_lock(f'analyze_stock_patterns_{today}', timeout=3600) as acquired:
            if not acquired:
                logger.info(f"analyze_stock_patterns {today} 已在运行，跳过本次执行")
                return "Task already running"

            # 检查是否为交易日
            trading_day = TradingCalendar.objects.filter(
                date=today,
                is_trading_day=True
            ).exists()

            if not trading_day:
                logger.info(f"{today} 不是交易日，跳过分析")
                return "Not a trading day"

            # 创建 StockDataFetcher 实例
            fetcher = StockDataFetcher()

            # 使用 StockDataFetcher 的 analyze_stock_pattern 方法分析股票模式
            today_str = today.strftime('%Y-%m-%d')
            logger.info(f"使用 analyze_stock_pattern 分析日期: {today_str}")

            analysis_result = fetcher.analyze_stock_pattern(today_str)

            if analysis_result.get('status') == 'success':
                success_count = 0
                for stock_data in analysis_result.get('data', []):
                    try:
                        success_count += 1
                        logger.info(f"成功分析股票 {stock_data['stock']}")
                    except Exception as e:
                        logger.error(f"处理股票 {stock_data['stock']} 时出错: {str(e)}")

                logger.info(f"任务完成。成功分析 {success_count} 个股票")

                # 发送 Telegram 通知（Redis 去重，每天只发一次）
                try:
                    from django.core.cache import cache
                    tg_cache_key = f'analysis_tg_notified_{today}'
                    if not cache.get(tg_cache_key):
                        if success_count > 0:
                            msg = f"✅ **每日股票分析完成**\n日期: {today}\n成功保存: {success_count} 条龙回头策略结果"
                        else:
                            msg = f"📊 **每日股票分析完成**\n日期: {today}\n筛选结果: 今日未筛出符合龙回头模式的股票"
                        send_telegram_message(msg)
                        cache.set(tg_cache_key, True, timeout=86400)
                    else:
                        logger.info(f"TG 通知今日已发送，跳过重复发送 ({today})")
                except Exception as tg_e:
                    logger.error(f"发送 Telegram 通知失败: {tg_e}")

                return f"分析成功完成。保存了 {success_count} 个结果"
            else:
                error_msg = analysis_result.get('message', '未知错误')
                logger.error(f"分析失败: {error_msg}")
                return f"分析失败: {error_msg}"
            
    except Exception as e:
        logger.error(f"任务失败: {str(e)}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise

@shared_task
def daily_strategy_analysis():
    """每日策略分析（使用 Backtrader 引擎）"""
    logger.info("开始执行每日策略分析 (Backtrader 引擎)")
    try:
        # 获取当前日期
        today = timezone.now().date()
        
        # 检查是否为交易日
        trading_day = TradingCalendar.objects.filter(
            date=today,
            is_trading_day=True
        ).exists()
        
        if not trading_day:
            logger.info(f"{today} 不是交易日，跳过分析")
            return "Not a trading day"
            
        if BacktraderBacktestService is None:
            logger.error("BacktraderBacktestService 未找到，无法执行分析")
            return "Engine not found"
            
        # 使用 Backtrader 引擎分析所有活跃信号 (状态为 'L')
        # 我们回溯过去120天，确保覆盖所有可能还在持仓的信号
        start_date = today - timedelta(days=120)
        
        engine = BacktraderBacktestService()
        result = engine.run_backtest(
            strategy_name=f"每日自动分析_{today}",
            start_date=start_date,
            end_date=today,
            status='L',  # ⭐ 关键：只分析进行中的信号
            update_policy_status=True,  # ⭐ 关键：更新 PolicyDetails 状态
            initial_capital=Decimal('1000000'),
            capital_per_stock_ratio=Decimal('0.1')
        )
        
        logger.info(f"每日策略分析完成: {result.get('message')}")
        return result
        
    except Exception as e:
        logger.error(f"策略分析任务失败: {str(e)}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        return False

@shared_task
def daily_stats_analysis():
    """每日统计分析"""
    try:
        # 获取当前日期
        today = datetime.now().date()
        yesterday = today - timedelta(days=100)
        
        # 检查是否为交易日
        trading_day = TradingCalendar.objects.filter(
            date=today,
            is_trading_day=True
        ).exists()
        
        if not trading_day:
            logger.info(f"{today} 不是交易日，跳过统计")
            return "Not a trading day"
        
        try:
            # 执行统计分析
            analysis_view = ManualStrategyAnalysisView()
            stats = analysis_view.analyze_signals(yesterday, today)
            
            # 保存统计结果
            if stats['total'] > 0:
                StrategyStats.objects.create(
                    date=today,
                    total_signals=stats['total'],
                    first_buy_success=stats['first_buy_success'],
                    second_buy_success=stats['second_buy_success'],
                    failed_signals=stats['failed'],
                    success_rate=round((stats['first_buy_success'] + stats['second_buy_success']) / stats['total'] * 100, 2),
                    avg_hold_days=stats['avg_hold_days'],
                    max_drawdown=stats['max_drawdown'],
                    profit_0_3=stats['profit_distribution']['0-3%'],
                    profit_3_5=stats['profit_distribution']['3-5%'],
                    profit_5_7=stats['profit_distribution']['5-7%'],
                    profit_7_10=stats['profit_distribution']['7-10%'],
                    profit_above_10=stats['profit_distribution']['>10%']
                )
                logger.info(f"成功保存统计数据")
                return True
            else:
                logger.info("没有需要统计的数据")
                return False
        except Exception as analysis_error:
            # 处理 Oracle 连接错误
            if "DPY-4027" in str(analysis_error) or "tnsnames.ora" in str(analysis_error):
                logger.error(f"Oracle 连接配置错误: {str(analysis_error)}")
                return f"Oracle connection error: {str(analysis_error)}"
            raise
            
    except Exception as e:
        logger.error(f"统计分析任务失败: {str(e)}")
        return False

@shared_task
def run_daily_analysis_chain():
    """运行每日分析任务链"""
    chain(
        daily_data_update.s(),
        analyze_stock_patterns.s(),
        daily_strategy_analysis.s(),
        daily_stats_analysis.s(),
        sync_to_notion.si()
    ).apply_async()

@shared_task
def monitor_task_status():
    """监控任务执行状态"""
    # 检查最近的任务执行情况
    recent_tasks = TaskResult.objects.filter(
        date_done__date=datetime.now().date()
    )
    
    # 发送通知或警报
    if recent_tasks.filter(status='FAILURE').exists():
        # 发送警报
        pass

@shared_task
def analyze_trading_signals_daily():
    """每日自动分析交易信号 (Backtrader 引擎)"""
    try:
        # 获取当前日期
        today = timezone.now().date()
        
        # 检查是否为交易日
        trading_day = TradingCalendar.objects.filter(
            date=today,
            is_trading_day=True
        ).exists()
        
        if not trading_day:
            logger.info(f"{today} 不是交易日，跳过分析")
            return {
                'status': 'skipped',
                'message': f"{today} 不是交易日"
            }
        
        if BacktraderBacktestService is None:
            logger.error("BacktraderBacktestService 未找到")
            return {'status': 'error', 'message': 'Engine not found'}
            
        # 执行分析
        engine = BacktraderBacktestService()
        result = engine.run_backtest(
            strategy_name=f"每日信号分析_{today}",
            start_date=today - timedelta(days=60),
            end_date=today,
            status='L',
            update_policy_status=True
        )
        
        # 发送 Telegram 通知
        try:
            if result.get('status') == 'SUCCESS':
                msg = f"📊 **每日 Backtrader 信号分析报告**\n"
                msg += f"日期: {today}\n"
                msg += f"执行状态: 成功\n"
                msg += f"更新信息: {result.get('message')}"
                send_telegram_message(msg)
        except Exception as tg_e:
            logger.error(f"发送 Telegram 通知失败: {tg_e}")
            
        return result
        
    except Exception as e:
        logger.error(f"自动分析交易信号失败: {str(e)}")
        return {
            'status': 'error',
            'message': str(e)
        }

@shared_task
def analyze_trading_signals_weekly():
    """每周自动分析交易信号 (Backtrader 引擎)"""
    try:
        # 获取当前日期
        today = timezone.now().date()
        
        # 检查是否为交易日
        trading_day = TradingCalendar.objects.filter(
            date=today,
            is_trading_day=True
        ).exists()
        
        if not trading_day:
            logger.info(f"{today} 不是交易日，跳过分析")
            return {
                'status': 'skipped',
                'message': f"{today} 不是交易日"
            }
        
        if BacktraderBacktestService is None:
            logger.error("BacktraderBacktestService 未找到")
            return {'status': 'error', 'message': 'Engine not found'}
            
        # 计算分析日期范围（每周分析回溯更久一些）
        start_date = today - timedelta(days=180)
        
        # 执行分析
        engine = BacktraderBacktestService()
        result = engine.run_backtest(
            strategy_name=f"每周信号分析_{today}",
            start_date=start_date,
            end_date=today,
            status='L',
            update_policy_status=True
        )
        
        return result
        
    except Exception as e:
        logger.error(f"自动周度分析交易信号失败: {str(e)}")
        return {
            'status': 'error',
            'message': str(e)
        }

@shared_task
def sync_to_notion(trade_date=None, *args, **kwargs):
    """
    将指定日期或当天的策略结果同步到 Notion
    """
    logger.info("开始执行 Notion 策略同步任务")
    try:
        from basic.services.notion_service import NotionSyncService
        from basic.models import PolicyDetails
        from django.db.models import Q
        
        if trade_date is None:
            # 同步今天的全部策略结果，以及当前状态为进行中（L）的全部策略记录
            today = timezone.now().date()
            queryset = PolicyDetails.objects.filter(
                Q(date=today) | Q(current_status='L')
            )
        else:
            if isinstance(trade_date, str):
                trade_date = datetime.strptime(trade_date, '%Y-%m-%d').date()
            queryset = PolicyDetails.objects.filter(date=trade_date)
            
        service = NotionSyncService()
        success_count = 0
        total_count = queryset.count()
        
        for policy in queryset:
            try:
                if service.sync_policy_to_notion(policy):
                    success_count += 1
            except Exception as item_error:
                logger.error(f"同步单条策略 {policy.id} 出错: {item_error}")
                
        msg = f"📤 **Notion 策略同步完成**\n"
        msg += f"成功同步: {success_count}/{total_count} 条策略记录"
        send_telegram_message(msg)
        
        logger.info(f"Notion 同步任务完成: {success_count}/{total_count} 同步成功。")
        return f"Synced {success_count}/{total_count} records"
    except Exception as e:
        logger.error(f"Notion 同步任务发生异常: {str(e)}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        return f"Error: {str(e)}"


