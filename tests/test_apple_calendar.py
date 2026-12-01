"""Apple 日历编排层测试：CalDAV 用替身，不触网。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from schedule_assistant.apple_calendar import AppleCalendar
from schedule_assistant.caldav_client import CalendarInfo, CalDAVError

TZ = ZoneInfo("Asia/Shanghai")
HOME = CalendarInfo(id="home-uuid", name="日程", url="https://cal/home-uuid")
CLASS = CalendarInfo(id="class-uuid", name="课表", url="https://cal/class-uuid")


def run(coro):
    return asyncio.run(coro)


def event(uid: str, summary: str, start: str, occurrence: str = "", **extra) -> dict:
    return {
        "uid": uid,
        "summary": summary,
        "start": start,
        "end": start,
        "description": "",
        "all_day": False,
        "occurrence": occurrence or uid,
        "recurring": False,
        **extra,
    }


class FakeCalDAV:
    def __init__(self, calendars=None, events=None, failures=None):
        self._calendars = calendars if calendars is not None else [HOME, CLASS]
        self._events = events or {}
        self._failures = failures or {}
        self.saved: list[tuple[str, str, bool]] = []
        self.deleted: list[tuple[str, str]] = []
        self.queried: list[str] = []

    async def calendars(self, refresh: bool = False):
        return list(self._calendars)

    async def query(self, calendar, start, end):
        self.queried.append(calendar.name)
        if calendar.name in self._failures:
            raise CalDAVError(self._failures[calendar.name], 500)
        return [dict(item) for item in self._events.get(calendar.name, [])]

    async def resolve_calendar(self, ident: str = ""):
        for item in self._calendars:
            if ident and item.id.lower() == ident.lower():
                return item
        return self._calendars[0]

    async def save(self, calendar, uid, text, *, etag=None, overwrite=False):
        self.saved.append((calendar.name, uid, overwrite))
        return True

    async def delete(self, calendar, uid, etag=""):
        self.deleted.append((calendar.name, uid))
        return calendar.name == "课表"

    async def close(self):
        return None


def build(client: FakeCalDAV, **kwargs) -> AppleCalendar:
    apple = AppleCalendar(
        username="u@example.com", app_password="pw", timezone=TZ, **kwargs
    )
    apple._client = client
    return apple


def test_get_all_events_merges_calendars_and_tags_identity() -> None:
    client = FakeCalDAV(
        events={
            "日程": [event("a", "家长会", "2026-12-01T09:00:00+08:00")],
            "课表": [event("b", "数理逻辑", "2026-12-01T15:35:00+08:00")],
        }
    )
    events, issues = run(build(client).get_all_events(days=7))
    assert issues == []
    assert [item["summary"] for item in events] == ["家长会", "数理逻辑"]
    assert [item["calendar_id"] for item in events] == ["home-uuid", "class-uuid"]
    assert client.queried == ["日程", "课表"]


def test_calendar_failure_is_reported_as_issue_and_keeps_other_results() -> None:
    client = FakeCalDAV(
        events={"日程": [event("a", "家长会", "2026-12-01T09:00:00+08:00")]},
        failures={"课表": "服务器错误 500"},
    )
    events, issues = run(build(client).get_all_events(days=7))
    assert [item["summary"] for item in events] == ["家长会"]
    assert issues == ["课表: 服务器错误 500"]


def test_results_are_cached_between_rounds() -> None:
    client = FakeCalDAV(
        events={"日程": [event("a", "家长会", "2026-12-01T09:00:00+08:00")]}
    )
    apple = build(client)
    run(apple.get_all_events(days=7))
    run(apple.get_all_events(days=7))
    assert client.queried == ["日程", "课表"]


def test_webcal_404_is_an_issue_not_an_empty_calendar() -> None:
    class Response:
        status = 404
        content = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def read(self):
            return b""

    class Session:
        def get(self, url, headers=None, allow_redirects=True):
            return Response()

        async def close(self):
            return None

    apple = AppleCalendar(
        username="u@example.com",
        app_password="pw",
        webcal_urls=["webcal://example.com/holidays.ics"],
        timezone=TZ,
        session=Session(),
    )
    apple._client = FakeCalDAV(events={})
    _, issues = run(apple.get_all_events(days=7))
    assert issues and "HTTP 404" in issues[0]


def test_webcal_reads_events_from_a_valid_feed() -> None:
    day = (datetime.now(TZ) + timedelta(days=1)).strftime("%Y%m%d")
    feed = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:holiday-1\r\n"
        f"SUMMARY:国庆节\r\nDTSTART;VALUE=DATE:{day}\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()

    class Content:
        async def read(self, limit: int = -1):
            return feed

    class Response:
        status = 200
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def get(self, url, headers=None, allow_redirects=True):
            return Response()

        async def close(self):
            return None

    apple = AppleCalendar(
        username="u@example.com",
        app_password="pw",
        webcal_urls=["webcal://example.com/holidays.ics"],
        timezone=TZ,
        session=Session(),
    )
    apple._client = FakeCalDAV(events={})
    events, issues = run(apple.get_all_events(days=7))
    assert issues == []
    assert [item["summary"] for item in events] == ["国庆节"]
    assert events[0]["calendar_id"] == "webcal://example.com/holidays.ics"


def test_unsafe_webcal_urls_are_refused() -> None:
    apple = AppleCalendar(username="u", app_password="p", timezone=TZ)
    assert not apple._is_safe_webcal_url("webcal://127.0.0.1/x.ics")
    assert not apple._is_safe_webcal_url("webcal://192.168.1.10/x.ics")
    assert not apple._is_safe_webcal_url("file:///etc/passwd")
    assert apple._is_safe_webcal_url("webcal://example.com/x.ics")


def test_create_event_rejects_empty_uid_and_uses_resolved_calendar() -> None:
    client = FakeCalDAV()
    apple = build(client, calendar_id="class-uuid")
    assert run(apple.create_event(summary="x", start=datetime_stub(), uid="")) is None
    uid = run(apple.create_event(summary="读书会", start=datetime_stub()))
    assert uid
    assert client.saved == [("课表", uid, False)]


def test_create_event_marks_update_when_uid_is_given() -> None:
    client = FakeCalDAV()
    apple = build(client)
    assert (
        run(apple.create_event(summary="读书会", start=datetime_stub(), uid="keep-me"))
        == "keep-me"
    )
    assert client.saved == [("日程", "keep-me", True)]


def test_create_event_refuses_read_only_calendar() -> None:
    read_only = CalendarInfo(id="ro", name="共享", url="https://cal/ro", writable=False)
    client = FakeCalDAV(calendars=[read_only])
    apple = build(client, calendar_id="ro")
    assert run(apple.create_event(summary="x", start=datetime_stub())) is None
    assert client.saved == []


def test_delete_event_tries_every_writable_calendar_until_it_hits() -> None:
    client = FakeCalDAV()
    apple = build(client)
    assert run(apple.delete_event("uid-1")) is True
    assert client.deleted == [("日程", "uid-1"), ("课表", "uid-1")]


def test_delete_event_with_unknown_uid_returns_false() -> None:
    client = FakeCalDAV()
    apple = build(client)
    assert run(apple.delete_event("")) is False
    assert client.deleted == []


def datetime_stub():
    return datetime_param()


def datetime_param():
    from datetime import datetime

    return datetime(2026, 12, 1, 9, 0, tzinfo=TZ)
