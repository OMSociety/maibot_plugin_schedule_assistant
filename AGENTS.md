# AGENTS.md

本文件写给在此仓库工作的 Agent。只写工具管不住、但可判定的约定；不描述状态，不列变更历史。

## 项目定位

MaiBot 插件，提供早安播报、习惯提醒、日程提醒与 LLM 日程管理，可同步 Apple 日历与 Notion 待办，并通过 LLM 工具读写 Notion 数据库。推送全部经 Maisaka 主动发起。
Python 3.10+；宿主 MaiBot 与 `maibot-plugin-sdk` 的版本范围以 `_manifest.json` 中的 `host_application`、`sdk` 为准。与 AstrBot 同构插件 `astrbot_plugin_schedule_assistant` 同业务、同外部客户端。

## 目录职责

- `plugin.py`：配置模型（五个配置节 + 基础设置）、生命周期、定时任务注册、九个 `@Tool` 的声明与转发。业务逻辑不在本文件。
- `engine.py`：APScheduler 薄层，只负责把 handler 挂到触发器上。
- `reminders/morning.py`：早安数据组装；`reminders/schedule.py`：日程提醒文本。
- `notices.py`：推送文本组装；`prompts.py`：五类内置提示词与 `render()`。
- `tools/schedule_tools.py`：4 个日程工具，纯函数；`tools/notion_tools.py`：5 个 Notion 数据库工具，纯函数。
- `targets.py`：目标解析与 `trigger_proactive`；`services/weather.py`：天气。
- `schedule_store.py`：唯一的持久化层；`constants.py`：存储键、默认时间、日志前缀。
- `notion_props.py`、`notion_client.py`、`ical.py`、`caldav_client.py`、`apple_calendar.py`：外部服务与协议层，与 AstrBot 仓逐字节一致（见「跨仓同步」）。
- `tests/`：pytest 测试；`tests/conftest.py` 注册包路径与依赖替身。

## 架构边界

- 推送只经 `self._push()` → `targets.trigger_proactive`，metadata 固定 `{"source": "schedule_assistant", "kind": <kind>}`。不得直接调用宿主发送接口。
- `@Tool` 方法只取业务参数并转发宿主上下文。`tools/` 中的函数先核验调用者，Notion 工具还要核对 `basic.user_ids` 名单，通过后再 `await plugin._ensure_services()`；拒绝时直接返回中文提示，不访问存储或客户端。
- 九个工具统一由 `targets.tool_target` 读取宿主注入的顶层 `platform`、`user_id`，不向模型声明身份参数。缺任一项即拒绝，不从群号、消息或推送名单推断。日程只操作调用者的 `platform:裸ID` 键。
- 定时任务只在 `_register_tasks()` 注册。任务名用 snake_case 名词（`morning_briefing`、`bath_reminder`、`sleep_reminder`、`water_reminder`、`schedule_reminder_scan`、`apple_calendar_sync`）；周期任务一律 `max_instances=1`、`coalesce=True`。
- 持久化只经 `schedule_store.py`，键固定 `schedules_<platform:bare>`，不得新增其他键。
- 时区只取 `basic.timezone`（`_resolve_timezone`，无法识别时回退并告警）；业务代码不硬编码时区名。
- 外部客户端在 `_ensure_services()` 里按需构造，锁保护、可重入；未配置的服务不构造，插件照常启动。
- 日志统一带 `constants.LOG_PREFIX`。

## 跨仓同步

- 以下五个文件与 AstrBot 仓 `astrbot_plugin_schedule_assistant` 逐字节一致：`notion_props.py`、`notion_client.py`、`ical.py`、`caldav_client.py`、`apple_calendar.py`。改任一侧必须在另一侧同步同一份内容并核对哈希（`Get-FileHash` 或 `sha256sum`），不写平台差异分支、不加条件导入。
- AstrBot 仓是这五个文件的源：本仓只承接它的定稿内容，两侧不一致时先回 AstrBot 仓核对，不在本仓另定版本。
- 共享文件只用标准库与 `aiohttp`、`python-dateutil` 这类通用依赖，不 import `maibot_sdk` 或宿主 `astrbot`；日志记录器由调用方注入，不 import `logging`，未注入时静默跳过。
- `schedule_store.py` 是例外：本仓把数据写在 `data_dir/schedule_data.json`，AstrBot 仓走宿主 KV。只同步数据结构与同步算法，不同步后端。
- 两仓插件版本同号发布。日常功能改动不碰版本号，发版由明确指令触发。

## 配置与 i18n

- 新增配置字段必须在同一个 `Field(...)` 里同时给出：中文 `description`、`json_schema_extra` 的 `label` 与 `hint`、`json_schema_extra["i18n"]` 内联字典（没有独立 i18n 目录）下的 `en-US` 与 `ja-JP`。中文缺 `hint` 时测试用 `description` 兜底，但新字段一律两者都给。
- `tests/test_config_i18n.py` 强制三语覆盖、标识符 token 保留、日文含假名、数字集合与中文一致、`ja-JP` 与中文不得整段相同——改文案后必须跑它。它找 SDK 的顺序是：已安装 → `MAIBOT_SDK_PATH` → 相邻目录 `_tmp_i18n_schedule/sdk`；都找不到就整文件跳过。
- 新增配置节要给 `__ui_label__` 与 `__ui_i18n__`（`en-US`、`ja-JP` 的 `title`/`description`）。
- 配置字段增删或默认值变更时提升 `PluginBaseConfig.config_version`（次版本号 +1）；只改文案不动它。
- 新增配置项同时改 `README.md` 的配置表与「快速配置模板」段，否则文档与面板对不上。
- 改 `_manifest.json` 时保持 `capabilities` 与实际调用一致：`chat.get_stream_by_user_id` 对应 `targets.get_user_stream`，`maisaka.proactive.trigger` 对应 `targets.trigger_proactive`。

## 验证

先装测试依赖（`pip install -r requirements-dev.txt`），再依次跑：

```bash
python -m ruff format .
python -m ruff check .
python -m pytest tests -q
```

- `maibot_sdk` 由宿主提供。SDK 缺失时 `tests/test_config_i18n.py` 整文件跳过，其余测试照跑，此时 i18n 校验等于没做。
- `tests/conftest.py` 只在真依赖缺失时给 `aiohttp`、`apscheduler` 装最小替身，并把 pytest 临时目录放到仓库内 `.pytest_tmp`。这两处都不提交。
- 新增行为至少配一条用例；能并进现有测试文件的，不新建文件。
- 涉及配置结构、生命周期或调度的改动，另在宿主实例重载插件后确认：日志无异常、`_register_tasks` 注册的任务齐全、目标会话能收到推送。

## 提交与发版

- 提交前缀：`feat`、`fix`、`docs`、`test`、`chore`、`style`；破坏性变更加 `!`（如 `feat!:`）。
- 发版顺序：commit → 注释 tag `v<x.y.z>` → `git push origin main <tag>` → `gh release create`，Release 正文与该版本 CHANGELOG 条目的中英两段逐字镜像。
- 提交前逐条看 `git status --short`，不用 `git add -A` 一把梭：`config.toml` 含明文密钥，`data/` 含个人日程数据。

## 禁止

- 不引入 `requests`：全仓异步 HTTP 走 `aiohttp`，混入同步库会卡住事件循环。
- 不改推送路径：推送必须经 Maisaka 的 proactive 通道，直发会绕过会话人格与历史。
- 不新增 persona、昵称、Markdown 相关配置：推送为纯文本，与 AstrBot 仓保持一致。
- 不修改 `_manifest.json` 的 `version`、不打 tag、不发 Release：发版需明确指令。
- 不把用户配置、密钥或运行时数据写入仓库：`config.toml` 与 `data/` 含明文密钥与个人数据。
- 不引入 Maton 或其他 Notion 网关，不为旧配置项名保留兼容分支：Notion 走官方 API。
