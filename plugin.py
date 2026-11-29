"""MaiBot Plugin: ScheduleAssistant — 日程提醒助手

从 AstrBot 插件 astrbot_plugin_schedule_assistant 迁移（AGPL-3.0）。

功能分工：
- 全部主动推送（早安、洗澡、睡觉、喝水、日程提醒）都交给 Maisaka：
  ctx.maisaka.proactive.trigger 注入 intent，由麦麦决定是否开口与如何表达
- 日程 CRUD：4 个 @Tool（支持单时间点 / 时间区间 / 全天）
- Apple 日历双向同步 / Notion 待办 / 天气：外部服务复用

实现要点：
- 推送：配置 user_ids（platform:裸 ID）→ ctx.chat 查聊天流 → Maisaka
- 存储：ctx.paths.data_dir/schedule_data.json
- 定时：APScheduler（on_load 启动 / on_unload 关闭）
- 时区：basic.timezone（IANA），调度与 Apple 读写统一使用
"""

import asyncio
from datetime import datetime
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from maibot_sdk import Field, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import ToolParameterInfo, ToolParamType

from . import prompts, targets
from .apple_calendar import AppleCalendar
from .constants import (
    DEFAULT_BATH_TIME,
    DEFAULT_SLEEP_TIME,
    DEFAULT_WATER_END,
    DEFAULT_WATER_INTERVAL,
    DEFAULT_WATER_START,
    LOG_PREFIX,
)
from .engine import TimedMessageEngine
from .notion_client import NotionClient
from .reminders.morning import MorningBriefing
from .reminders.schedule import (
    collect_due_schedule_items,
    mark_items_triggered,
)
from .schedule_store import ScheduleStore
from .services.weather import WeatherService
from .tools.notion_tools import (
    create_page as notion_create_page,
    list_databases as notion_list_databases,
    query_database as notion_query_database,
    recent_todos as notion_recent_todos,
    update_page as notion_update_page,
)
from .tools.schedule_tools import (
    create_schedule,
    delete_schedule,
    list_schedules,
    update_schedule,
)


def parse_notion_databases(entries: Any) -> list[tuple[str, str]]:
    """把 ``名称:数据库ID`` 解析成 ``[(名称, ID)]``。

    名称可省略（此时为空串，展示时用 Notion 里的库标题）；重复 ID 只保留首次
    出现的一项。数据库 ID 本身不含冒号，冒号右侧为空时按纯 ID 处理。
    """
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in entries or ():
        text = str(entry).strip().replace("：", ":")
        if not text:
            continue
        label = ""
        value = text
        if ":" in text:
            head, _, tail = text.partition(":")
            if tail.strip():
                label, value = head.strip(), tail.strip()
            else:
                value = head.strip()
        value = value.strip()
        key = value.replace("-", "").lower()
        if not value or key in seen:
            continue
        seen.add(key)
        result.append((label, value))
    return result


# ============ 配置模型 ============


class BasicSettingsConfig(PluginConfigBase):
    """基础设置"""

    __ui_label__ = "基础设置"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {"title": "Basic Settings", "description": "Basic settings"},
        "ja-JP": {"title": "基本設定", "description": "基本設定"},
    }

    timezone: str = Field(
        default="Asia/Shanghai",
        description="IANA 时区（如 Asia/Shanghai），调度与 Apple 日历读写都按它",
        json_schema_extra={
            "label": "时区",
            "hint": "IANA 时区名，如 Asia/Shanghai；非法值回退 Asia/Shanghai",
            "placeholder": "Asia/Shanghai",
            "i18n": {
                "en-US": {
                    "label": "Time Zone",
                    "hint": "IANA time zone name, e.g. Asia/Shanghai; "
                    "invalid values fall back to Asia/Shanghai",
                    "placeholder": "Asia/Shanghai",
                },
                "ja-JP": {
                    "label": "タイムゾーン",
                    "hint": "IANA のタイムゾーン名（例: Asia/Shanghai）。"
                    "無効な値は Asia/Shanghai に戻ります",
                    "placeholder": "Asia/Shanghai",
                },
            },
        },
    )
    user_ids: list[str] = Field(
        default_factory=list,
        description="接收自动提醒的用户，每项为 platform:裸ID（如 qq:123456）",
        json_schema_extra={
            "label": "接收提醒的用户",
            "hint": "每项 `platform:裸ID`，如 qq:123456（operator 同款格式）",
            "placeholder": "qq:123456",
            "i18n": {
                "en-US": {
                    "label": "Users Receiving Reminders",
                    "hint": "Each item `platform:裸ID`, e.g. qq:123456 "
                    "(same format as operator)",
                    "placeholder": "qq:123456",
                },
                "ja-JP": {
                    "label": "リマインダーを受け取るユーザー",
                    "hint": "各項目は `platform:裸ID` 形式、例：qq:123456"
                    "（operator と同じ形式）",
                    "placeholder": "qq:123456",
                },
            },
        },
    )


class ScheduleReminderSettingsConfig(PluginConfigBase):
    """日程提醒"""

    __ui_label__ = "日程提醒"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {"title": "Schedule Reminders", "description": "Schedule reminders"},
        "ja-JP": {
            "title": "スケジュールリマインダー",
            "description": "スケジュールのリマインダー",
        },
    }

    enable_schedule_reminder: bool = Field(
        default=False,
        description="开启日程与 Apple 日历事件的提前提醒（由 Maisaka 拟人开口）",
        json_schema_extra={
            "label": "开启日程提醒",
            "i18n": {
                "en-US": {
                    "label": "Enable Schedule Reminders",
                    "hint": "Advance reminders for schedules and Apple Calendar "
                    "events (spoken by Maisaka)",
                },
                "ja-JP": {
                    "label": "スケジュールリマインダーを有効化",
                    "hint": "スケジュールと Apple カレンダーの予定を事前にリマインド"
                    "します（Maisaka が自ら話しかけます）",
                },
            },
        },
    )
    schedule_reminder_minutes: int = Field(
        default=10,
        description="日程提前提醒分钟数",
        json_schema_extra={
            "label": "提前提醒（分钟）",
            "i18n": {
                "en-US": {
                    "label": "Remind Ahead (minutes)",
                    "hint": "Minutes before the schedule to send the reminder",
                },
                "ja-JP": {
                    "label": "事前リマインド（分）",
                    "hint": "スケジュールの何分前にリマインドするか",
                },
            },
        },
    )
    schedule_reminder_check_interval: int = Field(
        default=5,
        description="日程提醒扫描间隔（分钟），最小 2",
        json_schema_extra={
            "label": "扫描间隔（分钟）",
            "hint": "最小 2，建议不大于提前提醒分钟数",
            "i18n": {
                "en-US": {
                    "label": "Scan Interval (minutes)",
                    "hint": "Minimum: 2; keep it no greater than the remind-ahead minutes",
                },
                "ja-JP": {
                    "label": "スキャン間隔（分）",
                    "hint": "最小 2、事前リマインド分数以下を推奨",
                },
            },
        },
    )


class HabitReminderSettingsConfig(PluginConfigBase):
    """习惯提醒"""

    __ui_label__ = "习惯提醒"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {"title": "Habit Reminders", "description": "Habit reminders"},
        "ja-JP": {"title": "習慣リマインダー", "description": "習慣リマインダー"},
    }

    enable_morning_report: bool = Field(
        default=True,
        description="开启早安播报",
        json_schema_extra={
            "label": "开启早安播报",
            "i18n": {
                "en-US": {
                    "label": "Enable Morning Briefing",
                    "hint": "Enable the morning briefing",
                },
                "ja-JP": {
                    "label": "おはよう配信を有効化",
                    "hint": "おはよう配信を有効にします",
                },
            },
        },
    )
    morning_report_time: str = Field(
        default="09:00",
        description="早安播报时间（HH:MM）",
        json_schema_extra={
            "label": "早安时间",
            "placeholder": "09:00",
            "i18n": {
                "en-US": {
                    "label": "Morning Briefing Time",
                    "hint": "Morning briefing time (HH:MM)",
                    "placeholder": "09:00",
                },
                "ja-JP": {
                    "label": "おはよう配信の時刻",
                    "hint": "おはよう配信の時刻（HH:MM）",
                    "placeholder": "09:00",
                },
            },
        },
    )
    enable_bath_reminder: bool = Field(
        default=True,
        description="开启洗澡提醒（Maisaka 开口）",
        json_schema_extra={
            "label": "开启洗澡提醒",
            "i18n": {
                "en-US": {
                    "label": "Enable Bath Reminder",
                    "hint": "Enable the bath reminder (spoken by Maisaka)",
                },
                "ja-JP": {
                    "label": "お風呂リマインダーを有効化",
                    "hint": "お風呂リマインダーを有効化します（Maisaka が自ら話しかけます）",
                },
            },
        },
    )
    bath_time: str = Field(
        default=DEFAULT_BATH_TIME,
        description="洗澡提醒时间（HH:MM）",
        json_schema_extra={
            "label": "洗澡时间",
            "placeholder": "HH:MM",
            "i18n": {
                "en-US": {
                    "label": "Bath Time",
                    "hint": "Bath reminder time (HH:MM)",
                    "placeholder": "HH:MM",
                },
                "ja-JP": {
                    "label": "お風呂の時間",
                    "hint": "お風呂リマインダーの時刻（HH:MM）",
                    "placeholder": "HH:MM",
                },
            },
        },
    )
    enable_sleep_reminder: bool = Field(
        default=True,
        description="开启睡觉提醒（Maisaka 开口）",
        json_schema_extra={
            "label": "开启睡觉提醒",
            "i18n": {
                "en-US": {
                    "label": "Enable Sleep Reminder",
                    "hint": "Enable the sleep reminder (spoken by Maisaka)",
                },
                "ja-JP": {
                    "label": "就寝リマインダーを有効化",
                    "hint": "就寝リマインダーを有効化します（Maisaka が自ら話しかけます）",
                },
            },
        },
    )
    sleep_time: str = Field(
        default=DEFAULT_SLEEP_TIME,
        description="睡觉提醒时间（HH:MM）",
        json_schema_extra={
            "label": "睡觉时间",
            "placeholder": "HH:MM",
            "i18n": {
                "en-US": {
                    "label": "Sleep Time",
                    "hint": "Sleep reminder time (HH:MM)",
                    "placeholder": "HH:MM",
                },
                "ja-JP": {
                    "label": "就寝時間",
                    "hint": "就寝リマインダーの時刻（HH:MM）",
                    "placeholder": "HH:MM",
                },
            },
        },
    )
    enable_water_reminder: bool = Field(
        default=True,
        description="开启喝水提醒（Maisaka 开口）",
        json_schema_extra={
            "label": "开启喝水提醒",
            "i18n": {
                "en-US": {
                    "label": "Enable Water Reminder",
                    "hint": "Enable the water reminder (spoken by Maisaka)",
                },
                "ja-JP": {
                    "label": "水分補給リマインダーを有効化",
                    "hint": "水分補給リマインダーを有効化します（Maisaka が自ら話しかけます）",
                },
            },
        },
    )
    water_interval: int = Field(
        default=DEFAULT_WATER_INTERVAL,
        description="喝水提醒间隔（分钟）",
        json_schema_extra={
            "label": "喝水间隔（分钟）",
            "i18n": {
                "en-US": {
                    "label": "Water Reminder Interval (minutes)",
                    "hint": "Interval between water reminders (minutes)",
                },
                "ja-JP": {
                    "label": "水分補給リマインダーの間隔（分）",
                    "hint": "水分補給リマインダーの間隔（分）",
                },
            },
        },
    )
    water_start_time: str = Field(
        default=DEFAULT_WATER_START,
        description="喝水提醒开始时间（HH:MM）",
        json_schema_extra={
            "label": "喝水开始时间",
            "placeholder": "HH:MM",
            "i18n": {
                "en-US": {
                    "label": "Water Reminder Start Time",
                    "hint": "Start time of the water reminder window (HH:MM)",
                    "placeholder": "HH:MM",
                },
                "ja-JP": {
                    "label": "水分補給の開始時刻",
                    "hint": "水分補給リマインダーの開始時刻（HH:MM）",
                    "placeholder": "HH:MM",
                },
            },
        },
    )
    water_end_time: str = Field(
        default=DEFAULT_WATER_END,
        description="喝水提醒结束时间（HH:MM）",
        json_schema_extra={
            "label": "喝水结束时间",
            "placeholder": "HH:MM",
            "i18n": {
                "en-US": {
                    "label": "Water Reminder End Time",
                    "hint": "End time of the water reminder window (HH:MM)",
                    "placeholder": "HH:MM",
                },
                "ja-JP": {
                    "label": "水分補給の終了時刻",
                    "hint": "水分補給リマインダーの終了時刻（HH:MM）",
                    "placeholder": "HH:MM",
                },
            },
        },
    )


class CalendarSyncSettingsConfig(PluginConfigBase):
    """日历同步"""

    __ui_label__ = "日历同步"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {"title": "Calendar Sync", "description": "Calendar sync"},
        "ja-JP": {"title": "カレンダー同期", "description": "カレンダー同期"},
    }

    enable_apple_calendar_sync: bool = Field(
        default=False,
        description="Apple 日历双向同步",
        json_schema_extra={
            "label": "Apple 日历双向同步",
            "i18n": {
                "en-US": {
                    "label": "Two-way Apple Calendar Sync",
                    "hint": "Enable two-way sync with Apple Calendar",
                },
                "ja-JP": {
                    "label": "Apple カレンダーの双方向同期",
                    "hint": "Apple カレンダーとの双方向同期を有効にします",
                },
            },
        },
    )
    apple_calendar_sync_interval: int = Field(
        default=30,
        description="Apple 日历同步间隔（分钟）",
        json_schema_extra={
            "label": "同步间隔（分钟）",
            "i18n": {
                "en-US": {
                    "label": "Sync Interval (minutes)",
                    "hint": "Apple Calendar sync interval (minutes)",
                },
                "ja-JP": {
                    "label": "同期間隔（分）",
                    "hint": "Apple カレンダーの同期間隔（分）",
                },
            },
        },
    )
    apple_username: str = Field(
        default="",
        description="Apple ID（iCloud 邮箱）",
        json_schema_extra={
            "label": "Apple ID",
            "placeholder": "iCloud 邮箱",
            "i18n": {
                "en-US": {
                    "label": "Apple ID",
                    "hint": "Apple ID (iCloud email)",
                    "placeholder": "iCloud email",
                },
                "ja-JP": {
                    "label": "Apple ID",
                    "hint": "Apple ID（iCloud のメールアドレス）",
                    "placeholder": "iCloud のメールアドレス",
                },
            },
        },
    )
    apple_app_password: str = Field(
        default="",
        description="App 专用密码",
        json_schema_extra={
            "label": "App 专用密码",
            "i18n": {
                "en-US": {
                    "label": "App-Specific Password",
                    "hint": "App-specific password",
                },
                "ja-JP": {
                    "label": "アプリ専用パスワード",
                    "hint": "アプリ専用パスワード",
                },
            },
        },
    )
    apple_calendar_id: str = Field(
        default="",
        description="日历 ID（可留空）",
        json_schema_extra={
            "label": "日历 ID",
            "hint": "留空使用第一个日历；可用值见日志里的「可用日历」清单",
            "i18n": {
                "en-US": {
                    "label": "Calendar ID",
                    "hint": "Leave empty to use the first calendar; see the "
                    "available-calendar list in the log for valid UUIDs",
                },
                "ja-JP": {
                    "label": "カレンダー ID",
                    "hint": "空欄なら最初のカレンダーを使用。有効な UUID は"
                    "ログの「可用日历」一覧を参照",
                },
            },
        },
    )
    apple_caldav_host: str = Field(
        default="",
        description="CalDAV 服务器地址（可留空）",
        json_schema_extra={
            "label": "CalDAV 服务器地址",
            "placeholder": "caldav.icloud.com",
            "hint": "留空使用 caldav.icloud.com。中国大陆区账号若被拒绝认证，"
            "可填 caldav.icloud.com.cn；若该地址仍不通，填网页版 iCloud 日历"
            "共享链接里自己的主机，形如 pXX-caldav.icloud.com.cn",
            "i18n": {
                "en-US": {
                    "label": "CalDAV Server Host",
                    "hint": "Leave empty to use caldav.icloud.com. Mainland-China "
                    "accounts that get rejected can use caldav.icloud.com.cn; "
                    "if that still fails, use the host shown in your iCloud web "
                    "calendar share link, e.g. pXX-caldav.icloud.com.cn",
                    "placeholder": "caldav.icloud.com",
                },
                "ja-JP": {
                    "label": "CalDAV サーバー",
                    "hint": "空欄なら caldav.icloud.com を使用。中国本土の"
                    "アカウントで認証を拒否される場合は caldav.icloud.com.cn、"
                    "それでも通らない場合は iCloud ウェブ版カレンダーの共有"
                    "リンクにあるホスト（例: pXX-caldav.icloud.com.cn）を入力",
                    "placeholder": "caldav.icloud.com",
                },
            },
        },
    )
    webcal_urls: list[str] = Field(
        default_factory=list,
        description="WebCal 共享日历链接列表",
        json_schema_extra={
            "label": "WebCal 订阅链接",
            "i18n": {
                "en-US": {
                    "label": "WebCal Subscription URLs",
                    "hint": "List of WebCal shared calendar URLs",
                },
                "ja-JP": {
                    "label": "WebCal 購読リンク",
                    "hint": "WebCal 共有カレンダーのリンクリスト",
                },
            },
        },
    )


class ExternalServicesSettingsConfig(PluginConfigBase):
    """外部服务"""

    __ui_label__ = "外部服务"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {"title": "External Services", "description": "External services"},
        "ja-JP": {"title": "外部サービス", "description": "外部サービス"},
    }

    notion_token: str = Field(
        default="",
        description=(
            "Notion 令牌。在 https://www.notion.so/developers 创建个人访问令牌后复制，"
            "以 ntn_ 开头；需先在工作区设置里启用开发者功能"
        ),
        json_schema_extra={
            "label": "Notion 令牌",
            "hint": "在 notion.so/developers 创建个人访问令牌后复制，以 ntn_ 开头",
            "i18n": {
                "en-US": {
                    "label": "Notion Token",
                    "hint": "Create a personal access token at notion.so/developers and copy it, "
                    "which starts with ntn_",
                },
                "ja-JP": {
                    "label": "Notion トークン",
                    "hint": "notion.so/developers で個人アクセストークンを作成してコピー"
                    "（ntn_ で始まる）",
                },
            },
        },
    )
    notion_databases: list[str] = Field(
        default_factory=list,
        description=(
            "Notion 数据库列表。每行一个，格式 名称:数据库ID，名称可省略；"
            "ID 是数据库链接里的 32 位字符"
        ),
        json_schema_extra={
            "label": "Notion 数据库列表",
            "hint": "每行一个 名称:数据库ID，名称可省；ID 是数据库链接里的 32 位字符",
            "i18n": {
                "en-US": {
                    "label": "Notion Databases",
                    "hint": "One per line as name:database_id, the name being optional; "
                    "the ID is the 32-character string in the database URL",
                },
                "ja-JP": {
                    "label": "Notion データベース一覧",
                    "hint": "名称:データベースID の形式で行ごとに記入（名称は省略可）；"
                    "ID はデータベース URL に含まれる 32 文字",
                },
            },
        },
    )
    notion_ignored_statuses: list[str] = Field(
        default_factory=lambda: ["已完成", "已搁置"],
        description=(
            "播报忽略的状态。状态为这些选项的条目不进早安播报，如 已完成、已搁置；"
            "留空则只按状态分组过滤"
        ),
        json_schema_extra={
            "label": "播报忽略的状态",
            "hint": "如 已完成、已搁置；留空则只按状态分组过滤",
            "i18n": {
                "en-US": {
                    "label": "Statuses Skipped in the Briefing",
                    "hint": "Such as 已完成 or 已搁置; leave empty to filter by status "
                    "group alone",
                },
                "ja-JP": {
                    "label": "配信で除外するステータス",
                    "hint": "例：已完成、已搁置；空欄ならステータスグループだけで絞り込み",
                },
            },
        },
    )
    notion_due_horizon_days: int = Field(
        default=7,
        description=(
            "播报截止日窗口。只播报截止日期在今后 N 天内（含已逾期）的待办，"
            "单位天；0 表示不限"
        ),
        json_schema_extra={
            "label": "播报截止日窗口",
            "hint": "只播报今后 N 天内（含已逾期）的待办，单位天；0 表示不限",
            "i18n": {
                "en-US": {
                    "label": "Due-Date Window",
                    "hint": "Only to-dos due within the next N days, overdue ones "
                    "included, in days; 0 means no date limit",
                },
                "ja-JP": {
                    "label": "期限の対象期間",
                    "hint": "期限が今後 N 日以内（期限切れを含む）の ToDo だけを配信"
                    "（日単位）；0 で期限を問いません",
                },
            },
        },
    )
    notion_max_todos: int = Field(
        default=5,
        description="播报显示条数。早安播报最多列出的 Notion 待办行数",
        json_schema_extra={
            "label": "播报显示条数",
            "hint": "早安播报最多列出的 Notion 待办行数",
            "i18n": {
                "en-US": {
                    "label": "Rows in the Briefing",
                    "hint": "How many Notion to-do rows the morning briefing lists "
                    "at most",
                },
                "ja-JP": {
                    "label": "配信に出す件数",
                    "hint": "朝のブリーフィングに出す Notion ToDo の最大行数",
                },
            },
        },
    )
    weather_api_key: str = Field(
        default="",
        description="心知天气 API Key",
        json_schema_extra={
            "label": "心知天气 API Key",
            "i18n": {
                "en-US": {
                    "label": "Seniverse Weather API Key",
                    "hint": "API Key of the Seniverse weather service",
                },
                "ja-JP": {
                    "label": "心知天気（Seniverse）API Key",
                    "hint": "心知天気（Seniverse）の API Key",
                },
            },
        },
    )
    weather_city: str = Field(
        default="北京",
        description="天气查询城市",
        json_schema_extra={
            "label": "天气城市",
            "i18n": {
                "en-US": {
                    "label": "Weather City",
                    "hint": "City for weather queries",
                },
                "ja-JP": {
                    "label": "天気の取得都市",
                    "hint": "天気を取得する都市",
                },
            },
        },
    )


class PromptSettingsConfig(PluginConfigBase):
    """定时推送的 intent 模板"""

    __ui_label__ = "定时推送模板"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {
            "title": "Push Message Templates",
            "description": "Intent templates for scheduled pushes",
        },
        "ja-JP": {
            "title": "定期配信テンプレート",
            "description": "定期配信の intent テンプレート",
        },
    }

    prompt_morning: str = Field(
        default="",
        description="早安播报模板；留空用内置模板，非空时整段接管",
        json_schema_extra={
            "label": "早安播报模板",
            "hint": "留空用内置模板；非空时整段接管，插件不再追加约束",
            "placeholder": "{date} {weekday} {weather_current} {agenda}…",
            "i18n": {
                "en-US": {
                    "label": "Morning Template",
                    "hint": "Leave empty to use the built-in template; a non-empty "
                    "template replaces it entirely with no extra constraints",
                    "placeholder": "{date} {weekday} {weather_current} {agenda}…",
                },
                "ja-JP": {
                    "label": "おはよう配信テンプレート",
                    "hint": "空欄なら内蔵テンプレート。入力すると全文を置き換え、"
                    "追加の制約は付きません",
                    "placeholder": "{date} {weekday} {weather_current} {agenda}…",
                },
            },
        },
    )
    prompt_bath: str = Field(
        default="",
        description="洗澡提醒模板；留空用内置模板，非空时整段接管",
        json_schema_extra={
            "label": "洗澡提醒模板",
            "hint": "留空用内置模板；非空时整段接管",
            "placeholder": "{current_time} {default_time}",
            "i18n": {
                "en-US": {
                    "label": "Bath Template",
                    "hint": "Leave empty to use the built-in template; a non-empty "
                    "template replaces it entirely",
                    "placeholder": "{current_time} {default_time}",
                },
                "ja-JP": {
                    "label": "お風呂リマインダーテンプレート",
                    "hint": "空欄なら内蔵テンプレート。入力すると全文を置き換えます",
                    "placeholder": "{current_time} {default_time}",
                },
            },
        },
    )
    prompt_sleep: str = Field(
        default="",
        description="睡觉提醒模板；留空用内置模板，非空时整段接管",
        json_schema_extra={
            "label": "睡觉提醒模板",
            "hint": "留空用内置模板；非空时整段接管",
            "placeholder": "{current_time} {default_time}",
            "i18n": {
                "en-US": {
                    "label": "Sleep Template",
                    "hint": "Leave empty to use the built-in template; a non-empty "
                    "template replaces it entirely",
                    "placeholder": "{current_time} {default_time}",
                },
                "ja-JP": {
                    "label": "就寝リマインダーテンプレート",
                    "hint": "空欄なら内蔵テンプレート。入力すると全文を置き換えます",
                    "placeholder": "{current_time} {default_time}",
                },
            },
        },
    )
    prompt_water: str = Field(
        default="",
        description="喝水提醒模板；留空用内置模板，非空时整段接管",
        json_schema_extra={
            "label": "喝水提醒模板",
            "hint": "留空用内置模板；非空时整段接管",
            "placeholder": "{current_time}",
            "i18n": {
                "en-US": {
                    "label": "Water Template",
                    "hint": "Leave empty to use the built-in template; a non-empty "
                    "template replaces it entirely",
                    "placeholder": "{current_time}",
                },
                "ja-JP": {
                    "label": "水分補給リマインダーテンプレート",
                    "hint": "空欄なら内蔵テンプレート。入力すると全文を置き換えます",
                    "placeholder": "{current_time}",
                },
            },
        },
    )
    prompt_schedule: str = Field(
        default="",
        description="日程提醒模板；留空用内置模板，非空时整段接管",
        json_schema_extra={
            "label": "日程提醒模板",
            "hint": "留空用内置模板；非空时整段接管",
            "placeholder": "{item_title} {time_label} {ahead_label} …",
            "i18n": {
                "en-US": {
                    "label": "Schedule Template",
                    "hint": "Leave empty to use the built-in template; a non-empty "
                    "template replaces it entirely",
                    "placeholder": "{item_title} {time_label} {ahead_label} …",
                },
                "ja-JP": {
                    "label": "スケジュールリマインダーテンプレート",
                    "hint": "空欄なら内蔵テンプレート。入力すると全文を置き換えます",
                    "placeholder": "{item_title} {time_label} {ahead_label} …",
                },
            },
        },
    )


class PluginBaseConfig(PluginConfigBase):
    """插件基础配置"""

    __ui_label__ = "插件基础设置"
    __ui_i18n__: ClassVar[dict[str, dict[str, str]]] = {
        "en-US": {"title": "Plugin Basics", "description": "Plugin base configuration"},
        "ja-JP": {"title": "プラグイン基本設定", "description": "プラグインの基本設定"},
    }

    config_version: str = Field(
        default="2.1.0",
        description="配置版本号",
        json_schema_extra={
            "label": "配置版本",
            "disabled": True,
            "i18n": {
                "en-US": {
                    "label": "Config Version",
                    "hint": "Configuration version number",
                },
                "ja-JP": {
                    "label": "設定バージョン",
                    "hint": "設定のバージョン番号",
                },
            },
        },
    )
    enabled: bool = Field(
        default=True,
        description="是否启用插件",
        json_schema_extra={
            "label": "启用插件",
            "i18n": {
                "en-US": {
                    "label": "Enable Plugin",
                    "hint": "Whether to enable the plugin",
                },
                "ja-JP": {
                    "label": "プラグインを有効化",
                    "hint": "プラグインを有効にするかどうか",
                },
            },
        },
    )


class ScheduleAssistantConfig(PluginConfigBase):
    """插件完整配置"""

    __ui_label__ = "日程提醒助手"

    plugin: PluginBaseConfig = Field(
        default_factory=PluginBaseConfig, description="插件基础配置"
    )
    basic: BasicSettingsConfig = Field(
        default_factory=BasicSettingsConfig, description="基础设置"
    )
    schedule_reminder: ScheduleReminderSettingsConfig = Field(
        default_factory=ScheduleReminderSettingsConfig, description="日程提醒"
    )
    habit_reminder: HabitReminderSettingsConfig = Field(
        default_factory=HabitReminderSettingsConfig, description="习惯提醒"
    )
    calendar_sync: CalendarSyncSettingsConfig = Field(
        default_factory=CalendarSyncSettingsConfig, description="日历同步"
    )
    external_services: ExternalServicesSettingsConfig = Field(
        default_factory=ExternalServicesSettingsConfig, description="外部服务"
    )
    prompt_settings: PromptSettingsConfig = Field(
        default_factory=PromptSettingsConfig, description="早安播报模板"
    )


# ============ 插件主类 ============


def _message_timestamp(msg: dict) -> datetime | None:
    """从宿主序列化消息里取发送时间（MessageDict.timestamp 为字符串，兼容 ISO 与时间戳）"""
    raw = msg.get("timestamp")
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw))
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                return datetime.fromtimestamp(float(text))
            except (OverflowError, OSError, ValueError):
                return None
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
    return None


def _message_sender_id(msg: dict) -> str:
    """从宿主序列化消息里取发送者 ID（message_info.user_info.user_id）"""
    info = msg.get("message_info")
    if not isinstance(info, dict):
        return ""
    user_info = info.get("user_info")
    if not isinstance(user_info, dict):
        return ""
    return str(user_info.get("user_id") or "")


class ScheduleAssistantPlugin(MaiBotPlugin):
    """日程提醒助手插件"""

    config_model = ScheduleAssistantConfig

    def __init__(self) -> None:
        super().__init__()
        self.store = ScheduleStore()
        self.scheduler: AsyncIOScheduler | None = None
        self.timed_engine: TimedMessageEngine | None = None
        self.weather_service: WeatherService | None = None
        self.notion_client: NotionClient | None = None
        self.apple_calendar: AppleCalendar | None = None
        self.morning: MorningBriefing | None = None
        self._timezone: ZoneInfo = ZoneInfo("Asia/Shanghai")
        self._services_ready = False
        self._services_lock = asyncio.Lock()
        self._tasks_registered = False
        self._scan_lock = asyncio.Lock()
        self._apple_lock = asyncio.Lock()
        self._last_apple_issue: str | None = None

    def _targets(self) -> list[str]:
        result: list[str] = []
        for item in self.config.basic.user_ids or []:
            platform, bare = targets.parse_user_target(str(item))
            if bare:
                result.append(f"{platform}:{bare}")
        return result

    def _resolve_timezone(self) -> ZoneInfo:
        name = str(self.config.basic.timezone or "").strip() or "Asia/Shanghai"
        try:
            return ZoneInfo(name)
        except Exception:
            self.ctx.logger.warning(
                f"{LOG_PREFIX} 时区 {name!r} 无法识别，回退 Asia/Shanghai"
            )
            return ZoneInfo("Asia/Shanghai")

    async def on_load(self) -> None:
        self.store.set_data_dir(str(self.ctx.paths.data_dir))
        self.store.logger = self.ctx.logger
        self._timezone = self._resolve_timezone()
        for target in self._targets():
            platform, bare = targets.parse_user_target(target)
            if bare and f"{platform}:{bare}" == target:
                try:
                    await self.store.migrate_user(bare, target)
                except Exception as exc:  # noqa: BLE001
                    self.ctx.logger.warning(
                        f"{LOG_PREFIX} 日程键迁移失败 target={target}: {exc}"
                    )
        self.scheduler = AsyncIOScheduler(timezone=self._timezone)
        self.timed_engine = TimedMessageEngine(self.scheduler, self.ctx.logger)
        await self._ensure_services()
        await self._register_tasks()
        self.ctx.logger.info(f"{LOG_PREFIX} 插件加载完成")

    async def on_unload(self) -> None:
        if self.timed_engine:
            self.timed_engine.shutdown()
        if self.apple_calendar:
            try:
                await self.apple_calendar.close()
            except Exception:
                pass
        self.ctx.logger.info(f"{LOG_PREFIX} 插件已卸载")

    async def on_config_update(
        self, scope: str, config_data: dict[str, Any], version: str
    ) -> None:
        if scope == "self":
            self.ctx.logger.info(
                f"{LOG_PREFIX} 配置已更新（时间/开关类改动需重载插件生效）"
            )

    # ── 服务初始化 ──────────────────────────────────────

    async def _ensure_services(self) -> None:
        if self._services_ready:
            return
        async with self._services_lock:
            if self._services_ready:
                return
            conf = self.config
            if conf.external_services.weather_api_key:
                self.weather_service = WeatherService(
                    {
                        "weather_api_key": conf.external_services.weather_api_key,
                        "weather_city": conf.external_services.weather_city,
                    }
                )

            services = conf.external_services
            databases = parse_notion_databases(services.notion_databases)
            if services.notion_token and databases:
                self.notion_client = NotionClient(
                    services.notion_token,
                    databases,
                    self._timezone,
                    ignored_statuses=list(services.notion_ignored_statuses),
                    due_horizon_days=services.notion_due_horizon_days,
                    logger=self.ctx.logger,
                )
            elif services.notion_token:
                self.ctx.logger.warning(
                    f"{LOG_PREFIX} 已填写 Notion 令牌但数据库列表为空，已跳过 Notion"
                )

            if conf.calendar_sync.enable_apple_calendar_sync:
                has_account = bool(
                    conf.calendar_sync.apple_username
                    and conf.calendar_sync.apple_app_password
                )
                if has_account or conf.calendar_sync.webcal_urls:
                    self.apple_calendar = AppleCalendar(
                        username=conf.calendar_sync.apple_username,
                        app_password=conf.calendar_sync.apple_app_password,
                        calendar_id=conf.calendar_sync.apple_calendar_id.strip()
                        or None,
                        webcal_urls=list(conf.calendar_sync.webcal_urls or []),
                        caldav_host=conf.calendar_sync.apple_caldav_host.strip()
                        or None,
                        timezone=self._timezone,
                        logger=self.ctx.logger,
                    )
                else:
                    self.ctx.logger.warning(
                        f"{LOG_PREFIX} 已开启 Apple 同步但账号与 WebCal 地址都为空"
                    )

            self.morning = MorningBriefing(
                self.store,
                self.weather_service,
                self.notion_client,
                self.apple_calendar,
                self._timezone,
                max_todos=services.notion_max_todos,
            )
            self._services_ready = True
            self.ctx.logger.info(f"{LOG_PREFIX} 外部服务初始化完成")

    # ── 定时任务注册 ────────────────────────────────────

    async def _register_tasks(self) -> None:
        if self._tasks_registered or not self.timed_engine:
            return
        self._tasks_registered = True
        conf = self.config
        habit = conf.habit_reminder

        if habit.enable_morning_report:
            self.timed_engine.register(
                "morning_briefing", habit.morning_report_time, self._on_morning
            )
        if habit.enable_bath_reminder:
            self.timed_engine.register("bath_reminder", habit.bath_time, self._on_bath)
        if habit.enable_sleep_reminder:
            self.timed_engine.register(
                "sleep_reminder", habit.sleep_time, self._on_sleep
            )
        if habit.enable_water_reminder:
            self.timed_engine.register(
                "water_reminder",
                ("interval", {"minutes": max(1, int(habit.water_interval))}),
                self._water_tick,
                max_instances=1,
                coalesce=True,
            )

        if conf.schedule_reminder.enable_schedule_reminder:
            interval = max(
                2, int(conf.schedule_reminder.schedule_reminder_check_interval or 5)
            )
            self.timed_engine.register(
                "schedule_reminder_scan",
                ("interval", {"minutes": interval}),
                self._schedule_scan,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=interval * 60,
            )

        if conf.calendar_sync.enable_apple_calendar_sync and self.apple_calendar:
            interval = max(
                5, int(conf.calendar_sync.apple_calendar_sync_interval or 30)
            )
            self.timed_engine.register(
                "apple_calendar_sync",
                ("interval", {"minutes": interval}),
                self._apple_sync,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=120,
            )

        self.timed_engine.start()

    # ── 推送：全部交给 Maisaka ──────────────────────────

    async def _push(self, target: str, intent: str, reason: str, kind: str) -> bool:
        return await targets.trigger_proactive(
            self.ctx,
            target,
            intent,
            reason,
            logger=self.ctx.logger,
            metadata={"source": "schedule_assistant", "kind": kind},
        )

    async def _on_morning(self) -> None:
        await self._ensure_services()
        if not self.morning:
            return
        custom = self.config.prompt_settings.prompt_morning
        for target in self._targets():
            try:
                data = await self.morning.build(target)
            except Exception as exc:
                self.ctx.logger.warning(
                    f"{LOG_PREFIX} 早安数据构建失败 target={target}: {exc}"
                )
                continue
            intent = prompts.render("morning", data, custom)
            await self._push(target, intent, "morning_briefing", "morning")

    async def _on_bath(self) -> None:
        await self._on_habit(
            "bath", self.config.habit_reminder.bath_time, "bath_reminder"
        )

    async def _on_sleep(self) -> None:
        await self._on_habit(
            "sleep", self.config.habit_reminder.sleep_time, "sleep_reminder"
        )

    async def _on_habit(self, kind: str, default_time: str, reason: str) -> None:
        now = datetime.now(self._timezone)
        data = {
            "current_time": now.strftime("%H:%M"),
            "default_time": default_time,
        }
        custom = getattr(self.config.prompt_settings, f"prompt_{kind}", "")
        intent = prompts.render(kind, data, custom)
        for target in self._targets():
            await self._push(target, intent, reason, kind)

    async def _water_tick(self) -> None:
        habit = self.config.habit_reminder
        if not habit.enable_water_reminder:
            return
        now = datetime.now(self._timezone)
        try:
            start_h, start_m = map(int, habit.water_start_time.split(":"))
            end_h, end_m = map(int, habit.water_end_time.split(":"))
        except (ValueError, AttributeError):
            start_h, start_m, end_h, end_m = 9, 30, 21, 30
        now_min = now.hour * 60 + now.minute
        if not (start_h * 60 + start_m <= now_min <= end_h * 60 + end_m):
            return
        data = {"current_time": now.strftime("%H:%M")}
        intent = prompts.render("water", data, self.config.prompt_settings.prompt_water)
        for target in self._targets():
            await self._push(target, intent, "water_reminder", "water")

    # ── 日程提醒 ────────────────────────────────────────

    async def _schedule_scan(self) -> None:
        async with self._scan_lock:
            await self._ensure_services()
            await self._apple_sync()
            now = datetime.now(self._timezone)
            minutes = max(
                1, int(self.config.schedule_reminder.schedule_reminder_minutes or 10)
            )
            for target in self._targets():
                try:
                    due = await collect_due_schedule_items(
                        self.store, target, minutes, now
                    )
                except Exception as exc:
                    self.ctx.logger.warning(
                        f"{LOG_PREFIX} 日程扫描失败 target={target}: {exc}"
                    )
                    continue
                if not due:
                    continue
                custom = self.config.prompt_settings.prompt_schedule
                intent = "\n".join(
                    prompts.render(
                        "schedule",
                        {
                            "item_title": item.get("title", ""),
                            "time_label": item.get("time_label", ""),
                            "ahead_label": item.get("ahead_label", ""),
                            "item_context": item.get("context", ""),
                        },
                        custom,
                    )
                    for item in due
                )
                ok = await self._push(target, intent, "schedule_reminder", "schedule")
                if ok:
                    await mark_items_triggered(self.store, target, due)

    # ── Apple 日历同步 ─────────────────────────────────

    async def _apple_sync(self) -> None:
        async with self._apple_lock:
            if not self.apple_calendar:
                return
            try:
                events, issues = await self.apple_calendar.get_all_events(days=7)
            except Exception as exc:
                self.ctx.logger.error(f"{LOG_PREFIX} Apple 日历读取失败: {exc}")
                return
            if not events:
                return
            reason = "；".join(issues)
            if reason and reason != self._last_apple_issue:
                self.ctx.logger.warning(
                    f"{LOG_PREFIX} Apple 日历读取不完整（{reason}），本轮只做新增与更新"
                )
            self._last_apple_issue = reason or None
            now = datetime.now(self._timezone)
            for target in self._targets():
                try:
                    stats = await self.store.sync_from_apple_calendar(
                        target, events, allow_delete=not issues, now=now
                    )
                except Exception as exc:
                    self.ctx.logger.warning(
                        f"{LOG_PREFIX} Apple 同步写入失败 target={target}: {exc}"
                    )
                    continue
                if stats["added"] or stats["updated"] or stats["deleted"]:
                    self.ctx.logger.info(
                        f"{LOG_PREFIX} Apple→本地同步 target={target} {stats}"
                    )

    # ── @Tool: 日程管理（4 个）─────────────────────────

    @Tool(
        "create_schedule",
        description="创建新日程。用户要添加日程安排时调用。",
        brief_description="创建日程",
        detailed_description=(
            "参数说明：\n"
            "- title：string，必填。日程标题/内容。\n"
            "- start：string，必填。ISO 8601 本地时间，如 2026-11-16T09:00；"
            "全天日程只填日期 2026-11-16，并把 all_day 设为 true。\n"
            "- end：string，可选。结束时间，格式同 start；全天日程忽略。\n"
            "- all_day：boolean，可选，默认 false。全天日程置 true。\n"
            "- description：string，可选。备注描述。"
        ),
        parameters=[
            ToolParameterInfo(
                name="title",
                param_type=ToolParamType.STRING,
                description="日程标题/内容，如「开会」「组会」",
                required=True,
            ),
            ToolParameterInfo(
                name="start",
                param_type=ToolParamType.STRING,
                description="ISO 8601 开始时间，如 2026-11-16T09:00；全天只填日期 2026-11-16",
                required=True,
            ),
            ToolParameterInfo(
                name="end",
                param_type=ToolParamType.STRING,
                description="可选的结束时间，格式同 start",
                required=False,
            ),
            ToolParameterInfo(
                name="all_day",
                param_type=ToolParamType.BOOLEAN,
                description="是否为全天日程，默认 false",
                required=False,
            ),
            ToolParameterInfo(
                name="description",
                param_type=ToolParamType.STRING,
                description="可选的备注描述",
                required=False,
            ),
        ],
    )
    async def handle_create_schedule(self, **kwargs):
        await self._ensure_services()
        return await create_schedule(
            self,
            kwargs.get("title", ""),
            kwargs.get("start", ""),
            kwargs.get("end", ""),
            bool(kwargs.get("all_day")),
            kwargs.get("description", ""),
            kwargs.get("message"),
        )

    @Tool(
        "delete_schedule",
        description="删除日程。用户要取消或删除日程时调用。",
        brief_description="删除日程",
        detailed_description=(
            "参数说明：\n"
            "- schedule_id：string，可选。日程ID（精确匹配）。\n"
            "- title_keyword：string，可选。日程标题关键词（模糊匹配）。"
        ),
        parameters=[
            ToolParameterInfo(
                name="schedule_id",
                param_type=ToolParamType.STRING,
                description="日程ID（精确匹配）",
                required=False,
            ),
            ToolParameterInfo(
                name="title_keyword",
                param_type=ToolParamType.STRING,
                description="日程标题关键词（模糊匹配）",
                required=False,
            ),
        ],
    )
    async def handle_delete_schedule(self, **kwargs):
        await self._ensure_services()
        return await delete_schedule(
            self,
            kwargs.get("schedule_id", ""),
            kwargs.get("title_keyword", ""),
            kwargs.get("message"),
        )

    @Tool(
        "list_schedules",
        description="查看日程列表。用户要查看自己有哪些日程安排时调用。",
        brief_description="查看日程",
        detailed_description="参数说明：\n- days：integer，可选。查看未来几天的日程，缺省 7 天。",
        parameters=[
            ToolParameterInfo(
                name="days",
                param_type=ToolParamType.INTEGER,
                description="查看未来几天的日程，缺省 7 天",
                required=False,
            ),
        ],
    )
    async def handle_list_schedules(self, **kwargs):
        await self._ensure_services()
        return await list_schedules(self, kwargs.get("days"), kwargs.get("message"))

    @Tool(
        "update_schedule",
        description="修改日程。用户要修改日程的时间或标题时调用。",
        brief_description="修改日程",
        detailed_description=(
            "参数说明：\n"
            "- schedule_id：string，必填。日程ID。\n"
            "- title：string，可选。新标题。\n"
            "- start：string，可选。新的 ISO 8601 开始时间，如 2026-11-16T09:00；"
            "全天日程只填日期 2026-11-16，并把 all_day 设为 true。\n"
            "- end：string，可选。新的结束时间，格式同 start；需与 start 一起给。\n"
            "- all_day：boolean，可选。改全天日程时置 true，需与 start 一起给。"
        ),
        parameters=[
            ToolParameterInfo(
                name="schedule_id",
                param_type=ToolParamType.STRING,
                description="日程ID",
                required=True,
            ),
            ToolParameterInfo(
                name="title",
                param_type=ToolParamType.STRING,
                description="新标题",
                required=False,
            ),
            ToolParameterInfo(
                name="start",
                param_type=ToolParamType.STRING,
                description="新的 ISO 8601 开始时间，如 2026-11-16T09:00",
                required=False,
            ),
            ToolParameterInfo(
                name="end",
                param_type=ToolParamType.STRING,
                description="新的结束时间，格式同 start，需与 start 一起给",
                required=False,
            ),
            ToolParameterInfo(
                name="all_day",
                param_type=ToolParamType.BOOLEAN,
                description="全天日程置 true，需与 start 一起给",
                required=False,
            ),
        ],
    )
    async def handle_update_schedule(self, **kwargs):
        await self._ensure_services()
        return await update_schedule(
            self,
            kwargs.get("schedule_id", ""),
            kwargs.get("title", ""),
            kwargs.get("start", ""),
            kwargs.get("end", ""),
            bool(kwargs.get("all_day")),
            kwargs.get("message"),
        )

    # ── @Tool: Notion 数据库（4 个）──────────────────────

    @Tool(
        "notion_list_databases",
        description="列出已配置的 Notion 数据库及其属性结构。",
        brief_description="查看 Notion 数据库",
        detailed_description=(
            "新建或修改页面前先调用，确认属性名与可选项。"
            "仅在插件配置的 user_ids 会话中可用。\n"
            "- with_schema：boolean，可选，默认 false。是否显示属性结构"
            "（属性名、类型、可选项）。\n"
            "- query：string，可选。给了就在工作区里搜索数据库，"
            "返回的 id 可直接用于其他工具。"
        ),
        parameters=[
            ToolParameterInfo(
                name="with_schema",
                param_type=ToolParamType.BOOLEAN,
                description="是否显示属性结构，默认 false",
                required=False,
            ),
            ToolParameterInfo(
                name="query",
                param_type=ToolParamType.STRING,
                description="搜索关键词；给了就在工作区里搜索数据库，不再看配置",
                required=False,
            ),
        ],
    )
    async def handle_notion_list_databases(self, **kwargs):
        await self._ensure_services()
        return await notion_list_databases(
            self,
            bool(kwargs.get("with_schema")),
            kwargs.get("query", ""),
            kwargs.get("message"),
        )

    @Tool(
        "notion_query_database",
        description="查询 Notion 数据库里的页面，支持过滤与排序。",
        brief_description="查询 Notion 数据库",
        detailed_description=(
            "database 填库名或库 ID，省略则用第一个已配置的库。"
            "仅在插件配置的 user_ids 会话中可用。\n"
            "- database：string，可选。库名或库 ID。\n"
            '- filter：object，可选。形如 {"property": "进度", "equals": "未开始"}，'
            '多条件用 {"and": [{...}, {...}]} 或 {"or": [...]}；也可传 JSON 字符串。'
            "操作符按属性类型：文本 equals/does_not_equal/contains/does_not_contain/"
            "starts_with/ends_with，数字 greater_than/greater_than_or_equal_to/less_than/"
            "less_than_or_equal_to，日期 equals/before/after/on_or_before/on_or_after，"
            "选项 equals/does_not_equal，多选 contains/does_not_contain，勾选 equals，"
            "通用 is_empty/is_not_empty。\n"
            "- sorts：object，可选。形如 "
            '[{"property": "截止日", "direction": "ascending"}]；也可传 JSON 字符串。\n'
            "- limit：integer，可选。最多返回多少条，默认 20，上限 100。"
        ),
        parameters=[
            ToolParameterInfo(
                name="database",
                param_type=ToolParamType.STRING,
                description="库名或库 ID；省略则用第一个已配置的库",
                required=False,
            ),
            ToolParameterInfo(
                name="filter",
                param_type=ToolParamType.OBJECT,
                description="过滤条件；也可传 JSON 字符串，省略则不筛选",
                required=False,
                additional_properties=True,
            ),
            ToolParameterInfo(
                name="sorts",
                param_type=ToolParamType.OBJECT,
                description='排序条件，如 [{"property": "截止日"}]；也可传 JSON 字符串',
                required=False,
                additional_properties=True,
            ),
            ToolParameterInfo(
                name="limit",
                param_type=ToolParamType.INTEGER,
                description="最多返回多少条，默认 20，上限 100",
                required=False,
            ),
        ],
    )
    async def handle_notion_query_database(self, **kwargs):
        await self._ensure_services()
        return await notion_query_database(
            self,
            kwargs.get("database", ""),
            kwargs.get("filter"),
            kwargs.get("sorts"),
            kwargs.get("limit"),
            kwargs.get("message"),
        )

    @Tool(
        "notion_recent_todos",
        description="列出最近的 Notion 待办。",
        brief_description="查看最近 Notion 待办",
        detailed_description=(
            "默认合并全部已配置的库、跳过已完成与已搁置、按截止日升序，"
            "并附状态与页面 id。"
            "仅在插件配置的 user_ids 会话中可用。\n"
            "- database：string，可选。库名或库 ID，省略则合并全部已配置的库。\n"
            "- limit：integer，可选。最多返回多少条，默认 10，上限 50。\n"
            "- include_completed：boolean，可选。为 true 时不再按状态过滤，"
            "改为按最近修改倒序列出，用于找回刚被改过状态（含误标为已完成）的那条。"
        ),
        parameters=[
            ToolParameterInfo(
                name="database",
                param_type=ToolParamType.STRING,
                description="库名或库 ID；省略则合并全部已配置的库",
                required=False,
            ),
            ToolParameterInfo(
                name="limit",
                param_type=ToolParamType.INTEGER,
                description="最多返回多少条，默认 10，上限 50",
                required=False,
            ),
            ToolParameterInfo(
                name="include_completed",
                param_type=ToolParamType.BOOLEAN,
                description="true 时连已完成一起列出并按最近修改排序，默认 false",
                required=False,
            ),
        ],
    )
    async def handle_notion_recent_todos(self, **kwargs):
        await self._ensure_services()
        return await notion_recent_todos(
            self,
            kwargs.get("database", ""),
            kwargs.get("limit"),
            kwargs.get("include_completed", False),
            kwargs.get("message"),
        )

    @Tool(
        "notion_create_page",
        description="在 Notion 数据库里新建一页，如添加一条待办。",
        brief_description="新建 Notion 页面",
        detailed_description=(
            "database 填库名或库 ID；properties 是属性名到值的对象，标题属性必填。"
            "仅在插件配置的 user_ids 会话中可用。\n"
            "- database：string，可选。库名或库 ID。\n"
            "- properties：object，必填。形如 "
            '{"内容": "写开题报告", "截止日": "2026-03-11", "优先级": "高"}；'
            "也可传 JSON 字符串。值写法：文本给字符串，数字给数字，"
            "单选与状态给选项名，多选给「作业、论文」这样的字符串或数组，"
            "日期给 2026-03-11、2026-03-11 09:00 或 2026-03-11 ~ 2026-03-15，"
            "勾选给 true 或 false；公式、汇总、创建时间等只读属性不能写。"
        ),
        parameters=[
            ToolParameterInfo(
                name="database",
                param_type=ToolParamType.STRING,
                description="库名或库 ID；省略则用第一个已配置的库",
                required=False,
            ),
            ToolParameterInfo(
                name="properties",
                param_type=ToolParamType.OBJECT,
                description="属性名到值的对象；也可传 JSON 字符串",
                required=True,
                additional_properties=True,
            ),
        ],
    )
    async def handle_notion_create_page(self, **kwargs):
        await self._ensure_services()
        return await notion_create_page(
            self,
            kwargs.get("database", ""),
            kwargs.get("properties"),
            kwargs.get("message"),
        )

    @Tool(
        "notion_update_page",
        description="修改 Notion 页面的属性，或归档与恢复页面。",
        brief_description="修改 Notion 页面",
        detailed_description=(
            "page_id 用 notion_query_database 查到；properties 只给要改的属性。"
            "仅在插件配置的 user_ids 会话中可用。\n"
            "- page_id：string，必填。页面 ID。\n"
            "- properties：object，可选。写法同 notion_create_page，"
            "日期设为 null 表示清空；也可传 JSON 字符串。\n"
            "- archive：boolean，可选。true 归档（移入回收站），false 恢复，"
            "不给则不动归档状态。"
        ),
        parameters=[
            ToolParameterInfo(
                name="page_id",
                param_type=ToolParamType.STRING,
                description="页面 ID",
                required=True,
            ),
            ToolParameterInfo(
                name="properties",
                param_type=ToolParamType.OBJECT,
                description="要修改的属性；也可传 JSON 字符串",
                required=False,
                additional_properties=True,
            ),
            ToolParameterInfo(
                name="archive",
                param_type=ToolParamType.BOOLEAN,
                description="true 归档，false 恢复，不给则不改",
                required=False,
            ),
        ],
    )
    async def handle_notion_update_page(self, **kwargs):
        await self._ensure_services()
        return await notion_update_page(
            self,
            kwargs.get("page_id", ""),
            kwargs.get("properties"),
            kwargs.get("archive"),
            kwargs.get("message"),
        )


def create_plugin():
    return ScheduleAssistantPlugin()
