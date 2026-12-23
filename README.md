<div align="center">

<h1><img src="https://raw.githubusercontent.com/OMSociety/maibot_plugin_schedule_assistant/main/logo.png" width="192" alt="ScheduleAssistant Logo"><br>Schedule Assistant 日程提醒助手</h1>

**贴心日程管家** —— 早安播报 · 日程智能提醒 · 习惯提醒 · Apple 日历同步 · Notion 待办

[![Version](https://img.shields.io/github/v/tag/OMSociety/maibot_plugin_schedule_assistant?label=version&color=blue)](https://github.com/OMSociety/maibot_plugin_schedule_assistant/releases)
[![MaiBot](https://img.shields.io/badge/MaiBot-1.5.0%E2%80%931.5.99-green.svg)](https://github.com/Mai-with-u/MaiBot)
[![License](https://img.shields.io/badge/license-MIT--NA-orange.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/OMSociety/maibot_plugin_schedule_assistant)](https://github.com/OMSociety/maibot_plugin_schedule_assistant/stargazers)
[![Issues](https://img.shields.io/github/issues/OMSociety/maibot_plugin_schedule_assistant)](https://github.com/OMSociety/maibot_plugin_schedule_assistant/issues)

[功能概览](#功能概览) • [快速开始](#快速开始) • [配置项说明](#配置项说明) • [LLM 可调用工具](#llm-可调用工具) • [更新日志](CHANGELOG.md)

</div>

## 功能概览

- **早安播报**：汇总天气、未来 24 小时的日程和 Notion 待办。
- **日程管理**：用自然语言创建、查询、修改或删除日程，可同步 Apple 日历。
- **习惯提醒**：按设定时间提醒喝水、洗澡和睡觉。
- **Notion**：查询待办、创建页面、更新属性或归档页面。

> **提示**：麦麦会根据对话决定是否开口，提醒不保证准时送达。重要事项请同时设置闹钟。

---

## 快速开始

### 第一步：安装

MaiBot WebUI → 插件市场 → 搜索 `schedule_assistant`

### 第二步：配置

1. **基础设置**：填写 `user_ids`（接收提醒的用户列表）与时区
2. **日程提醒**：开启 `enable_schedule_reminder`，设提前量（填 `0` 即到点提醒）
3. **习惯提醒**：默认开启，可调时间
4. **（可选）外部服务**：心知天气 Key、Notion 个人访问令牌与数据库列表、Apple 日历

`user_ids` 每项填 `平台:用户ID`，例如 `qq:123456`。接收提醒的账号需要先与麦麦私聊。时区用 `Asia/Shanghai` 这类 IANA 名称。

使用 Notion 时，在 [Notion 开发者页面](https://www.notion.so/developers) 创建具有 Notion API 权限的令牌，授权目标数据库。将令牌填入 `notion_token`，在 `notion_databases` 中每行填写一个 `名称:库ID`。

### 第三步：使用

- 发「帮我记一个日程：周五下午3点开组会」 → 自动创建
- 发「我最近有什么安排」 → 列出日程
- 到点由 Maisaka 自然提醒

---

## 配置项说明

### 基础设置

| 配置项 | 类型 | 默认值 | 说明 |
|:------|:-----|:-------|:-----|
| `user_ids` | list | `[]` | 接收提醒的用户（每项 `platform:裸ID`，如 `qq:123456`） |
| `timezone` | string | `Asia/Shanghai` | IANA 时区名，日程与 Apple 日历读写统一使用 |

### 日程提醒

| 配置项 | 类型 | 默认值 | 说明 |
|:------|:-----|:-------|:-----|
| `enable_schedule_reminder` | bool | `false` | 开启日程与 Apple 日历事件的提前提醒 |
| `schedule_reminder_minutes` | int | `10` | 日程开始前多少分钟提醒，`0` 表示到点提醒；全天日程不提醒 |
| `schedule_reminder_check_interval` | int | `5` | 日程检查间隔（分钟，最小 2） |

### 习惯提醒

| 配置项 | 类型 | 默认值 | 说明 |
|:------|:-----|:-------|:-----|
| `enable_morning_report` | bool | `true` | 早安播报开关 |
| `morning_report_time` | string | `09:00` | 早安时间 |
| `enable_bath_reminder` | bool | `true` | 洗澡提醒 |
| `bath_time` | string | `22:00` | 洗澡时间 |
| `enable_sleep_reminder` | bool | `true` | 睡觉提醒 |
| `sleep_time` | string | `23:00` | 睡觉时间 |
| `enable_water_reminder` | bool | `true` | 喝水提醒 |
| `water_interval` | int | `90` | 喝水间隔（分钟） |
| `water_start_time` / `water_end_time` | string | `09:30`/`21:30` | 喝水时段 |

### 日历同步

| 配置项 | 类型 | 默认值 | 说明 |
|:------|:-----|:-------|:-----|
| `enable_apple_calendar_sync` | bool | `false` | Apple 日历双向同步 |
| `apple_calendar_sync_interval` | int | `30` | 同步间隔（分钟） |
| `apple_username` / `apple_app_password` / `apple_calendar_id` | string | `""` | Apple ID / App 专用密码 / 日历 ID |
| `webcal_urls` | list | `[]` | WebCal 共享链接 |

同步范围为昨天至未来 7 天。需要双向同步时，填写 Apple ID 和 [App 专用密码](https://appleid.apple.com)；仅订阅公开日历时，填写 `webcal_urls` 即可，订阅内容只读。

### 外部服务

| 配置项 | 类型 | 默认值 | 说明 |
|:------|:-----|:-------|:-----|
| `notion_token` | string | `""` | Notion 个人访问令牌（Notion 功能必需） |
| `notion_databases` | list | `[]` | 要读写的数据库，每行 `名称:库ID`，如 `["事务:xxx", "阅读:yyy"]` |
| `notion_ignored_statuses` | list | `["已完成", "已搁置"]` | 播报跳过的状态选项名；留空则只按状态分组过滤 |
| `notion_due_horizon_days` | int | `7` | 播报截止日窗口（天），含已逾期；`0` 表示不限 |
| `notion_max_todos` | int | `5` | 早安播报最多列出的待办条数 |
| `weather_api_key` / `weather_city` | string | `""`/`北京` | 心知天气 |

### 提示词模板

留空使用内置提示词。自定义时，用下表的占位符插入日期、天气或日程等信息。

| 配置项 | 占位符 |
|:------|:-------|
| `prompt_morning` | `{date} {weekday} {weather_current} {weather_forecast} {agenda} {notion_todos}` |
| `prompt_bath` / `prompt_sleep` | `{current_time}` |
| `prompt_water` | `{current_time}` |
| `prompt_schedule` | `{item_title} {time_label} {ahead_label} {item_context}` |

---

## 数据安全与隐私

本地日程按平台和用户隔离。无法识别调用者时，日程和 Notion 工具均不可用。只有 `user_ids` 中的用户能使用 Notion 工具，访问的是同一组数据库；开启 Apple 日历同步后，名单内的用户也会共享同步的日历事件。

- **WebCal**：只使用可信的公网订阅地址。插件不会预先核对域名解析到的 IP，需要限制内网访问时请在防火墙或代理上设置出站规则。
- **Notion**：令牌仅发往 Notion 官方 API。清空 `notion_token` 可停用功能；彻底取消授权需在 Notion 撤销令牌。
- **本地数据**：日程与提醒进度保存在 `data/plugins/omsociety.schedule-assistant/schedule_data.json`。

## LLM 可调用工具

| 工具 | 说明 | 关键参数 |
|:-----|:-----|:---------|
| `create_schedule` | 创建日程（单点 / 区间 / 全天） | title / start / end / all_day / description |
| `delete_schedule` | 删除日程 | schedule_id / title_keyword |
| `list_schedules` | 查看未来几天的日程 | days（缺省 7） |
| `update_schedule` | 修改日程（单点 / 区间 / 全天） | schedule_id / title / start / end / all_day |
| `notion_list_databases` | 列出已配置的 Notion 库与属性结构 | with_schema / query |
| `notion_query_database` | 按过滤与排序查询页面 | database / filter / sorts / limit |
| `notion_recent_todos` | 列出最近的待办 | database / limit / include_completed |
| `notion_create_page` | 在数据库里新建页面 | database / properties |
| `notion_update_page` | 修改属性或归档、恢复页面 | page_id / properties / archive |

可以直接说「明天上午 9 点到 11 点开组会，提醒我带电脑」或「在 Notion 的事务库里记一条待办，周五交开题报告」。

## 支持

如果这个插件对你有帮助，欢迎点亮 Star，有问题和建议请提交 [Issue](https://github.com/OMSociety/maibot_plugin_schedule_assistant/issues) 或 [Pull Request](https://github.com/OMSociety/maibot_plugin_schedule_assistant/pulls)。

## 许可证与致谢

本项目由 [OMSociety](https://github.com/OMSociety) 维护，采用 [MIT-NA](LICENSE) 许可。第三方内容按各自许可使用。详见[来源与致谢](NOTICE.md)。
