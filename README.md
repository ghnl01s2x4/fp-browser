# FPBrowser 2.0.0 — 本地 C++ 指纹浏览器工作台

FPBrowser 是一套本地浏览器环境管理工具。每个环境使用独立的 Chromium 用户目录。Windows 桌面端、Web 控制台、CLI、MCP 和 REST 客户端共享同一个进程管理器。内核、程序和用户数据分开存放。

只操作本人管理或明确获准使用的环境、站点和数据。仓库不附带浏览器数据、登录凭据、模型密钥或已编译的内核。使用远程模型前，先确认哪些页面内容可以发给服务商。

## 从哪里开始

**已有 Windows 发布包**：解压整个 `FPBrowser` 文件夹，保留 `_internal/`，双击 `FPBrowser.exe`。首次启动在“系统与多内核”安装内核。默认关闭窗口会最小化到托盘；要停止服务，请在托盘选择“退出”。在终端运行 `FPBrowser.exe --version` 或 `FPBrowser.exe -V` 应输出 `FPBrowser 2.0.0`。

**从源码启动**：使用 Python 3.11+。Windows 桌面模式需要 WebView2；仅使用服务或 SDK 时可将安装项改为 `-e .`。项目使用 MCP Python SDK 1.x 的 `FastMCP` 接口，请按项目依赖安装。

```sh
python -m pip install -e ".[desktop]"
python -m fpbrowser doctor
# 仅在未安装时下载 Chromium 和可选的 Mihomo
python -m fpbrowser install --with-mihomo
python -m fpbrowser doctor
python -m fpbrowser desktop
```

不使用桌面窗口时，选 `python -m fpbrowser ui` 打开 Web 控制台，或选 `python -m fpbrowser serve` 只启动服务。三种入口选一个即可。控制台默认监听本机回环端口 `9322`，实际地址以启动信息为准。在目标浏览器打开服务的 `/self-check` 可离线查看**当前浏览器**的环境特征与兼容性。启用鉴权后，受保护的请求仍须通过认证。

## v2 架构与操作边界

| 层次 | 如何使用 | 如何确认 |
|---|---|---|
| Chromium 159 多内核与移动端指纹 | 默认支持 `chrome-159`（AliasMode）并可一键导入校验 `moltskin-159`（V8 Stealth）与 Android 移动端指纹预设 | 查看 `doctor` 输出，再用自检页核对当前环境。配置预览不代表运行结果 |
| 静默窗口、实时画面墙与 LRU 标签休眠 | 支持静默运行、画面墙预览及闲置窗口标签快照休眠换出（保留会话并在唤醒时无痕恢复全部标签，支持常驻锁定与波次租约保护） | 静默与休眠只影响窗口呈现与常驻进程；登录、验证码与授权提示交由操作人处理 |
| 住宅代理质量、Clash 路由与 6 项防关联体检 | 代理池分开显示连通性、出口类型和重复出口；启动高权账号前可执行 6 项防关联体检与固定出口 IP 漂移锁 | 类型标签是检测结果，不代表来源可信或访问权限。检查路由时不要修改系统代理 |
| 工作流、AI 与无痕被动网络嗅探 | 支持零 `Runtime.enable` 被动 CDP 网络 JSON 嗅探、`data/adapters/*.py` 热插拔自定义适配器与结构化兜底提取 | 对照运行记录检查成功、失败与待人工确认项。创建浏览器环境并不等于注册站点账号 |
| 电商与社媒增长矩阵（六步闭环） | 覆盖选品与评论雷达、爆款五要素拆解池、1242×1656 原创图文卡生成、三层合规词预检、创作中心草稿投递、五步漏斗诊断、评论智能值守及 7/14 天新号阶梯养号计划 | 自动化严格止步于存草稿与草稿回复（不自动点发布、不自动群发消息），遇到登录或平台验证立即停手交由操作人处理 |

## 控制台：10 个业务模块，另有回收站

| 模块 | 主要操作 |
|---|---|
| 1. 窗口管理 | 创建、克隆、启停环境，预览内核报告，按需迁移配置 |
| 2. 分组管理 | 按项目组织环境，批量调整分组 |
| 3. 代理池与动态 IP | 保存可复用的网络配置，查看连接检查结果 |
| 4. Clash 路由中心 | 管理订阅与节点；Mihomo 用独立本机监听端口服务不同环境，不修改系统代理 |
| 5. 扩展中心 | 导入可信目录、ZIP 或原生解包 CRX3；通过清单公钥固定 Extension ID |
| 6. 书签与凭据 | 向**已停止**的环境写入离线编码并带校验和的 Chromium 书签；本地生成 TOTP |
| 7. 窗口同步与排列 | 跨 DPI 主从窗口同步；Windows 全局热键 `Alt+Shift+S` 暂停/恢复。多屏支持网格、层叠、横排、竖排和自定义间距 |
| 8. RPA 与计划任务 | 手动运行工作流或按间隔、每日定时调度；查看运行记录和取消状态 |
| 9. AI & Local API | AI 任务编排、商品与线索管理、本地 API 与 MCP 配置、窗口调试 |
| 10. 系统与多内核 | 注册本机内核、选择默认内核，查看流式下载的字节数、速度、校验和安装进度 |

回收站可还原软删除的环境。清空回收站、删除磁盘数据或覆盖配置前先确认范围并备份。同步输入前核对主从窗口，输入敏感信息前先停止同步。

## 一个服务，多种入口

桌面端启动或接入本机守护进程。MCP 和 CLI 通过 `/system/info` 发现服务，由它管理进程、CDP 连接和实时状态。先开桌面端或 `serve`，再连接 MCP；没有服务时 MCP 可独立运行，CLI 的 `profile start` 则在前台托管。不要把独立的 `BrowserManager` 当作已运行服务的远程客户端。

| 入口 | 用法 |
|---|---|
| CLI | `python -m fpbrowser profile running`、`kernel list`、`ext list`、`rpa list`、`audit list` |
| MCP | `python -m fpbrowser mcp`（stdio），或 `mcp --transport streamable-http`（默认 `:9323/mcp`）；39 个工具及 `fpbrowser://guide` 资源 |
| 本机 REST / CDP | `GET /openapi.json` 查看接口规范；`GET /health` 查看运行状态；`GET /kernels/install-progress` 轮询下载进度；已启动环境通过 `/cdp/{id}` 连接 |
| BitBrowser Local API | 可选 `:54345` 兼容监听默认关闭；在系统设置启用，或以 `serve --compat-port 54345` 启动。使用已覆盖接口的客户端可零改代码接入，如 `POST /browser/list`；不代表所有第三方接口均已实现 |

只监听回环地址。使用 `FPBROWSER_API_URL` 指定非默认本机服务；通过进程环境配置 `FPBROWSER_API_TOKEN`，不要把实际值写进命令、文档或仓库。若收到 401，先核对鉴权和工作目录，不要重复执行写操作。

### Python SDK

```python
from fpbrowser import ProfileStore, SettingsStore, __version__

print(__version__)
print(SettingsStore().get("default_kernel_id"))
print(len(ProfileStore().list()))
```

原有 `BrowserManager`、`BrowserProfile`、`ProfileStore`、`GroupStore`、`ProxyStore`、`ClashManager` 等导入保持兼容。v2 新增：

- 状态和审计：`SQLiteStorage`、`SettingsStore`、`AuditStore`；
- 内核和资产：`KernelManager`、`ExtensionStore`、`BookmarkStore`；
- 自动化：`WindowSyncer`、`RPAStore`、`RPAEngine`、`RPAScheduler`；
- 本地凭据：`generate_totp`、`encrypt_secret`、`decrypt_secret`。

## 数据、迁移与日志

- `FPBROWSER_HOME` 指向可写工作目录；`FPBROWSER_BINARY_PATH` 和 `FPBROWSER_MIHOMO_PATH` 可指定已有二进制。切换目录前退出服务，确保所有客户端指向同一工作目录。
- `data/fpbrowser.db` 使用 SQLite WAL。首次迁移旧环境、分组和代理 JSON 时保留 `.migrated.bak`；损坏文件单独隔离。浏览器数据在 `data/profiles/`。备份时应先停止写入，不能只复制正在使用的主数据库文件。
- Windows 通过 Win32 DPAPI 保护受支持的凭据字段，**不是整库加密**。非 Windows 的 `plain:` 仅为 Base64 编码；不要依赖它保密，也不要假设 DPAPI 密文可以跨用户解锁。
- 迁移支持 Cookie、CSV、JSON 和 ZIP。只搬配置时优先使用 `python -m fpbrowser profile export profiles.json`，CLI 默认不导出凭据。迁移包可能包含会话数据；密码保护的字段不代表整份 ZIP 已加密。只处理本人获准管理的数据，导入前先在隔离目录核对。
- 启动异常先看 `data/logs/fpbrowser.log`。如果工作目录不可写，Windows 错误框会在临时日志写入成功时给出位置。分享前删除路径和敏感信息。

## 提交与发布前的隐私检查

1. 用独立的 `FPBROWSER_HOME` 做演示与测试。导出文件放在仓库外；不要分享含客户资料、账号信息或本机目录的截图、CSV、日志和配置。
2. 运行 `git status --short` 和 `git diff --cached`，逐项查看待提交内容。用 `git ls-files --cached --ignored --exclude-standard` 检查已跟踪但现在被忽略的文件。`.gitignore` 不会从索引或历史记录中删除它们。
3. 发布前另查历史提交、构建产物与依赖许可。发现敏感信息先停止发布，撤销或轮换已暴露的凭据，再按仓库流程清理历史。通过静态检查不等于整个仓库可以公开。

## 构建与验证

```sh
python -m pip install -e ".[desktop,dev,build]"
python scripts/build_desktop.py --skip-build --print-cmd
python scripts/build_desktop.py
```

预览选项不会编译。脚本从 `pyproject.toml` 读取版本，生成 `build/version_info.txt`；Windows 构建将 `VSVersionInfo` 写入 `RT_VERSION`。分发整个 `dist/FPBrowser/`，不要打包个人的 `data/` 或下载缓存。

Windows 版是 GUI 子系统程序，不创建控制台。PowerShell 5.1 中需要等待并捕获版本时，使用 `$v = & .\dist\FPBrowser\FPBrowser.exe --version | Out-String`。将 `FPBROWSER_TEST_EXE` 指向临时目录内的构建产物，可在单元测试中额外验证窗口事件、版本和 MCP 管道。

提交前在隔离工作目录依次通过五道门禁：

1. `python -m pytest tests/unit -q`：存储、服务、SDK、打包与文档。
2. `python tests/verify_e2e.py`：浏览器、REST、CDP 与 MCP（15/15）。
3. `python tests/verify_clash.py`：Mihomo 和本地测试路由（8/8）。
4. `python tests/verify_console.py`：真实浏览器控制台（8/8）。
5. `python scripts/build_desktop.py --skip-build --print-cmd`：检查资源与导入清单；Windows 发布时再实编译，核对 EXE 文件属性和两个版本参数。

详见 [AI 接入与接口索引](docs/AI_GUIDE.md)、[维护手册](AGENTS.md) 和 [可复用技能](skill/fp-browser/SKILL.md)。
