<div align="center">

<h1><img src="https://raw.githubusercontent.com/OMSociety/maibot_plugin_schedule_assistant/main/logo.png" width="192" alt="ScheduleAssistant Logo"><br>Schedule Assistant 日程提醒助手</h1>

**贴心日程管家** —— 早安播报 · 日程智能提醒 · 习惯提醒 · Apple 日历同步 · Notion 待办

[![Version](https://img.shields.io/github/v/tag/OMSociety/maibot_plugin_schedule_assistant?label=version&color=blue)](https://github.com/OMSociety/maibot_plugin_schedule_assistant/releases)
[![MaiBot](https://img.shields.io/badge/MaiBot-%E2%89%A51.4.9-green.svg)](https://github.com/Mai-with-u/MaiBot)
[![License](https://img.shields.io/badge/license-AGPL--3.0-orange.svg)](LICENSE)
[![Stars](https://img.shields.io/github/stars/OMSociety/maibot_plugin_schedule_assistant)](https://github.com/OMSociety/maibot_plugin_schedule_assistant/stargazers)
[![Issues](https://img.shields.io/github/issues/OMSociety/maibot_plugin_schedule_assistant)](https://github.com/OMSociety/maibot_plugin_schedule_assistant/issues)

[功能概览](#功能概览) • [快速开始](#快速开始) • [配置项说明](#配置项说明) • [LLM 可调用工具](#llm-可调用工具) • [更新日志](CHANGELOG.md)

</div>

> 由 AstrBot 插件 [OMSociety/astrbot_plugin_schedule_assistant](https://github.com/OMSociety/astrbot_plugin_schedule_assistant) 迁移而来

---

## 功能概览

### 推送一律交给 Maisaka

早安、洗澡、睡觉、喝水、日程提醒都不会由插件直接发送消息，而是调用 `ctx.maisaka.proactive.trigger()`，把意图写进会话的回复生命周期，由 Maisaka 结合当前聊天关系、记忆与人格决定是否开口、怎么说。插件不拦截、不补发。

这意味着：**到点不等于一定收到**。Maisaka 可能选择不打扰；插件只负责把「该提醒什么」准确交给它。

### 早安播报

每天 `morning_report_time` 组装日期、天气、未来 24 小时的本地与 Apple 日程、Notion 待办，渲染成 intent 交给 Maisaka。数据缺失时跳过对应部分，不编造。

### 日程提醒

日程临近时（提前 `schedule_reminder_minutes` 分钟）扫描到期条目，把标题、时间、剩余时间与备注交给 Maisaka；同一轮多个到期日程合并为一次请求。触发成功后写入防重标记，不会同一日程重复轰炸。把 `schedule_reminder_minutes` 设为 `0` 即到点提醒：从开始时刻起，一个扫描间隔内扫到就发，文案统一说「即将开始」；全天日程不提醒。

本地日程与 Apple 日历事件都在提醒范围内；Apple 事件还需开启 `enable_apple_calendar_sync` 并配好日历。每轮扫描前先同步一次 Apple 日历，手机上新增或改期的事件也能赶上提醒。

### 习惯提醒

洗澡 / 睡觉 / 喝水到点后交给 Maisaka 决定怎么说；喝水在 `water_start_time`–`water_end_time` 之间按 `water_interval` 提醒。

### 日程管理（LLM 工具）

直接说「明天9点开会」/「明天9点到11点开组会」/「后天全天团建」/「删掉后天的组会」，bot 自动调工具。时间支持单点、区间、全天三种形态。

### Notion 待办与数据库工具

早安播报逐库取未完成条目，默认跳过「已完成」「已搁置」，只保留截止日落在今后 N 天内或未填截止日的条目，按截止日升序取前 N 条；状态、标题、日期三类属性按属性类型与常见命名自动定位，不要求固定的属性名。拉取失败与确无待办分开呈现（分别为「获取失败」与「暂无」）；未配置 Notion 时播报里不出现待办部分。

五个数据库工具让 bot 能看库结构、按条件查询、列出最近待办、新建页面、修改属性与归档页面。写入覆盖文本、数字、单选、多选、状态、日期、勾选、链接、邮箱、电话、人员、文件与关联；公式、汇总、创建时间等由 Notion 维护的只读属性会被拒绝并说明原因。

---

## 快速开始

### 第一步：安装

MaiBot WebUI → 插件市场 → 搜索 `schedule_assistant`

### 第二步：配置

1. **基础设置**：填写 `user_ids`（接收提醒的用户列表）与时区
2. **日程提醒**：开启 `enable_schedule_reminder`，设提前量（填 `0` 即到点提醒）
3. **习惯提醒**：默认开启，可调时间
4. **（可选）外部服务**：心知天气 Key、Notion 个人访问令牌与数据库列表、Apple 日历

> **`user_ids` 填什么**：每项填 `platform:裸ID`，和全局 `operator`/`permission` 同一种格式（如 `qq:123456`）。`qq`=NapCat（QQ 协议）；接其它适配器填它上报的平台名。自包含、可混平台。推送按这里的账号查私聊流，因此每个收提醒的账号都要先私聊过 bot，群聊不接收主动推送。

> **时区**：`timezone` 填 IANA 时区名（如 `Asia/Shanghai`）。日程时间、调度、Apple 日历读写都按它解释；填了非法值会告警并回退 `Asia/Shanghai`。

> **配置 Notion**：在 [notion.so/developers](https://www.notion.so/developers) 新建个人访问令牌，功能勾选 **Notion API**，复制令牌（以 `ntn_` 开头）填进 `notion_token`，再在 `notion_databases` 里逐行写要读写的库（`名称:库ID`，名称可省略，库 ID 是数据库链接里那段 32 位十六进制字符）。工具与早安待办都依赖令牌与这份库列表；接口返回 403 表示令牌看不到该库，把库连接给这个集成后再试。开发者工具是空页时先在 **设置 → 开发者** 启用开发者功能。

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
| `schedule_reminder_check_interval` | int | `5` | 扫描间隔（分钟，最小 2；也是提醒最多迟到多久，到点提醒时开始后这段时间内仍会补提醒） |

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

同步只读窗口内的时段（前 1 天到后 7 天），每轮每个日历一次请求；周期事件按规则展开成一次次发生；日历里已经过去的事件在同步时清掉，本地只留窗口内的与未来未过期的；订阅源只读，本地改动不回写订阅地址。事件的来源日历会被记住，改期与删除回到原日历。

> **提示**：两种接法任选：填 `apple_username` + `apple_app_password`（iCloud CalDAV，可读、可写、可删；App 专用密码在 [appleid.apple.com](https://appleid.apple.com) → 安全性 → App 专用密码 生成），或只填 `webcal_urls` 订阅公开日历（只读）。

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

非空的模板会**整段接管**该类推送的 intent（插件不再追加任何约束）；留空使用内置模板。

| 配置项 | 占位符 |
|:------|:-------|
| `prompt_morning` | `{date} {weekday} {weather_current} {weather_forecast} {agenda} {notion_todos}` |
| `prompt_bath` / `prompt_sleep` | `{current_time}` |
| `prompt_water` | `{current_time}` |
| `prompt_schedule` | `{item_title} {time_label} {ahead_label} {item_context}` |

---

## 数据安全与隐私

### WebCal 订阅地址安全（防 SSRF）

> **提示**：`webcal_urls` 只接受**公网**的 `http://` 或 `https://` 订阅地址（`webcal://` 自动转 `https://`）。插件会拒绝 `localhost`、内网（如 `192.168.x` / `10.x`）、链路本地、云元数据（`169.254.169.254`）等地址（防 SSRF）。请勿填写内网或本机地址。
>
> **注意**：安全边界：对**域名**仅做主机名黑名单校验，**请求前不解析 DNS**，因此理论上仍存在 DNS rebinding（域名在校验通过后被解析到内网地址）的残余风险；对 **IP 字面量**则会完整校验私网 / 环回 / 链路本地 / 保留段。若部署环境对安全要求较高，建议在网络层（防火墙 / 出站代理白名单）再挡一道。

### Notion 数据只发往官方 API

Notion 相关请求全部直连 `https://api.notion.com/v1`，请求头带 `Notion-Version: 2026-03-11`，令牌不会发往任何第三方网关。

- 插件只读写 `notion_databases` 里列出的库；
- 参数错误以中文提示返回给模型，密钥与环境细节不会出现在回复里；
- 停用 Notion 功能把 `notion_token` 清空即可，令牌本身可在 Notion 的令牌列表里撤销。

### 数据存储位置

日程与提醒进度保存在本地 JSON：MaiBot 插件数据目录 `data/plugins/omsociety.schedule-assistant/schedule_data.json`。备份与迁移拷贝这个文件即可。

## LLM 可调用工具

| 工具 | 说明 | 关键参数 |
|:-----|:-----|:---------|
| `create_schedule` | 创建日程（单点 / 区间 / 全天） | title / start / end / all_day / description |
| `delete_schedule` | 删除日程 | schedule_id / title_keyword |
| `list_schedules` | 查看未来几天的日程 | days（缺省 7） |
| `update_schedule` | 修改日程（单点 / 区间 / 全天） | schedule_id / title / start / end / all_day |
| `notion_list_databases` | 列出已配置的 Notion 库与属性结构 | with_schema / query |
| `notion_query_database` | 按过滤与排序查询页面 | database / filter / sorts / limit |
| `notion_recent_todos` | 列出最近的待办，默认跳过已完成与已搁置、按截止日升序；`include_completed` 改为按最近修改倒序列出 | database / limit / include_completed |
| `notion_create_page` | 在数据库里新建页面 | database / properties |
| `notion_update_page` | 修改属性或归档、恢复页面 | page_id / properties / archive |

> **时间写法**：`start` / `end` 使用 ISO 8601 本地时间（`2026-11-16T09:00`）；全天日程只填日期（`2026-11-16`）并把 `all_day` 设为 `true`。过去的开始时间会被拒绝；中文口语由模型换算成 ISO 后再调用工具。

> **Notion 写法**：`properties` 是属性名到值的对象，标题属性必填。文本给字符串，数字给数字，单选与状态给选项名，多选给「作业、论文」这样的字符串或数组，日期给 `2026-03-11`、`2026-03-11 09:00` 或 `2026-03-11 ~ 2026-03-15`，勾选给 `true` 或 `false`；属性名不确定时先让 bot 看一下库结构。`filter` 形如 `{"property": "进度", "equals": "未开始"}`，多条件用 `{"and": [...]}` 或 `{"or": [...]}`。

```
用户: 帮我记一个日程，明天下午3点开组会，记得带电脑
-> create_schedule(title="组会", start="2026-09-02T15:00", description="记得带电脑")
    ✅ 已创建日程「组会」，时间：09-02 15:00

用户: 明天9点到11点开组会
-> create_schedule(title="组会", start="2026-09-02T09:00", end="2026-09-02T11:00")
    ✅ 已创建日程「组会」，时间：09-02 09:00-11:00

用户: 后天全天团建
-> create_schedule(title="团建", start="2026-09-03", all_day=true)
    ✅ 已创建日程「团建」，时间：09-03 全天

用户: 我下周有什么安排
-> list_schedules(days=7)
    📋 最近 7 天的日程：
    ━━━ 09-01 周一 ━━━
      ⏰ 14:30 │ 学术英语

用户: 看看最近有什么待办
-> notion_recent_todos(limit=5)
   最近 5 条待办（按截止日升序）：
   1. 交开题报告（2026-09-12 | 未开始 | 事务，id=...）

用户: 记一条待办，周五交开题报告
-> notion_create_page(database="事务", properties={"内容": "交开题报告", "截止日": "2026-09-12"})
    ✅ 已在「事务」新建页面：交开题报告
```

---

## 支持与致谢

如果这个插件对你有帮助，欢迎点亮 Star，有问题和建议请提交 [Issue](https://github.com/OMSociety/maibot_plugin_schedule_assistant/issues) 或 [Pull Request](https://github.com/OMSociety/maibot_plugin_schedule_assistant/pulls)。

- [MaiBot](https://github.com/Mai-with-u/MaiBot) 开源聊天机器人框架
- [AstrBot](https://github.com/AstrBotDevs/AstrBot) 上游 AstrBot 插件框架

## 许可证与作者

本项目采用 **AGPL-3.0** 开源协议。

[@OMSociety](https://github.com/OMSociety)
