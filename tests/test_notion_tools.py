"""Notion 工具的权限闸门与输出文本。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from schedule_assistant.tools import notion_tools

CALLER = {"platform": "qq", "user_id": "10001"}
PROPERTIES = {
    "内容": {"name": "内容", "type": "title"},
    "进度": {
        "name": "进度",
        "type": "status",
        "status": {"options": [{"name": "未开始", "group": "To-do"}]},
    },
}


class FakeClient:
    def __init__(self):
        self.calls: list[tuple] = []

    def handle_for(self, key):
        return key or "db-1"

    async def configured_databases(self):
        return [
            {
                "label": "事务",
                "handle": "db-1",
                "title": "事务",
                "database_id": "db-1",
                "data_sources": ["ds-1"],
                "properties": PROPERTIES,
            }
        ]

    async def describe(self, handle):
        return {"title": "事务", "properties": PROPERTIES}

    async def query(self, handle, *, filter=None, sorts=None, limit=None):
        self.calls.append(("query", handle, filter, sorts, limit))
        return [
            {
                "id": "page-1",
                "properties": {
                    "内容": {"type": "title", "title": [{"plain_text": "写开题"}]},
                    "进度": {"type": "status", "status": {"name": "未开始"}},
                },
            }
        ]

    async def recent_todos(self, handle="", *, limit=None, include_completed=False):
        self.calls.append(("recent", handle, limit, include_completed))
        return [
            {
                "page_id": "page-1",
                "db_name": "事务",
                "title": "写开题",
                "status": "未开始",
                "ddl": "2026-12-01",
                "url": "https://notion.so/x",
                "edited": "2026-11-05T00:00:00.000Z",
            },
            {
                "page_id": "page-9",
                "db_name": "事务",
                "title": "没截止的",
                "status": "",
                "ddl": "",
                "url": "https://notion.so/y",
                "edited": "2026-11-01T00:00:00.000Z",
            },
        ]

    async def create_page(self, handle, properties):
        self.calls.append(("create", handle, properties))
        return {
            "id": "page-2",
            "properties": {
                "内容": {"type": "title", "title": [{"plain_text": "新条目"}]},
            },
        }

    async def update_page(self, page_id, *, properties=None, archive=None):
        self.calls.append(("update", page_id, properties, archive))
        return {"id": page_id, "in_trash": bool(archive)}


def make_plugin(client=None):
    return SimpleNamespace(
        _ensure_services=AsyncMock(),
        config=SimpleNamespace(basic=SimpleNamespace(user_ids=["qq:10001"])),
        ctx=SimpleNamespace(
            logger=SimpleNamespace(
                warning=lambda *a, **k: None, exception=lambda *a, **k: None
            )
        ),
        notion_client=client,
    )


def run(coro):
    return asyncio.run(coro)


def test_guard_rejects_unlisted_session_and_missing_client():
    plugin = make_plugin(FakeClient())
    unlisted = {"platform": "qq", "user_id": "20002"}
    assert run(notion_tools.list_databases(plugin, context=unlisted)) == (
        notion_tools.TOOL_NOT_ENABLED
    )

    empty = make_plugin(None)
    assert run(notion_tools.list_databases(empty, context=CALLER)) == (
        notion_tools.NOTION_DISABLED
    )


def test_list_databases_renders_schema_lines():
    text = run(
        notion_tools.list_databases(
            make_plugin(FakeClient()), with_schema=True, context=CALLER
        )
    )
    assert "共 1 个已配置的 Notion 数据库" in text
    assert "data_source=ds-1" in text
    assert "进度" in text and "未开始" in text


def test_query_database_passes_filter_and_clamps_limit():
    client = FakeClient()
    text = run(
        notion_tools.query_database(
            make_plugin(client),
            "事务",
            '{"property": "进度", "equals": "未开始"}',
            '[{"property": "截止日", "direction": "ascending"}]',
            999,
            CALLER,
        )
    )
    assert "查询到 1 条" in text and "写开题" in text and "id=page-1" in text
    kind, handle, filter_spec, sorts, limit = client.calls[0]
    assert kind == "query" and handle == "事务"
    assert filter_spec == {"property": "进度", "equals": "未开始"}
    assert sorts == [{"property": "截止日", "direction": "ascending"}]
    assert limit == notion_tools.MAX_LIMIT


def test_recent_todos_lists_rows_and_clamps_limit():
    client = FakeClient()
    text = run(notion_tools.recent_todos(make_plugin(client), "", 999, True, CALLER))
    assert "最近 2 条待办（按最近修改倒序）" in text
    assert "1. 写开题（2026-12-01 | 未开始 | 事务，id=page-1）" in text
    assert "2. 没截止的（无截止 | 事务，id=page-9）" in text
    kind, handle, limit, include_completed = client.calls[0]
    assert kind == "recent" and handle == ""
    assert limit == notion_tools.MAX_RECENT and include_completed is True


def test_create_and_update_page_report_ids():
    client = FakeClient()
    plugin = make_plugin(client)
    created = run(notion_tools.create_page(plugin, "事务", {"内容": "新条目"}, CALLER))
    assert "新建页面：新条目" in created and "id=page-2" in created

    updated = run(
        notion_tools.update_page(plugin, "page-2", {"进度": "进行中"}, None, CALLER)
    )
    assert updated == "已更新页面（id=page-2），属性：进度"

    archived = run(notion_tools.update_page(plugin, "page-2", None, True, CALLER))
    assert archived == "已归档页面（id=page-2），归档状态"
    assert run(notion_tools.update_page(plugin, "", None, None, CALLER)) == (
        "请提供 page_id；可以用 notion_query_database 查到"
    )
