# 持仓观测站 · Portfolio Observatory

> **定位**：**本地优先（Local-First）的个人跨市场持仓量化分析、多券商账单对账与区间复盘平台**，覆盖美股/ETF、沪深股票/ETF、国内场外基金（ETF 联接 & 纯债）与加密货币现货，支持多币种（`USD` / `CNY` / `HKD` / `USDT` / `MYR` 等）精确十进制核算。  
> **核心原则**：本机单人回环运行、私有数据不入 Git、严格区分账本与观察口径、金额与份额全链路采用 `Decimal`、缺失价格或未平账绝不补零或伪造收益。

---

## 当前已实现的核心能力

| 模块 | 当前能力（以代码与隔离测试为准） |
|---|---|
| **按账户补齐导入与多格式核对台** | 统一账单导入工作台，**IBKR（Activity Statement CSV）与 moomoo（英文月结单 PDF）并列一等入口**，同时支持通用 CSV / Excel / PDF / 截图包与手工列映射；现金与证券持仓独立双平账（现金平但持仓不平仍阻断）、空仓期初与无交易已核月支持、同文件 `record_only` 升级 `ledger` 与部分重叠补录去重、多月乱序一次上传自动排序与跨月衔接预检、提交回执与可追溯撤回 |
| **区间复盘、归因与绩效核算** | 独立「区间复盘」页：支持自然周/月/季/年与自定义区间，按北京时间归日；提供净贡献拆解、**TWR / MWR / 最大回撤 / 基准对照**、交易行为统计、FIFO 与 `+7 / +30` 有效交易日回放、重点交易与导入回执直达复盘；区分「账本已核算」与「持仓价格贡献估算」，并支持离线回填试算与显式落库 |
| **数据健康与标的映射** | 按 `(owner, account_id, raw_symbol)` 维护行情代码映射，提供数据健康检查与可操作缺口定位（账期覆盖、缺价标的、映射待核、回填前公开行情按需准备与落库后复验） |
| **消息观察与暴露关联** | 「消息观察」工作台：支持 SEC 公告、公司事件与宏观日程归档、原文证据链接、按持仓与基金穿透计算风险暴露、区分成交前已公开与成交后发布 |
| **我的组合与收益日历** | 按实际标的聚合的个人组合视图，支持手填持仓快照、结构化加减仓、定投计划与在途申购/赎回；独立「收益日历」（`/#calendar`）支持多币种折算、外部资金流剔除与晚间净值校正 |
| **实时行情与全组合今日曲线** | 单标的实时分时/K 线抽屉（OKX 公共 WebSocket + Yahoo + AKShare 备源退避）与全组合今日实时净收益/总资产曲线（SSE 增量同步与覆盖变化全替换） |
| **单账户只读核算与美股轻合并（Step 10 进行中）** | Phase 1 核心引擎已落地：按 `owner + account_id + Event.currency` 单账户只读重建（不混入全局手填现金、不覆盖全组合日结）、美股 USD 轻合并（拆分已核与待补账户、按合并净值路径重算 TWR/回撤）、跨账户手动内部划转配对与跨日在途资产核算（含独立费用单计与未配对疑似划转暂停保护）；Phase 2 路由与前端切换接入待推进 |

---

## 技术栈与架构

### 前端（`apps/web`）
- **核心框架**：React 19 + TypeScript 5.9 + Vite 8 + TanStack Query 5 + Oxlint
- **契约生成**：后端 FastAPI 离线导出 `apps/web/src/api/generated/openapi.json`，经 `openapi-typescript` 生成 `schema.d.ts`（禁止手改生成文件）
- **双图表引擎**：
  - **Lightweight Charts 5**：单标的实时分时/K 线抽屉与全组合今日实时净收益/总资产曲线。
  - **ECharts 6**：组合透视结构图、区间复盘净值/归因图与收益日历曲线。
- **实时同步**：浏览器原生 `EventSource`（SSE），携带 `after_seq` 与 `curve_version`，断线自动降级轮询并指数退避重连。

### 后端与存储（`services/api`）
- **API 与服务**：Python 3.12 + FastAPI + Uvicorn + Pydantic v2 + `asyncio`
- **主数据库**：本地 **PostgreSQL 17**（端口 `55432`，数据目录 `var/private/postgres`）+ SQLAlchemy 2 + `psycopg3` + Alembic
  - 资金与份额全链路采用 Python `Decimal` + PostgreSQL `Numeric(60, 24)`，杜绝浮点误差与微小数截断。
  - 关系化日结与导入模型支持严格 owner 隔离与可撤销审计链（`ImportSource` / `ImportParseVersion` / `ImportCommitGroup` / `Event` / `DailyPnlRow`）。
- **多源公开行情与交易所日历**：
  - **加密货币**：OKX 443 公共 WebSocket 实时推价 + REST K 线补齐。
  - **美股 / 港股 / ETF / A 股**：Yahoo Finance + AKShare（备源与限流退避）+ `exchange-calendars` 区分休市与缺数。
  - **国内场外基金**：东方财富官方净值 + 联接基金盘中估算（含除息校正与晚间官方净值转正）。
- **后台调度**：API 生命周期内置有界任务消费者与日历/净值调度器；独立 Worker（`app.worker`）为可选备用进程，与 API 共享 PostgreSQL 互斥租约。

---

## 快速启动（Windows / VS Code）

日常启动与数据库初始化/升级分离。首次安装或升级前请先核对备份与目标库，详细步骤见 [本机环境说明](ENVIRONMENT.md) 和 [工作流索引](docs/工作流索引.md)。

### 方式一：VS Code 一键任务（推荐）
1. 在 VS Code 中打开根目录 `个性化持仓量化分析平台.code-workspace`。
2. 菜单「终端 → 运行任务」选择 **平台：启动全部**。
3. 浏览器打开 **http://127.0.0.1:5173** 进入工作台。

### 方式二：手动命令启动（项目根目录 PowerShell）
```powershell
# 1. 启动并核对已有项目数据库（首次安装与升级命令见 ENVIRONMENT.md）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -StartOnly

# 2. 启动 FastAPI 后端（端口 8000）
$env:PYTHONPATH = "$PWD\services\api"
.\services\api\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 3. 启动前端 Vite 开发服务（端口 5173）
cd apps/web
npm.cmd run dev
```

### 验证与隔离测试
```powershell
# 后端隔离测试（自动拉起独立临时 PostgreSQL 集群并清理，严禁连接日常库）
.\services\api\.venv\Scripts\python.exe scripts\run_isolated_tests.py tests/test_09_broker_ingestion.py tests/test_10_scoped_analytics_and_transfers.py

# OpenAPI 离线契约同步检查
.\services\api\.venv\Scripts\python.exe scripts\check_openapi_sync.py --check

# 前端代码校验、单元测试与生产构建
npm.cmd --prefix apps/web run lint
npm.cmd --prefix apps/web run test:unit
npm.cmd --prefix apps/web run build
```

---

## 安全与数据边界

- **仅限本机回环**：前后端默认仅监听 `127.0.0.1`，后端拒绝代理转发头并校验 `Origin` / `Referer`，所有查询按 `LOCAL_OWNER` 严格隔离。
- **隐私数据不入 Git**：`.gitignore` 排除 `.env`、`var/private/`、`data/`、`output/`、真实账单 PDF/CSV/XLSX、个人报告与本地日志；所有测试仅使用合成或脱敏样本。
- **核算与核对底线**：
  - 外部资金流、内部买卖与跨账户内部划转均与投资损益严格分离；跨日划转通过显式在途资产衔接，费用只计一次。
  - 缺失行情、缺期初或未平账时明确标示状态并阻断不可信汇总，绝不以 0 补齐或拿单户小计冒充全貌。
- 历史 `v0.4.0` 认证源文件（`auth.py` / `auth_store.py` / `auth_migration.py`）仅保留作参考，不再挂载到本机单人模式路由。

---

## 仓库与版本

- GitHub：[https://github.com/Wentxiang123/portfolio-observatory](https://github.com/Wentxiang123/portfolio-observatory)
- 演进里程碑：`v0.4.0`（基础账本与 TOTP）→ `v2.0.0`（本机免登录、实时曲线与收益日历）→ 当前 `main`（区间复盘、消息观察、IBKR/moomoo 双券商对账与 Step 10 单账户/美股轻合并持续迭代中）
