import os
import requests
import logging

logger = logging.getLogger(__name__)

class NotionStrategyClient:
    DATABASE_ID = "1642f6e4-ed30-48c0-84d9-aebd05a1ed00"

    def __init__(self):
        self.api_key = os.environ.get("NOTION_API_KEY")
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Notion-Version": "2022-06-28"
        }

    def add_backtest_result(self, stock_name, stock_code, strategy_type, profit, signal_strength):
        url = "https://api.notion.com/v1/pages"
        payload = {
            "parent": {"database_id": self.DATABASE_ID},
            "properties": {
                "策略": {"title": [{"text": {"content": f"{stock_name} - {strategy_type}"}}]},
                "股票名称": {"rich_text": [{"text": {"content": stock_name}}]},
                "股票代码": {"rich_text": [{"text": {"content": stock_code}}]},
                "策略类型": {"select": {"name": strategy_type}},
                "持仓盈利": {"number": profit / 100 if isinstance(profit, (int, float)) else 0},
                "信号强度": {"number": signal_strength},
                "状态": {"status": {"name": "运行中"}}
            }
        }
        try:
            response = requests.post(url, headers=self.headers, json=payload, timeout=10)
            if response.status_code == 200:
                logger.info(f"✅ Notion 入库成功: {stock_name}")
                return True
            else:
                logger.error(f"❌ Notion 入库失败: {response.text}")
                return False
        except Exception as e:
            logger.error(f"❌ Notion 入库异常: {e}")
            return False
