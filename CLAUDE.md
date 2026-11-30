# CLAUDE.md

This file provides guidance to agents when working with code in this repository.

## 高层次代码架构

- 本项目是一个基于 Django 的 Web 应用程序，使用 Django REST Framework 构建 RESTful API。
- 项目精通 Python/Django 后端、Vue 3 前端、A 股量化交易（Backtrader/Tushare/AkShare）。
- 环境：Oracle Linux 8 (ARM64 架构) @ Oracle Cloud。
- 代码库主要由 `basic` 和 `weighing` (以及 `backtest`) 应用组成。
- 项目配置支持 Oracle 和 MySQL 两种数据库，通过 `weighing/db_router.py` 进行数据库路由管理。
- 使用 Celery 作为异步任务队列，Redis 作为 Celery 的消息代理。
- 环境变量通过 `python-decouple` 进行管理。

## 环境设置 (使用 uv)

1.  **同步依赖**: `uv sync`
2.  **激活环境**: `source .venv/bin/activate` (或直接使用 `.venv/bin/python`)

## Django 管理命令

- **运行开发服务器**: `python manage.py runserver`
- **数据库迁移**:
    - `python manage.py makemigrations`
    - `python manage.py migrate`
- **创建超级用户**: `python manage.py createsuperuser`
- **常用工具命令**:
    - `python manage.py cleanup_db`
    - `python manage.py fetch_and_save_stock_data`
    - `python manage.py manual_analysis`

## 运维操作指南

- **服务管理**: 使用 `systemctl` 管理 `celery-worker`, `celery-beat`, `redis` 和 `nginx`。
- **验证流**: 修改后端逻辑后，必须使用 `uv run python manage.py test` 或 `pytest` 验证。

## ⚠️ 核心注意事项

1.  **ARM 架构兼容性**: 注意部分 C 扩展库在 ARM 下的编译问题（如 `oracledb` 驱动）。
2.  **Oracle Wallet**: 确保环境变量 `TNS_ADMIN` 指向正确的 Wallet 目录。
3.  **量化逻辑**: 回测任务应提交至 Celery 异步执行，严禁在 Request 线程内进行大规模回测。
4.  **数据库路由**: 跨库操作需参考 `weighing/db_router.py`。Oracle 库主要存放行情与回测底表，MySQL 存放业务配置。
