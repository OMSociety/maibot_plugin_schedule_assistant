"""Notion 层测试：注入假 session 与假时钟，不产生任何真实网络请求。"""

import asyncio
import json
from zoneinfo import ZoneInfo

import pytest

from schedule_assistant.notion_client import API_BASE, NotionClient, NotionError
from schedule_assistant.notion_props import (
    NotionValueError,
    complete_options,
    date_property,
    describe_lines,
    find_property,
    option_names,
    property_payload,
    property_text,
    status_property,
    title_property,
    type_of,
)

TZ = ZoneInfo("Asia/Shanghai")
DB_ID = "11111111222233334444555566667777"
DS_ID = "88888888999900001111222233334444"
DB_DASHED = "11111111-2222-3333-4444-555566667777"
DS_DASHED = "88888888-9999-0000-1111-222233334444"


def rich(text):
    return [{"type": "text", "plain_text": text, "text": {"content": text}}]


def status_schema(name, options, groups):
    by_name = {option: f"id-{option}" for option in options}
    return {
        "id": "st",
        "name": name,
        "type": "status",
        "status": {
            "options": [
                {"id": by_name[option], "name": option, "color": "default"}
                for option in options
            ],
            "groups": [
                {
                    "id": f"g-{group}",
                    "name": group,
                    "option_ids": [by_name[o] for o in members],
                }
                for group, members in groups.items()
            ],
        },
    }


SCHEMA = {
    "内容": {"id": "t", "type": "title", "title": {}},
    "进度": status_schema(
        "进度",
        ["未开始", "已搁置", "进行中", "已完成"],
        {
            "To-do": ["未开始", "已搁置"],
            "In progress": ["进行中"],
            "Complete": ["已完成"],
        },
    ),
    "截止日": {"id": "d", "type": "date", "date": {}},
    "优先级": {
        "id": "p",
        "type": "select",
        "select": {"options": [{"id": "o1", "name": "低"}, {"id": "o2", "name": "高"}]},
    },
    "分类": {
        "id": "c",
        "type": "multi_select",
        "multi_select": {
            "options": [{"id": "m1", "name": "作业"}, {"id": "m2", "name": "论文"}]
        },
    },
    "估算": {"id": "n", "type": "number", "number": {}},
}


def page(
    page_id,
    title,
    status="未开始",
    ddl=None,
    url="https://notion.so/x",
    edited="2026-11-02T00:00:00.000Z",
):
    return {
        "id": page_id,
        "url": url,
        "created_time": "2026-11-01T00:00:00.000Z",
        "last_edited_time": edited,
        "properties": {
            "内容": {"type": "title", "title": rich(title)},
            "进度": {"type": "status", "status": {"name": status} if status else None},
            "截止日": {"type": "date", "date": {"start": ddl} if ddl else None},
        },
    }


class FakeClock:
    def __init__(self, start=1000.0):
        self.value = start

    def __call__(self):
        return self.value

    async def sleep(self, seconds):
        self.value += float(seconds or 0)


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status = status
        self._body = {} if body is None else body
        self.headers = headers or {}

    async def text(self):
        return json.dumps(self._body, ensure_ascii=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, json=None, timeout=None):
        path = url.split(f"{API_BASE}/", 1)[-1]
        self.calls.append({"method": method.upper(), "path": path, "payload": json})
        entry = None
        for (rmethod, rpath), value in self.routes.items():
            if rmethod == method.upper() and path.startswith(rpath):
                entry = value
                break
        if entry is None:
            return FakeResponse(
                404,
                {"code": "object_not_found", "message": f"没有路由 {method} {path}"},
            )
        if callable(entry):
            entry = entry(json)
        return entry

    async def close(self):
        return None


def build(routes, *, databases=None, clock=None, **kwargs):
    clock = clock or FakeClock()
    session = FakeSession(routes)
    client = NotionClient(
        api_key="ntn_test",
        databases=databases if databases is not None else [("事务", DB_ID)],
        timezone=TZ,
        session=session,
        sleep=clock.sleep,
        clock=clock,
        **kwargs,
    )
    return client, session, clock


def base_routes():
    return {
        ("GET", f"databases/{DB_DASHED}"): FakeResponse(
            200,
            {
                "id": DB_DASHED,
                "title": rich("事务"),
                "data_sources": [{"id": DS_DASHED, "name": "事务"}],
            },
        ),
        ("GET", f"data_sources/{DS_DASHED}"): FakeResponse(
            200, {"id": DS_DASHED, "title": rich("事务"), "properties": SCHEMA}
        ),
    }


def run(coro):
    return asyncio.run(coro)


# ── 库解析与 schema ────────────────────────────────────────


def test_describe_reads_schema_through_data_source_and_caches_it():
    client, session, _ = build(base_routes())
    info = run(client.describe(DB_ID))

    assert info["title"] == "事务"
    assert info["data_sources"] == [DS_DASHED]
    assert info["properties"]["进度"]["name"] == "进度"
    assert [call["path"] for call in session.calls] == [
        f"databases/{DB_DASHED}",
        f"data_sources/{DS_DASHED}",
    ]

    run(client.describe(DB_ID))
    assert len(session.calls) == 2


def test_describe_falls_back_when_given_a_data_source_id():
    routes = {
        ("GET", f"databases/{DS_DASHED}"): FakeResponse(
            404, {"code": "object_not_found", "message": "not a database"}
        ),
        ("GET", f"data_sources/{DS_DASHED}"): FakeResponse(
            200,
            {
                "id": DS_DASHED,
                "title": rich("阅读"),
                "parent": {"type": "database_id", "database_id": DB_DASHED},
                "properties": {"书目": {"id": "b", "type": "title", "title": {}}},
            },
        ),
    }
    client, _, _ = build(routes, databases=[("阅读", DS_ID)])
    info = run(client.describe(DS_ID))

    assert info["title"] == "阅读"
    assert list(info["properties"]) == ["书目"]


def test_permission_error_explains_token_scope():
    routes = {
        ("GET", f"databases/{DB_DASHED}"): FakeResponse(
            403, {"code": "unauthorized", "message": "Insufficient permissions"}
        )
    }
    client, _, _ = build(routes)
    with pytest.raises(NotionError) as excinfo:
        run(client.describe(DB_ID))

    assert excinfo.value.status == 403
    assert "工作区" in str(excinfo.value)


# ── 查询 ──────────────────────────────────────────────────


def test_query_paginates_and_normalizes_pages():
    seen = {"query": 0}

    def handler(payload):
        seen["query"] += 1
        if seen["query"] == 1:
            return FakeResponse(
                200,
                {
                    "results": [page("p1", "第一页", ddl="2026-03-11")],
                    "has_more": True,
                    "next_cursor": "cursor-1",
                },
            )
        return FakeResponse(200, {"results": [page("p2", "第二页")], "has_more": False})

    routes = base_routes()
    routes[("POST", f"data_sources/{DS_DASHED}/query")] = handler
    client, session, _ = build(routes)
    rows = run(client.query(DB_ID))

    assert [row["id"] for row in rows] == ["p1", "p2"]
    assert rows[0]["url"] == "https://notion.so/x"
    queries = [call for call in session.calls if call["path"].endswith("/query")]
    assert queries[0]["payload"]["page_size"] == 100
    assert "start_cursor" not in queries[0]["payload"]
    assert queries[1]["payload"]["start_cursor"] == "cursor-1"


def test_query_compiles_compact_filter_and_sorts():
    routes = base_routes()
    routes[("POST", f"data_sources/{DS_DASHED}/query")] = FakeResponse(
        200, {"results": [], "has_more": False}
    )
    client, session, _ = build(routes)
    run(
        client.query(
            DB_ID,
            filter={
                "and": [
                    {"property": "进度", "does_not_equal": "已完成"},
                    {
                        "or": [
                            {"property": "截止日", "is_empty": True},
                            {"property": "截止日", "on_or_before": "2026-03-11"},
                        ]
                    },
                ]
            },
            sorts=[{"property": "截止日", "direction": "descending"}],
        )
    )
    payload = [call for call in session.calls if call["path"].endswith("/query")][0][
        "payload"
    ]
    assert payload["filter"] == {
        "and": [
            {"property": "进度", "status": {"does_not_equal": "已完成"}},
            {
                "or": [
                    {"property": "截止日", "date": {"is_empty": True}},
                    {"property": "截止日", "date": {"on_or_before": "2026-03-11"}},
                ]
            },
        ]
    }
    assert payload["sorts"] == [{"property": "截止日", "direction": "descending"}]


def test_build_filter_maps_operators_per_type():
    client, _, _ = build(base_routes())
    compiled = client.build_filter(
        SCHEMA,
        {
            "and": [
                {"property": "估算", "greater_than": "2"},
                {"property": "优先级", "equals": "高"},
                {"property": "内容", "contains": "开题"},
            ]
        },
    )
    assert compiled == {
        "and": [
            {"property": "估算", "number": {"greater_than": 2}},
            {"property": "优先级", "select": {"equals": "高"}},
            {"property": "内容", "title": {"contains": "开题"}},
        ]
    }


def test_build_filter_rejects_unknown_property_and_operator():
    client, _, _ = build(base_routes())
    with pytest.raises(NotionValueError) as unknown:
        client.build_filter(SCHEMA, {"property": "不存在", "equals": "x"})
    assert "进度" in str(unknown.value)

    with pytest.raises(NotionValueError) as wrong_op:
        client.build_filter(SCHEMA, {"property": "进度", "greater_than": 1})
    assert "does_not_equal" in str(wrong_op.value)


# ── 写入 ──────────────────────────────────────────────────


def test_create_page_posts_to_data_source_parent_and_requires_a_title():
    routes = base_routes()
    routes[("POST", "pages")] = FakeResponse(200, page("new", "写开题报告"))
    client, session, _ = build(routes)

    with pytest.raises(NotionValueError) as excinfo:
        run(client.create_page(DB_ID, {"截止日": "2026/3/11"}))
    assert "内容" in str(excinfo.value)

    result = run(
        client.create_page(
            DB_ID, {"内容": "写开题报告", "截止日": "2026/3/11", "优先级": "高"}
        )
    )
    assert result["id"] == "new"
    payload = [call for call in session.calls if call["method"] == "POST"][0]["payload"]
    assert payload["parent"] == {"type": "data_source_id", "data_source_id": DS_DASHED}
    assert payload["properties"] == {
        "内容": {"title": [{"text": {"content": "写开题报告"}}]},
        "截止日": {"date": {"start": "2026-03-11"}},
        "优先级": {"select": {"name": "高"}},
    }


def test_update_page_encodes_with_parent_schema_and_archives_with_in_trash():
    routes = base_routes()
    routes[("GET", f"pages/{DB_DASHED}")] = FakeResponse(
        200,
        {
            "id": DB_DASHED,
            "parent": {"type": "data_source_id", "data_source_id": DS_DASHED},
        },
    )
    routes[("PATCH", f"pages/{DB_DASHED}")] = FakeResponse(
        200, {"id": DB_DASHED, "in_trash": True}
    )
    client, session, _ = build(routes)
    result = run(
        client.update_page(DB_DASHED, properties={"进度": "已完成"}, archive=True)
    )

    assert result["in_trash"] is True
    payload = [call for call in session.calls if call["method"] == "PATCH"][0][
        "payload"
    ]
    assert payload == {
        "properties": {"进度": {"status": {"name": "已完成"}}},
        "in_trash": True,
    }


# ── 重试 ──────────────────────────────────────────────────


def test_rate_limit_waits_for_retry_after_then_gives_up_after_attempts():
    counters = {"n": 0}

    def retry_once(payload):
        counters["n"] += 1
        if counters["n"] == 1:
            return FakeResponse(
                429, {"code": "rate_limited"}, headers={"Retry-After": "2"}
            )
        return FakeResponse(200, {"results": [], "has_more": False})

    routes = base_routes()
    routes[("POST", f"data_sources/{DS_DASHED}/query")] = retry_once
    client, _, clock = build(routes)
    assert run(client.query(DB_ID)) == []
    assert counters["n"] == 2
    assert clock.value >= 1002

    always_limited = base_routes()
    always_limited[("POST", f"data_sources/{DS_DASHED}/query")] = FakeResponse(
        429, {"code": "rate_limited"}, headers={"Retry-After": "1"}
    )
    limited, session, _ = build(always_limited)
    with pytest.raises(NotionError) as excinfo:
        run(limited.query(DB_ID))
    assert "429" in str(excinfo.value)
    assert len([c for c in session.calls if c["path"].endswith("/query")]) == 3


# ── 播报适配 ──────────────────────────────────────────────


def pending_routes(results, captured=None):
    routes = base_routes()

    def handler(payload):
        if captured is not None:
            captured.append(payload)
        return FakeResponse(200, {"results": results, "has_more": False})

    routes[("POST", f"data_sources/{DS_DASHED}/query")] = handler
    return routes


def test_pending_tasks_filters_statuses_and_sorts_by_due_date():
    captured = []
    results = [
        page("late", "晚的", ddl="2026-03-20"),
        page("no-due", "没截止", ddl=None),
        page("early", "早的", ddl="2026-03-12"),
        page("done", "已完成的", status="已完成", ddl="2026-03-11"),
        page("paused", "搁置的", status="已搁置", ddl="2026-03-11"),
    ]
    client, _, _ = build(
        pending_routes(results, captured),
        ignored_statuses=["已完成", "已搁置"],
    )
    rows = run(client.pending_tasks())

    assert [row["page_id"] for row in rows] == ["early", "late", "no-due"]
    assert rows[0] == {
        "page_id": "early",
        "db_name": "事务",
        "title": "早的",
        "status": "未开始",
        "ddl": "2026-03-12",
        "url": "https://notion.so/x",
    }
    payload = captured[0]
    assert payload["sorts"] == [{"property": "截止日", "direction": "ascending"}]
    conditions = payload["filter"]["and"]
    assert {"property": "进度", "status": {"does_not_equal": "已搁置"}} in conditions
    date_condition = next(item for item in conditions if "or" in item)
    assert len(date_condition["or"][1]["date"]["on_or_before"]) == 10


def test_recent_todos_skips_completed_unless_asked_and_sorts_by_edited():
    captured = []
    results = [
        page("late", "晚的", ddl="2026-03-20", edited="2026-11-02T00:00:00.000Z"),
        page("early", "早的", ddl="2026-03-12", edited="2026-11-01T00:00:00.000Z"),
        page(
            "done",
            "已完成",
            status="已完成",
            ddl="2026-03-11",
            edited="2026-11-05T00:00:00.000Z",
        ),
        page(
            "paused",
            "搁置",
            status="已搁置",
            ddl="2026-03-11",
            edited="2026-11-03T00:00:00.000Z",
        ),
    ]
    client, _, _ = build(
        pending_routes(results, captured), ignored_statuses=["已完成", "已搁置"]
    )

    rows = run(client.recent_todos(limit=5))
    assert [row["page_id"] for row in rows] == ["early", "late"]
    assert rows[0]["edited"] == "2026-11-01T00:00:00.000Z"
    assert captured[0]["filter"] == {
        "and": [
            {"property": "进度", "status": {"does_not_equal": "已完成"}},
            {"property": "进度", "status": {"does_not_equal": "已搁置"}},
        ]
    }

    captured.clear()
    rows = run(client.recent_todos(limit=5, include_completed=True))
    assert [row["page_id"] for row in rows] == ["done", "paused", "late", "early"]
    assert "filter" not in captured[0]
    assert captured[0]["sorts"] == [
        {"timestamp": "last_edited_time", "direction": "descending"}
    ]


def test_pending_tasks_reports_failure_caches_and_invalidates():
    broken = base_routes()
    broken[("POST", f"data_sources/{DS_DASHED}/query")] = FakeResponse(
        500, {"code": "internal_server_error", "message": "boom"}
    )
    failing, _, _ = build(broken)
    assert run(failing.pending_tasks()) is None

    working = pending_routes([page("p1", "事项", ddl="2026-03-12")])
    client, session, _ = build(working)
    run(client.pending_tasks())
    run(client.pending_tasks())
    assert len([c for c in session.calls if c["path"].endswith("/query")]) == 1

    client.invalidate()
    run(client.pending_tasks())
    assert len([c for c in session.calls if c["path"].endswith("/query")]) == 2


# ── 属性编解码（纯函数） ──────────────────────────────────


def test_find_property_and_schema_helpers():
    assert type_of(SCHEMA["进度"]) == "status"
    assert find_property(SCHEMA, "进度")[0] == "进度"
    assert find_property(SCHEMA, "t")[0] == "内容"
    assert find_property(SCHEMA, "  截止日 ")[0] == "截止日"
    assert find_property(SCHEMA, "不存在") is None
    assert title_property(SCHEMA) == "内容"
    assert status_property(SCHEMA)[0] == "进度"
    assert date_property(SCHEMA) == "截止日"
    assert complete_options(SCHEMA["进度"]) == {"已完成"}
    assert option_names(SCHEMA["优先级"]) == ["低", "高"]

    select_only = {"状态": {"type": "select", "select": {"options": [{"name": "x"}]}}}
    assert status_property(select_only)[0] == "状态"
    assert status_property({"数值": {"type": "number", "number": {}}}) is None


def test_describe_lines_lists_status_options_not_group_names():
    lines = describe_lines(SCHEMA)
    status_line = next(line for line in lines if line.startswith("进度 "))
    assert "未开始" in status_line and "已完成" in status_line
    assert "分组" not in status_line and "Complete" not in status_line
    assert "内容 (title)" in lines


def test_status_payload_names_the_group_that_was_mistaken_for_an_option():
    with pytest.raises(NotionValueError) as excinfo:
        property_payload(SCHEMA["进度"], "Complete")
    message = str(excinfo.value)
    assert "状态分组名" in message and "已完成" in message


def test_property_text_renders_page_values():
    assert property_text({"type": "title", "title": rich("写开题报告")}) == "写开题报告"
    assert property_text({"type": "status", "status": {"name": "进行中"}}) == "进行中"
    assert (
        property_text(
            {
                "type": "multi_select",
                "multi_select": [{"name": "作业"}, {"name": "论文"}],
            }
        )
        == "作业、论文"
    )
    assert property_text({"type": "number", "number": 3.0}) == "3"
    assert property_text({"type": "number", "number": 2.5}) == "2.5"
    assert (
        property_text(
            {
                "type": "date",
                "date": {
                    "start": "2026-03-11T09:00:00+08:00",
                    "end": "2026-03-12T10:00:00+08:00",
                },
            }
        )
        == "2026-03-11 09:00 ~ 2026-03-12 10:00"
    )
    assert (
        property_text({"type": "people", "people": [{"name": "张三"}, {"id": "u2"}]})
        == "张三、u2"
    )
    assert (
        property_text({"type": "formula", "formula": {"type": "number", "number": 4.0}})
        == "4"
    )
    assert property_text({"type": "unknown", "unknown": 1}) == ""


def test_property_payload_encodes_common_types():
    assert property_payload(SCHEMA["内容"], "写开题报告") == {
        "title": [{"text": {"content": "写开题报告"}}]
    }
    assert property_payload(SCHEMA["内容"], None) == {"title": []}
    long_text = "字" * 2500
    chunks = property_payload(
        {"name": "备注", "type": "rich_text", "rich_text": {}}, long_text
    )["rich_text"]
    assert [len(item["text"]["content"]) for item in chunks] == [2000, 500]

    assert property_payload(SCHEMA["优先级"], "低") == {"select": {"name": "低"}}
    assert property_payload(SCHEMA["优先级"], "") == {"select": None}
    assert property_payload(SCHEMA["进度"], "进行中") == {"status": {"name": "进行中"}}
    assert property_payload(SCHEMA["分类"], "作业、论文") == {
        "multi_select": [{"name": "作业"}, {"name": "论文"}]
    }
    assert property_payload(SCHEMA["估算"], "3") == {"number": 3}
    assert property_payload(SCHEMA["估算"], None) == {"number": None}
    assert property_payload(
        {"name": "完成", "type": "checkbox", "checkbox": {}}, "是"
    ) == {"checkbox": True}

    with pytest.raises(NotionValueError) as excinfo:
        property_payload(SCHEMA["优先级"], "紧急")
    assert "低" in str(excinfo.value) and "紧急" in str(excinfo.value)
    with pytest.raises(NotionValueError):
        property_payload(SCHEMA["估算"], "很多")


def test_property_payload_normalizes_dates():
    date_schema = SCHEMA["截止日"]
    assert property_payload(date_schema, "2026/3/11") == {
        "date": {"start": "2026-03-11"}
    }
    assert property_payload(date_schema, "2026-03-11 ~ 2026-03-15") == {
        "date": {"start": "2026-03-11", "end": "2026-03-15"}
    }
    assert property_payload(date_schema, "2026-03-11 至 2026-03-15") == {
        "date": {"start": "2026-03-11", "end": "2026-03-15"}
    }
    assert property_payload(date_schema, None) == {"date": None}
    with pytest.raises(NotionValueError):
        property_payload(date_schema, "下周三")


def test_property_payload_refuses_read_only_types():
    for kind in ("formula", "rollup", "created_time", "unique_id", "button"):
        schema = {"计算": {"name": "计算", "type": kind, kind: {}}}
        with pytest.raises(NotionValueError) as excinfo:
            property_payload(schema["计算"], "x")
        assert "「计算」" in str(excinfo.value)
