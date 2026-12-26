# FPBrowser 2.0.0 · AI 客户端接入手册

目标：让 Desktop、MCP 和 CLI 看见同一批运行中的窗口，操作后能确认结果，并且只关闭自己启动的窗口。

## 1. 连接桌面进程

先运行 `python -m fpbrowser doctor`。如未安装，按 [README](../README.md) 准备 Python 3.11+、Chromium 159 C++ 内核和可选的 Mihomo。先开桌面端，或者运行 `python -m fpbrowser serve`。二者不需要同时启动。默认监听本机回环端口 `9322`。在“本地 API 与 MCP”复制当前实例的 OpenAPI 地址，不要假定端口固定。

服务端使用 MCP Python SDK 1.x 的 `FastMCP` 接口。若提示找不到 `mcp.server.fastmcp`，在当前环境按 `pyproject.toml` 重新安装项目。**Windows 请从「AI & Local API」重新复制 stdio 配置**，替换旧的 `python.exe` 或批处理启动项并重启 MCP 客户端。发布包直接运行窗口版 `FPBrowser.exe`，参数为 `["mcp"]`；源码模式使用同一虚拟环境的 `pythonw.exe`，避免 GUI 客户端打开控制台。其他平台示例：

```json
{
  "mcpServers": {
    "fpbrowser": {
      "command": "python",
      "args": ["-m", "fpbrowser", "mcp"]
    }
  }
}
```

需要本机 HTTP 传输时运行 `python -m fpbrowser mcp --transport streamable-http --port 9323`，连接该回环端口的 `/mcp`。另支持 `sse`。不要把管理接口公开到外网。共享服务的地址由 `FPBROWSER_API_URL` 指定；认证信息通过进程环境 `FPBROWSER_API_TOKEN` 提供，切勿写入配置样例、聊天、URL 或日志。

**确认服务归属**：`GET /system/info` 用于发现守护进程，`GET /health` 用于查询运行状态。对照 `browser_list_running()` 和 `python -m fpbrowser profile running` 的环境 ID。发现不一致时核对端口和 `FPBROWSER_HOME`；如果 MCP 比桌面端更早启动，它可能已经建立独立管理器，应结束该会话后重新连接。CLI 的 `profile start` 在没有守护进程时会前台托管。桌面端关闭窗口通常只是收回托盘。

## 2. 一次可核验的离线检查

1. 调用 `profile_list()` 和 `browser_list_running()`。选择获准检查的测试环境，记录原始运行状态。没有合适环境且允许创建时，使用 `profile_create(name="local-check")`，读取返回的 `id`。
2. 如尚未启动，调用 `browser_start(profile_id=ID)`。需要转交 Playwright 时使用已返回的 CDP 地址，不另开浏览器。
3. 将已确认的本机服务地址记为 `BASE`（不带末尾斜杠）。在未启用认证的隔离测试环境中，调用 `page_goto(profile_id=ID, url=BASE + "/self-check")`。启用认证时应通过受信任的已认证客户端访问，不要把凭据拼进 URL。
4. 调用 `page_snapshot(profile_id=ID)`，记录特征和兼容项的通过数。该页不请求第三方资源；报告反映当前窗口，`profile_id` 查询参数只显示标签。报告中包含环境细节，分享前先脱敏。
5. 其他获准的页面任务也先获取快照。`page_click`、`page_type` 只能使用当前快照的 `ref`；跳转、切换标签或 DOM 更新后重新获取。遇到登录、验证码或授权提示应交由操作人处理。
6. 在清理阶段用 `browser_stop(profile_id=ID)` 关闭本次启动的窗口，再查运行列表。不要强杀进程或使用全局停止来清理单个任务。

## 3. MCP 工具索引（39 个）

配置后通过客户端的工具列表查看实际参数及返回结构。`fpbrowser://guide` 为操作指南资源，不计入工具数。

| 分类 | 工具 |
|---|---|
| 环境（8） | `profile_create`、`profile_list`、`profile_update`、`profile_delete`、`profile_explain`、`profile_batch_create`、`profile_new_fingerprint`、`profile_clear_cache` |
| 进程（4） | `browser_start`、`browser_stop`、`browser_list_running`、`browser_stop_all` |
| 页面（10） | `page_goto`、`page_snapshot`、`page_click`、`page_type`、`page_scroll`、`page_press_key`、`page_eval`、`page_screenshot`、`page_cookies`、`page_tabs` |
| Clash（5） | `clash_add_subscription`、`clash_list_subscriptions`、`clash_refresh_subscription`、`clash_list_nodes`、`clash_test_nodes` |
| 组织（3） | `group_manage`、`proxy_pool_manage`、`recycle_bin_manage` |
| v2 资产与网络（5） | `extension_list`、`extension_import`、`bookmark_apply`、`totp_generate`、`proxy_batch_check` |
| v2 自动化与审计（4） | `window_sync_control`、`window_layout_arrange`、`rpa_workflow_manage`、`audit_log_list` |

通过守护进程执行敏感页面操作需要认证。不要把 Cookie、TOTP、页面隐私信息或订阅内容返回到聊天中。批量删除、清空回收站、覆盖数据和启用周期任务必须先确认目标及影响。

## 4. 从控制台定位本机 API

控制台有 10 个业务模块，另设回收站。先查 `GET /openapi.json`，核对当前实例支持的路由、方法与字段。下表路径相对于已确认的本机服务。除明确标识为 BitBrowser 的路由外，均为原生接口。

| 模块 | 接口与操作边界 |
|---|---|
| 窗口管理 | `GET /profiles`，`POST /profiles/{id}/start`、`/stop`、`/action`；CDP 网关 `/cdp/{id}` |
| 分组管理 | `GET /groups`；跨组变更前核对环境 ID |
| 代理池与动态 IP | `GET /proxies`；只记录必要的状态和数量，不输出连接串 |
| Clash 路由中心 | `GET /clash/status`；Mihomo 按环境使用独立本机监听，不改系统代理 |
| 扩展中心 | `GET /extensions`、`POST /extensions/import`；支持原生 CRX3 解包，清单公钥用于固定 Extension ID。只导入可信来源 |
| 书签与凭据 | `GET /bookmarks`、`POST /bookmarks/apply`；离线编码包含 Chromium 校验和，目标环境必须停止。内置 TOTP 依赖正确的系统时间 |
| 窗口同步与排列 | `GET /sync/status`、`GET /window-layout/monitors`、`POST /window-layout/arrange`。跨 DPI 主从同步按视口换算；Windows 全局热键 `Alt+Shift+S` 暂停/恢复，结束用 `POST /sync/stop`。多屏可指定屏幕、网格、起点、单元尺寸和间距 |
| RPA 与计划任务 | `GET /rpa/workflows`、`GET /rpa/runs`；先单次试跑，核对目标和并发，再按需设定间隔或每日调度。服务退出后不会继续调度 |
| AI & Local API | `GET /system/info`、`GET /compat/bitbrowser/status`。BitBrowser `:54345` 兼容监听默认关闭，启用后共享同一服务；已覆盖的 `POST /browser/list`、`/browser/detail` 等 Local API 支持零改代码接入 |
| 系统与多内核 | `GET /settings`、`GET /audit-logs`、`GET /kernels`。`POST /kernels/install` 返回 202 表示已受理，流式下载期间轮询 `GET /kernels/install-progress` 的字节数、速度和百分比，直到 `done` 或 `error`；409 时先查已有任务 |
| 回收站（独立） | `GET /recycle-bin`；确认是软删除才尝试恢复 |

## 5. AI 任务台：从预览到人工确认

- **AI 任务编排**：测试模型连接后，先生成工作流并检查步骤。使用实时快照会把页面信息交给模型，先排除登录表单和敏感内容。把计划载入录制台不会立即执行。静默窗口可通过实时画面墙查看；遇到登录或验证提示请切回前台。
- **环境与网络**：核对代理池中的住宅、机房或未知分类时，另查连通状态。Mihomo 多端口路由只应用于指定环境，不改变系统代理。批量创建环境只生成本地配置，不负责第三方站点注册。
- **本地 API 与 MCP**：配置示例可能包含本机路径。只在本机客户端使用，不要原样提交。调试窗口沿用正在运行的环境，操作前核对环境名称。

### AI 电商与获客矩阵（需要配套服务）

切换到该页才请求电商数据。若服务未安装对应路由，先核对版本，不要把“数据不可用”当作零条记录。电商接口属于 REST 扩展，不增加上面的 39 个 MCP 工具。

| 操作 | 请求与结果 |
|---|---|
| 查看概览 | `GET /commerce/overview` 返回整体计数和达到每日上限的环境数。`GET /commerce/personas` 提供话术角色。筛选列表不会改变全局计数 |
| 采集授权页面 | 在表格中勾选一个环境或明确指定单个环境，填写商品或自营账号咨询页。确认后调用 `POST /commerce/collect`。核对新增、更新、受限和已达上限的数量；不要自动重试受限记录 |
| 筛选与跟进 | `GET /commerce/items` 按类型、意向、状态和关键词分页。点击“AI 生成话术”会请求 `POST /commerce/items/{id}/generate-outreach`；核对模型的数据处理范围后再确认。编辑后点击“保存草稿”。保存、标记已跟进与归档均调用 `PATCH /commerce/items/{id}`，不会发送消息 |
| 导出与清理 | `GET /commerce/items/export` 导出类型和意向匹配的所有页，不支持状态与关键词筛选。导出前核对范围，按文本导入表格，避免执行不可信单元格公式。清理调用 `POST /commerce/items/batch-delete`，仅删除已归档记录，但作用于**全部归档**，不受筛选限制 |

## 6. 数据与排错

- **保存与运行是两种状态**：`data/fpbrowser.db` 使用 SQLite WAL；`data/profiles/` 存储各环境浏览器数据。数据库里的环境记录不能证明进程仍在运行。旧 JSON 成功迁移后保留备份。
- **保护范围**：Windows 的 Win32 DPAPI 保护指定凭据字段，不保护整份数据库或导出包。其他平台的 `plain:` 仅是编码。切换操作系统用户前另做恢复验证。
- **便携迁移**：Cookie、CSV、JSON、ZIP 只用于授权数据迁移。仅迁移设置优先用 `python -m fpbrowser profile export profiles.json`，在隔离工作目录核对导入结果。ZIP 可能包含浏览器存储，不能把部分字段的密码保护视为全包加密。
- **失败处理**：401 先查认证，端口不一致先查当前桌面实例。写请求超时先读回状态，不要盲目重试。启动失败查看 `data/logs/fpbrowser.log` 或 Windows 弹窗给出的临时日志位置。

## 7. 五道验证门禁

从仓库根目录运行 `python -m pytest tests/unit -q`，然后依次运行 `python tests/verify_e2e.py`（15/15）、`python tests/verify_clash.py`（8/8）、`python tests/verify_console.py`（8/8）。第五道是 `python scripts/build_desktop.py --skip-build --print-cmd` 的离线打包预检。Windows 发布前再实际构建，核对 `RT_VERSION` 属性和 `FPBrowser.exe --version`、`-V`。记录实测结果并检查测试临时文件是否清理。
