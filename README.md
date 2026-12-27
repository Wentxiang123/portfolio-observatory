# 持仓观测站 · Portfolio Observatory（v2.0 正式版）

> **GitHub 第二个正式版本（`v2.0.0`）** — 继首版 `v0.4.0`（基础账本与 TOTP 登录）之后的全面升级版本。  
> 定位：**本地优先（Local-First）的个人跨市场持仓量化分析与实时收益对账平台**，覆盖美股/ETF、沪深股票/ETF、国内场外基金（ETF 联接 & 纯债）与加密货币现货，支持多币种（`CNY` / `USD` / `USDT` / `MYR` 等）精确十进制核算。

---

## 版本演进：v2.0 相对首版（v0.4.0）的核心升级

| 模块 | 首版（v0.4.0） | 第二正式版（v2.0.0） |
|---|---|---|
| **访问与模式** | 本地 TOTP 登录与会话管理 | **本机单人免登录模式**（仅监听 `127.0.0.1`，严格校验 Host/回环/跨源，按 `LOCAL_OWNER` 隔离数据，零隐私外泄） |
| **我的组合** | 仅账单入账视图 | **按实际标的聚合**的个人组合视图；手填支持**免选平台/批量粘贴/清仓恢复/二次确认安全删除**；手填与账单冲突仲裁与合并展示 |
| **加减仓与定投** | 手工导入标准账单 | 结构化**加仓/减仓/现金联动/定投计划**；支持**在途申购与赎回**（扣款保留本金不提前承担涨跌、外部转入只剔除一次、赎回生效后停止敞口）；支持 **CSV / XLSX / PDF 多格式交易记录导入** |
| **组合透视** | 基础风险提示 | 独立「组合透视」分析页：手填与账本统一分析、分币种持仓结构、集中度、按金额盈亏排名、**高精度可调涨跌幅单资产情景模拟** |
| **收益日历** | 无 | 独立「收益日历」（`/#calendar`）：按北京时间 `00:00–24:00` 归日，支持**多币种全组合折算（含 MYR）**、外部资金流剔除、每小时 `:05` 后台自动计算、晚间 `19:30–23:00` 基金净值校正与历史补算 |
| **实时行情与组合图** | 定时刷新参考价 | **单标的站内实时行情图**（OKX 443 公共 WebSocket + Yahoo + AKShare 备源退避 + Lightweight Charts）；**全组合今日实时净收益/总资产曲线**（ETF 联接盘中估算与除息校准、纯债日更、SSE 增量与覆盖重建全替换、冷启动复用当日日历） |
| **标的识别与观察** | 纯代码显示 | 自动识别股票/ETF/基金/加密货币中文全称与市场属性；集成「消息观察」与个人研报归档框架 |

---

## 技术栈与架构

### 前端（`apps/web`）
- **核心框架**：React 19 + TypeScript 5.9 + Vite 8 + TanStack Query 5 + Oxlint
- **双图表引擎**：
  - **Lightweight Charts 5**：负责单标的实时分时/K 线抽屉与全组合今日实时净收益/总资产曲线（原生金融图表，高频推点与缩放流畅）。
  - **ECharts 6**：负责组合透视结构图、盈亏排名与收益日历单资产曲线。
- **实时同步**：浏览器原生 `EventSource`（SSE），携带 `after_seq` 与 `curve_version`，断线自动降级轮询并指数退避重连，覆盖范围变化时完整替换曲线杜绝伪跳变。

### 后端与存储（`services/api`）
- **API 与异步服务**：Python 3 + FastAPI + Uvicorn + Pydantic v2 + `asyncio`
- **主数据库**：本地 **PostgreSQL 17**（端口 `55432`，数据目录 `var/private/postgres`）+ SQLAlchemy 2 + `psycopg3` + Alembic
  - 资金与份额全链路采用 Python `Decimal` + PostgreSQL `Numeric(60, 24)`，杜绝浮点误差与加密货币微小数截断。
  - 日历快照、实时曲线、代理配置等通过 `Setting` JSONB 持久化，支持后台并发采样与 Web 并发读取不锁库。
- **多源公开行情与交易所日历**：
  - **加密货币**：OKX 443 公共 WebSocket 实时推价 + REST 5m K 线分页补齐与轮询保底。
  - **美股 / 港股 / ETF / A 股**：Yahoo Finance（分时/日线/除息事件）+ AKShare（A 股备源与限流退避）+ `exchange-calendars` 精准区分休市与缺数。
  - **国内场外基金**：东方财富每日官方净值 + 联接基金目标 ETF 盘中代理估算（含除息校正与异常跳变保护）。
- **后台与核验工具**：API 生命周期内置有界导入任务消费者、旧行情接管租约与日历/净值调度器（`app.import_jobs` / `app.calendar_scheduler` / `app.calendar_job`）；独立导入 Worker（`app.worker`）仅作可选备用进程，与 API 共享同一 PostgreSQL 互斥租约。

---

## 快速启动（Windows / VS Code）

首次安装或确认需要升级时，先核对备份和目标库，单独运行任务 **平台：初始化或升级数据库**。日常启动只启动并检查现有项目数据库。入口说明见 [本机环境](ENVIRONMENT.md) 和 [工作流索引](docs/工作流索引.md)。

### 方式一：VS Code 一键任务（推荐）
1. 在 VS Code 中打开根目录 `个性化持仓量化分析平台.code-workspace`。
2. 菜单「终端 → 运行任务」选择 **平台：启动全部**。
3. 浏览器打开 **http://127.0.0.1:5173** 直接进入工作台。

### 方式二：手动命令启动（项目根目录 PowerShell）
```powershell
# 1. 启动并核对已有项目数据库。首次安装和升级命令见 ENVIRONMENT.md
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -StartOnly

# 2. 终端 1：启动 FastAPI 后端（端口 8000）
$env:PYTHONPATH = "$PWD\services\api"
.\services\api\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 3. （可选）独立导入 Worker：默认已由后端 API 生命周期自动托管，无需手动启动
# 如需单独进程运行，可执行：.\services\api\.venv\Scripts\python.exe -u -m app.worker

# 4. 终端 3：启动前端 Vite 开发服务（端口 5173）
cd apps/web
npm.cmd run dev
```

### 运行隔离测试与前端构建
```powershell
# 后端全量隔离测试（自动启动独立临时 PostgreSQL 集群并可靠收尾，绝不触碰日常库；详见 docs/独立测试数据库使用说明.md）
.\services\api\.venv\Scripts\python.exe scripts\run_isolated_tests.py -- tests -q --tb=short

# 前端代码校验与生产构建
cd apps/web
npm.cmd run lint
npm.cmd run build
```

---

## 安全与数据边界

- **仅限本机回环**：前端与后端默认仅监听 `127.0.0.1`，后端拒绝代理转发头（`Forwarded` / `X-Forwarded-*` / `X-Real-IP`）并校验 `Origin` / `Referer`。
- **隐私数据不入库 Git**：`.gitignore` 已严格排除 `.env`、`var/private/`、`data/`、`output/`、账单 PDF/CSV/XLSX、个人笔记及本地日志；Git 仓库仅跟踪代码、迁移脚本与测试。
- **不造假核算口径**：
  - 外部转入/定投本金与内部买卖均严格从「今日净收益」中剔除。
  - 行情超时或缺失时明确标注未计价项并隐藏不完整的全组合总额，绝不以 0 或跨覆盖范围拼接伪造涨跌。
  - 联接基金盘中估算明确标注模型假设（默认系数 `0.95`）与除息校正，晚间官方净值公布后自动转正并保留「当时估算」与「最终结算」双视图。
- 历史 `v0.4.0` 认证源文件（`auth.py` / `auth_store.py` / `auth_migration.py`）与对应测试仍保留在仓库中作历史参考，不再挂载到当前免登录生产入口。

---

## 仓库地址

- GitHub：[https://github.com/Wentxiang123/portfolio-observatory](https://github.com/Wentxiang123/portfolio-observatory)
- 正式版本标签：`v0.4.0`（首版）→ **`v2.0.0`**（本版）
