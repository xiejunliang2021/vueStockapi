import requests
import logging
from django.conf import settings
from decouple import config
from decimal import Decimal

logger = logging.getLogger(__name__)

class NotionSyncService:
    def __init__(self):
        import os
        self.api_key = os.environ.get("NOTION_API_KEY") or config('NOTION_API_KEY', default=None)
        self.database_id = config('NOTION_DATABASE_ID', default="1642f6e4-ed30-48c0-84d9-aebd05a1ed00")
        
        if not self.api_key:
            # 兼容本地开发环境 /home/opc/.hermes/.env 中获取
            try:
                with open(os.path.expanduser("~/.hermes/.env"), "r") as f:
                    for line in f:
                        if line.startswith("NOTION_API_KEY="):
                            self.api_key = line.split("=", 1)[1].strip().strip('"')
                            break
            except:
                pass
             
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Notion-Version": "2022-06-28", # 兼容前面的数据源请求，原先查询数据库会使用2022-06-28
            "Content-Type": "application/json"
        }
        # 为了稳妥起见，直接跳过 data_source_id 的动态获取，直接使用 database_id 进行 API 调用。
        self.data_source_id = self.database_id

    def get_data_source_id(self):
        return self.database_id

    def sync_policy_to_notion(self, policy_detail):
        """
        Synchronize a single PolicyDetails instance to Notion.
        """
        if not self.api_key or not self.database_id:
            logger.error("Notion sync aborted: API key or Database ID is missing.")
            return False

        data_source_id = self.get_data_source_id()
        if not data_source_id:
            logger.error("Notion sync aborted: Could not resolve data_source_id.")
            return False

        stock_code = policy_detail.stock.ts_code
        stock_name = policy_detail.stock.name
        date_str = policy_detail.date.strftime('%Y-%m-%d')
        strategy_title = f"{stock_name} - {date_str}"

        # 1. Search if the page already exists in this database
        query_url = f"https://api.notion.com/v1/databases/{self.database_id}/query"
        query_payload = {
            "filter": {
                "and": [
                    {
                        "property": "日期",
                        "date": {
                            "equals": date_str
                        }
                    },
                    {
                        "property": "股票代码",
                        "rich_text": {
                            "equals": stock_code
                        }
                    }
                ]
            }
        }

        page_id = None
        try:
            response = requests.post(query_url, json=query_payload, headers=self.headers, timeout=10)
            if response.status_code == 200:
                results = response.json().get('results', [])
                if results:
                    page_id = results[0]['id']
            else:
                logger.error(f"Failed to query Notion page: {response.text}")
        except Exception as e:
            logger.error(f"Error querying Notion page: {str(e)}")

        # Status mapping: map DB choices to Notion's Status values
        status_map = {
            'L': '运行中',
            'S': '归档',
            'F': '暂停'
        }
        notion_status = status_map.get(policy_detail.current_status, '未运行')

        def to_float(val):
            if val is None:
                return None
            return float(val)

        def to_date_str(val):
            if val is None:
                return None
            return val.strftime('%Y-%m-%d')

        # Construct properties according to the redesigned database schema
        properties = {
            "策略": {
                "title": [{"text": {"content": strategy_title}}]
            },
            "股票代码": {
                "rich_text": [{"text": {"content": stock_code}}]
            },
            "股票名称": {
                "rich_text": [{"text": {"content": stock_name}}]
            },
            "日期": {
                "date": {"start": date_str}
            },
            "第一买点": {
                "number": to_float(policy_detail.first_buy_point)
            },
            "第二买点": {
                "number": to_float(policy_detail.second_buy_point)
            },
            "止损": {
                "number": to_float(policy_detail.stop_loss_point)
            },
            "止盈": {
                "number": to_float(policy_detail.take_profit_point)
            },
            "策略类型": {
                "select": {"name": policy_detail.strategy_type}
            },
            "信号强度": {
                "number": to_float(policy_detail.signal_strength)
            },
        "历史成功率": {
            "number": to_float(policy_detail.success_rate / Decimal('100.0')) if policy_detail.success_rate is not None else 0.0
        },
        "持仓价格": {
            "number": to_float(policy_detail.holding_price)
        },
        "持仓盈利": {
            "number": to_float(policy_detail.holding_profit / Decimal('100.0')) if policy_detail.holding_profit is not None else 0.0
        },
            "状态": {
                "status": {"name": notion_status}
            }
        }

        # Optional date fields
        if policy_detail.first_buy_time:
            properties["第一买点时间"] = {"date": {"start": to_date_str(policy_detail.first_buy_time)}}
        if policy_detail.second_buy_time:
            properties["第二买点时间"] = {"date": {"start": to_date_str(policy_detail.second_buy_time)}}
        if policy_detail.take_profit_time:
            properties["止盈时间"] = {"date": {"start": to_date_str(policy_detail.take_profit_time)}}
        if policy_detail.stop_loss_time:
            properties["止损时间"] = {"date": {"start": to_date_str(policy_detail.stop_loss_time)}}

        # Create or Update
        if page_id:
            url = f"https://api.notion.com/v1/pages/{page_id}"
            try:
                response = requests.patch(url, json={"properties": properties}, headers=self.headers, timeout=10)
                if response.status_code == 200:
                    logger.info(f"Successfully updated Notion page for {strategy_title}")
                    return True
                logger.error(f"Failed to update Notion page: {response.text}")
            except Exception as e:
                logger.error(f"Error updating Notion page: {str(e)}")
        else:
            url = "https://api.notion.com/v1/pages"
            payload = {
                "parent": {"database_id": self.database_id},
                "properties": properties
            }
            try:
                response = requests.post(url, json=payload, headers=self.headers, timeout=10)
                if response.status_code == 200:
                    logger.info(f"Successfully created Notion page for {strategy_title}")
                    return True
                logger.error(f"Failed to create Notion page: {response.text}")
            except Exception as e:
                logger.error(f"Error creating Notion page: {str(e)}")

        return False

    def sync_all_policies(self, start_date=None):
        """
        Sync policies from Django DB to Notion.
        """
        from basic.models import PolicyDetails
        
        queryset = PolicyDetails.objects.all().select_related('stock')
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
        
        queryset = queryset.order_by('date')
        total = queryset.count()
        success = 0
        
        logger.info(f"Starting historical sync to Notion, total policies: {total}")
        for policy in queryset:
            try:
                if self.sync_policy_to_notion(policy):
                    success += 1
            except Exception as e:
                logger.error(f"Failed to sync policy {policy.id}: {str(e)}")
                
        logger.info(f"Sync complete. Successfully synced {success}/{total} policies.")
        return success, total
