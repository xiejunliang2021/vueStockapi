import logging
import os
from decouple import config
import requests

logger = logging.getLogger(__name__)


class NotionStrategyClient:
    """Notion 策略客户端（从 .env 读取配置，不再硬编码数据库ID）"""

    def __init__(self, database_id=None, api_key=None):
        self.database_id = database_id or config("NOTION_DATABASE_ID", default=os.environ.get("NOTION_DATABASE_ID", ""))
        self.api_key = api_key or config("NOTION_API_KEY", default=os.environ.get("NOTION_API_KEY", ""))
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Notion-Version": "2022-06-28",
        }

    def add_backtest_result(self, stock_name, stock_code, strategy_type, profit, signal_strength):
        if not self.api_key or not self.database_id:
            logger.warning("未配置 NOTION_API_KEY 或 NOTION_DATABASE_ID，跳过 Notion 写入")
            return False

        url = "https://api.notion.com/v1/pages"
        payload = {
            "parent": {"database_id": self.database_id},
            "properties": {
                "策略": {"title": [{"text": {"content": f"{stock_name} - {strategy_type}"}}]},
                "股票名称": {"rich_text": [{"text": {"content": stock_name}}]},
                "股票代码": {"rich_text": [{"text": {"content": stock_code}}]},
                "策略类型": {"select": {"name": strategy_type}},
                "持仓盈利": {"number": profit / 100 if isinstance(profit, (int, float)) else 0},
                "信号强度": {"number": signal_strength},
                "状态": {"status": {"name": "运行中"}},
            },
        }
        try:
            response = requests.post(url, headers=self.headers, json=payload, timeout=10)
            if response.status_code == 200:
                logger.info(f"✅ Notion 入库成功: {stock_name}")
                return True
            logger.error(f"❌ Notion 入库失败: {response.text}")
            return False
        except Exception as e:
            logger.error(f"❌ Notion 入库异常: {e}")
            return False
