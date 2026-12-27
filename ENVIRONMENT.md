# 本机开发环境

在 Windows 项目根目录运行以下命令。API 使用 services/api/.venv 下的 Python 3.12。OCR 在 services/ocr/.venv 独立运行，依赖文件在各自服务目录内。无需执行 Activate.ps1。历史检查报告只代表当时机器的状态。

## 数据库和启动

项目使用 PostgreSQL 17 独立集群，地址为 127.0.0.1:55432，目录为 var/private/postgres。系统服务的 5432 不用于本项目。不要覆盖 .env 或提交连接串。脚本的执行策略只对当前子进程有效。

首次安装或准备升级时，先确认目标、备份和恢复方案。单独执行以下命令会初始化或升级数据库并运行种子逻辑。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
```

日常使用 VS Code 的“平台：启动全部”或下列快捷入口，二选一。两者先以 -StartOnly 启动并核对已有数据库，不运行迁移或种子逻辑。校验不通过时先查目标库、凭据和迁移版本。不要直接换库或执行升级。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\launch_platform.ps1
```

单独调试前先启动并核对已有数据库。API 使用 8000，前端使用 5173，不要在同一端口重复启动。独立 Worker 仅按需使用。

## 图片账单与扫描 PDF

使用前核对数据库是否已升级到 `0011`。升级前先备份并确认恢复方案。日常启动不会升级数据库。

在独立 OCR 环境安装锁定依赖。手动将 PaddleX 官方 PP-OCRv5 移动版检测和识别推理模型分别放入 `%USERPROFILE%\.paddlex\official_models\PP-OCRv5_mobile_det` 和 `%USERPROFILE%\.paddlex\official_models\PP-OCRv5_mobile_rec`。两个目录各自直接包含 `inference.json`、`inference.yml` 和 `inference.pdiparams`。也可用 `PADDLE_OCR_MODEL_DIR` 指定这两个模型目录的共同父目录。权重留在仓库外。

```powershell
services\ocr\.venv\Scripts\python.exe -m pip check
services\ocr\.venv\Scripts\python.exe services\ocr\worker.py --check-weights
```

`weights_available=true` 只表示文件齐全。构建前端后运行下方 M1b 浏览器测试，用合成成交截图验证实际识别、核对和原图定位。缺少权重时不会自动下载或上传原件。API 管理识别进程，无需单独启动 OCR 服务。

从交易页进入导入中心，新建图片包，按原始顺序添加附件。每包最多 10 件、50 MiB、40 页，单文件最多 20 MiB。识别后对照原件核对成交状态、金额、费用、币种和时区。持仓快照单独提交到同币种真实账户，混合包先核对成交结果。撤回时先撤派生快照，再撤父交易。

## 测试

```powershell
services\api\.venv\Scripts\python.exe scripts\run_isolated_tests.py -- tests -q --tb=short
services\api\.venv\Scripts\python.exe scripts\check_openapi_sync.py --check
npm.cmd --prefix apps/web run lint
npm.cmd --prefix apps/web run test:unit
npm.cmd --prefix apps/web run build
services\api\.venv\Scripts\python.exe scripts\run_m1b_playwright.py
```

浏览器测试按内容选择 b0、b2、m1a 或 m1b 的运行脚本。默认使用 Edge，也可用 PLAYWRIGHT_CHANNEL 指定 chrome。每次只运行一套，避免共享结果目录。详见[独立测试说明](docs/独立测试数据库使用说明.md)。
