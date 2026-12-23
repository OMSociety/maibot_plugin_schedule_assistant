"""配置目标归一化与宿主工具调用者隔离。"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from schedule_assistant.plugin import ScheduleAssistantPlugin
from schedule_assistant.schedule_store import ScheduleStore
from schedule_assistant.tools import notion_tools, schedule_tools


def _plugin_with_targets(values):
    return SimpleNamespace(
        config=SimpleNamespace(basic=SimpleNamespace(user_ids=values))
    )


def test_targets_uses_module_helper_not_local_name():
    plugin = _plugin_with_targets(["qq:10001", "telegram:20002"])
    assert ScheduleAssistantPlugin._targets(plugin) == [
        "qq:10001",
        "telegram:20002",
    ]


def test_targets_normalizes_bare_ids_with_default_platform():
    plugin = _plugin_with_targets(["30003"])
    assert ScheduleAssistantPlugin._targets(plugin) == ["qq:30003"]


def test_targets_skips_empty_and_applies_default_platform():
    plugin = _plugin_with_targets(["", "bad-value", "qq:40004"])
    assert ScheduleAssistantPlugin._targets(plugin) == ["qq:bad-value", "qq:40004"]


@pytest.mark.asyncio
async def test_schedule_tools_isolate_callers(tmp_path):
    plugin = _plugin_with_targets(["qq:10001"])
    plugin._ensure_services = AsyncMock()
    plugin._timezone = ZoneInfo("Asia/Shanghai")
    plugin.apple_calendar = None
    plugin.store = ScheduleStore()
    plugin.store.set_data_dir(tmp_path)
    start = (schedule_tools._now(plugin) + timedelta(days=1)).isoformat()
    first = {"platform": "qq", "user_id": "10001"}
    second = {"platform": "qq", "user_id": "20002", "group_id": "123"}
    for caller, title in [(first, "组会"), (second, "读书会")]:
        await ScheduleAssistantPlugin.handle_create_schedule(
            plugin, **caller, title=title, start=start
        )
    view = ScheduleAssistantPlugin.handle_list_schedules
    assert "读书会" not in await view(plugin, **first)
    assert "组会" not in await view(plugin, **second)
    assert "组会" not in await view(plugin, platform="other", user_id="10001")
    (item,) = await plugin.store.list_items("qq:10001")
    update = ScheduleAssistantPlugin.handle_update_schedule
    delete = ScheduleAssistantPlugin.handle_delete_schedule
    await update(plugin, **second, schedule_id=item.id, title="更新")
    await delete(plugin, **second, schedule_id=item.id)
    assert "组会" in await view(plugin, **first)
    await update(plugin, **first, schedule_id=item.id, title="更新")
    assert "更新" in await view(plugin, **first)
    await delete(plugin, **first, schedule_id=item.id)
    assert not await plugin.store.list_items("qq:10001")
    assert "读书会" in await view(plugin, **second)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        {},
        {"group_id": "123", "platform": "qq"},
        {"user_id": "10001"},
        {"platform": "qq", "user_id": " "},
        {"message": {"platform": "qq", "user_info": {"user_id": "10001"}}},
    ],
)
async def test_schedule_tools_reject_unknown_caller_before_access(context):
    plugin = _plugin_with_targets(["qq:10001"])
    plugin._ensure_services = AsyncMock()
    plugin.store = Mock()
    plugin.apple_calendar = Mock()
    for handler in (
        ScheduleAssistantPlugin.handle_create_schedule,
        ScheduleAssistantPlugin.handle_list_schedules,
        ScheduleAssistantPlugin.handle_update_schedule,
        ScheduleAssistantPlugin.handle_delete_schedule,
    ):
        assert "身份" in await handler(plugin, **context)
    assert not plugin.store.mock_calls and not plugin.apple_calendar.mock_calls
    plugin._ensure_services.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context,reason",
    [
        ({"platform": "qq", "group_id": "123"}, "身份"),
        ({"user_id": "10001"}, "身份"),
        ({"platform": "qq", "user_id": "20002"}, notion_tools.TOOL_NOT_ENABLED),
        ({"platform": "other", "user_id": "10001"}, notion_tools.TOOL_NOT_ENABLED),
    ],
)
async def test_notion_tools_reject_unknown_or_unlisted_callers(context, reason):
    plugin = _plugin_with_targets(["qq:10001"])
    plugin._ensure_services = AsyncMock()
    plugin.notion_client = Mock()
    for handler in (
        ScheduleAssistantPlugin.handle_notion_list_databases,
        ScheduleAssistantPlugin.handle_notion_query_database,
        ScheduleAssistantPlugin.handle_notion_recent_todos,
        ScheduleAssistantPlugin.handle_notion_create_page,
        ScheduleAssistantPlugin.handle_notion_update_page,
    ):
        assert reason in await handler(plugin, **context)
    assert not plugin.notion_client.mock_calls
    plugin._ensure_services.assert_not_awaited()


@pytest.mark.asyncio
async def test_notion_tool_allows_listed_caller():
    plugin = _plugin_with_targets(["qq:10001", "other:20002"])
    plugin._ensure_services = AsyncMock()
    plugin.notion_client = AsyncMock()
    plugin.notion_client.configured_databases.return_value = []
    await ScheduleAssistantPlugin.handle_notion_list_databases(
        plugin, platform="other", user_id="20002"
    )
    plugin.notion_client.configured_databases.assert_awaited_once()
