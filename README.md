
# vueStockapi 项目

`vueStockapi` 是一个基于 Django 和 Django REST Framework 构建的 Web 应用程序，旨在提供一个强大的后端服务，用于处理与股票数据和称重系统相关的业务逻辑。项目集成了 Celery 用于异步任务处理，并支持 Oracle 和 MySQL 双数据库环境。

## ✨ 功能特性

- **RESTful API**：使用 Django REST Framework 提供标准化、高性能的 API 接口。
- **双数据库支持**：通过自定义的数据库路由（`weighing/db_router.py`），同时支持 Oracle 和 MySQL 数据库，实现了不同业务数据的分离存储。
- **异步任务处理**：集成 Celery 及 `django-celery-beat`，用于执行耗时的后台任务（如数据抓取、分析等）和周期性任务调度。
- **模块化应用**：项目包含 `basic` 和 `weighing` 两个核心 Django 应用，分别处理基础数据和称重相关业务，结构清晰，易于扩展。
- **自定义管理命令**：提供了一系列实用的 `manage.py` 命令，用于数据库清理、迁移重建、数据获取等，简化了日常开发和维护工作。
- **环境变量管理**：使用 `python-decouple` 管理项目配置，将敏感信息与代码分离，增强了项目的安全性与可移植性。
- **CORS 支持**：通过 `django-cors-headers` 中间件，轻松处理跨域资源共享问题，方便前后端分离开发。
- **静态文件服务**：集成了 Django 静态文件处理，并为 Admin 和 DRF 提供了必要的静态资源。

## 🏗️ 技术架构

- **环境**: Oracle Cloud ARM (Oracle Linux 8)
- **后端框架**: Django 4.2
- **API 框架**: Django REST Framework + SimpleJWT
- **前端框架**: Vue 3 (Composition API)
- **异步任务**: Celery + Redis
- **数据库**: Oracle Autonomous DB (Wallet) & MySQL
- **环境管理**: [uv](https://github.com/astral-sh/uv)
- **进程管理**: Systemd (Celery, Redis)
- **Web 服务器**: Nginx + uWSGI

## 🚀 快速开始

### 1. 环境准备

本项目已放弃 Conda，改用 **uv** 进行极速依赖管理。

```bash
# 安装 uv (如果尚未安装)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 克隆项目
git clone <your-repository-url>
cd vueStockapi

# 同步环境并安装依赖
uv sync
```

### 2. 配置与运行

- **环境变量**: 参考 `settings.py` 配置 `.env` 文件。
- **Oracle Wallet**: 确保 Wallet 文件位于 `vueStockapi/` 目录下，并配置 `TNS_ADMIN` 环境变量。
- **运行服务**:

```bash
# 启动 Django
uv run python manage.py runserver

# 启动 Celery (生产环境推荐使用 systemctl)
uv run celery -A vueStockapi worker -l info
```

## 🤖 开发规范

本项目遵循 `GEMINI.md` 中定义的开发规范。所有 AI 辅助开发应首先读取该文件以了解：
- 专家级全栈量化助手的角色定位。
- 数据库路由与跨库操作规范。
- 运维与部署的最佳实践。


现在，您可以通过浏览器访问 `http://127.0.0.1:8000` 来查看项目运行情况。

## 📋 API 端点说明

本项目提供以下组合回测 API 端点（完整模块手册见 [`backtest/README.md`](backtest/README.md)）：

### 1. 启动异步组合回测

- **URL**: `/api/backtest/portfolio/run/`
- **Method**: `POST`
- **说明**: 立即创建 `PENDING` 回测记录并投递至 Celery `backtest` 队列（`prefork` 多进程池），支持自定义引擎（`use_backtrader=false`）、Backtrader 龙回头引擎与连续涨停共享资金池引擎（`strategy_type="连续涨停"`）。
- **请求体示例**:
  ```json
  {
      "filters": {
          "strategy_name": "龙回头-2026Q4",
          "strategy_type": "龙回头",
          "stock_code": "000001.SZ",
          "start_date": "2026-10-01",
          "end_date": "2026-10-31"
      },
      "backtest_params": {
          "total_capital": 1000000,
          "capital_per_stock_ratio": 0.1,
          "buy_timeout_days": 10,
          "hold_timeout_days": 60,
          "use_backtrader": true,
          "commission": 0.0003,
          "slippage": 0.0,
          "data_source": "tushare",
          "db_alias": "default"
      }
  }
  ```
- **成功响应 (`202 Accepted`)**:
  ```json
  {
      "message": "组合回测任务已启动",
      "task_id": "e2b73bbe-23af-4305-b2c4-895e932a82a6"
  }
  ```

### 2. 查询任务状态 / 结果列表 / 详情 / 交易明细 / 删除

- **任务状态**: `GET /api/backtest/portfolio/task/<task_id>/`（返回 `PENDING/RUNNING/SUCCESS/FAILURE`、`result_id` 与绩效摘要）
- **结果列表**: `GET /api/backtest/portfolio/results/`（精简分页响应，不含 `trades` 与 `equity_curve`，避免 N+1 查询）
- **结果详情**: `GET /api/backtest/portfolio/<id>/`（返回完整参数 `params_json`、每日净值曲线 `equity_curve`、年化收益率、夏普比率、卡玛比率、盈亏比）
- **交易明细**: `GET /api/backtest/portfolio/<id>/trades/`（返回整手成交数量、费后净盈亏与统一英文 `sell_reason`：`take_profit` / `stop_loss` / `ma_exit` / `timeout` / `end_of_backtest`）
- **删除记录**: `DELETE /api/backtest/portfolio/<id>/delete/`（校验创建者或管理员权限）

## 🔬 量化引擎近期核心优化（2026-11 ~ 2026-12）

- **均线过滤与均线破位出场策略**（`backtest/ma_filter.py`、`backtest/serializers.py`、`backtest/tasks.py`、`backtest/services/backtest_service.py`、`backtest/services/backtrader_service.py`、`backtest/strategies_backtrader.py`、`backtest/strategies_limit_break.py`）：
  - 同时接入「龙回头」（自定义引擎 + Backtrader 引擎）与「连续涨停」（Backtrader 引擎），默认关闭保持向后兼容。
  - 支持独立开关与 `and`/`or` 组合：价格在 N 日均线之上（`enable_ma_price_filter`，默认 30 日）与短期均线在长期均线之上（`enable_ma_cross_filter`，默认 18 日 > 60 日），均线支持 `sma` / `ema`。
  - 严格无未来函数与 T+1：开盘前按 `T-1` 有效交易日收盘数据（自动隔离停牌日并前置预热窗口）校验买入过滤与均线破位，破位后次日开盘价市价离场并记为 `sell_reason='ma_exit'`（均线破位）。
  - 支持通过 `enable_stop_loss` 与 `enable_timeout_exit` 独立开关原有止损和超时卖出，可灵活组合纯「均线破位 + 止盈」策略。

- **龙回头递归买点计算**（`basic/utils.py`）：`StockDataFetcher.calculate_price_points` 15 日内存在涨停时从涨停前 3 日窗口起递归向前跳过所有涨停日，直到连续 3 个非涨停交易日取最高价；15 日内无涨停时直接取首个涨停日前 3 日最高价；新增 `up_limit > 0` 与 `Decimal` 容差校验避免脏数据误判。
- **龙回头实际成交价动态止盈**（`basic/services/strategy_service.py`、`backtest/services/backtest_service.py`、`backtest/strategies_backtrader.py`、`basic/utils.py`）：新增 `compute_dynamic_take_profit` 工具函数，在自定义回测引擎、Backtrader 引擎（`DragonTurnBacktraderStrategy`）、盘后信号跟踪器（`track_active_signals`）与 `analyze_trading_signals` 中，统一按实际买入成交价（含低开与滑点）与信号原止盈比例动态联动计算止盈价，同时保持止损优先于止盈。
- **连续涨停回溯参数透传**（`backtest/serializers.py`、`backtest/tasks.py`、`backtest/strategies_limit_break.py`）：将连续涨停默认 `lookback_days` 调整为 `15`，并支持通过回测 API `backtest_params.lookback_days` 配置透传。
- **消除未来函数**：严格在 `signal_date` 次日起至 `signal_date + buy_timeout_days` 窗口内按限价单撮合（低开按开盘价，否则按买点价），修复 Backtrader 缺失开盘价与市价单误用问题。
- **A 股实盘约束与费率**：统一启用严格 `T+1`、100 股整手、停牌（`volume <= 0`）与一字涨跌停拦截、最低 5 元佣金 + 卖出 0.05% 印花税、同日触发时止损优先于止盈、期末未平仓头寸按收盘价强平对齐账实。
- **连续涨停共享资金池与真前复权**：将 `run_limit_break_backtest` 重构为单 `Cerebro` 多标的共享资金池回测；`TushareDataService` 改用 `ts.pro_bar(adj='qfq')` 结合 `stk_limit` 精确判定涨跌停。
- **数据库性能与线上表解耦**：`StrategyService` 改用数据库端过滤及 `800` 分片查询规避 Oracle `ORA-01795`；回测保持纯只读 Oracle，严禁改写 `PolicyDetails`，每日盘后信号状态由独立的 `StrategyService.track_active_signals` 无资金约束更新。
- **测试与专用 Worker**：
  ```bash
  # 离线单元测试（使用 SQLite test_settings，不接触线上库）
  .venv/bin/python manage.py test backtest basic --settings=vueStockapi.test_settings -v 1

  # 启动专用 CPU 回测 Worker（prefork 消费 backtest 队列）
  ./deploy/start_backtest_worker.sh
  ```

## ⚙️ 项目管理命令

项目提供了一些自定义的 `manage.py` 命令以简化维护工作：

- **清理数据库（删除所有表）**:
  ```bash
  python manage.py cleanup_db
  ```

- **清理所有表数据（保留表结构）**:
  ```bash
  python manage.py cleanup_tables
  ```

- **重建数据库迁移记录**:
  ```bash
  python manage.py rebuild_migrations
  ```

- **检查数据库表文件**:
  ```bash
  python manage.py check_tables
  ```

- **手动执行策略分析**:
  ```bash
  python manage.py manual_analysis
  ```

- **获取或更新股票数据**:
  ```bash
  python manage.py fetch_and_save_stock_data
  ```

## 部署

项目包含 `uwsgi.ini` 配置文件，表明可以很方便地通过 uWSGI 进行部署。通常与 Nginx 配合使用，实现高性能的生产环境部署。

## 🤝 贡献

欢迎对本项目做出贡献。如果您有任何问题或建议，请随时提交 Issue 或 Pull Request。

## 📄 许可证

本项目采用 [MIT](LICENSE) 许可证。
