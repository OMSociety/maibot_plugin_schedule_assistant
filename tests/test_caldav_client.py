"""CalDAV 协议层测试：假 session 返回固定 XML，不触网。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from schedule_assistant.caldav_client import CalDAVClient, CalDAVError

TZ = ZoneInfo("Asia/Shanghai")
HOME = "https://p01-caldav.icloud.com/123/calendars/"

PRINCIPAL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<D:multistatus xmlns:D="DAV:"><D:response><D:href>/123/principal/</D:href>
<D:propstat><D:prop><D:current-user-principal><D:href>/123/principal/</D:href>
</D:current-user-principal></D:prop></D:propstat></D:response></D:multistatus>"""

HOME_XML = """<?xml version="1.0" encoding="UTF-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<D:response><D:href>/123/principal/</D:href><D:propstat><D:prop>
<C:calendar-home-set><D:href>/123/calendars/</D:href></C:calendar-home-set>
</D:prop></D:propstat></D:response></D:multistatus>"""

CALENDARS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<D:response>
  <D:href>/123/calendars/</D:href>
  <D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat>
</D:response>
<D:response>
  <D:href>/123/calendars/5DDA9D91-4251-472B-95E9-049B1243F08C/</D:href>
  <D:propstat><D:prop>
    <D:displayname>&#26085;&#31243;</D:displayname>
    <D:resourcetype><D:collection/><C:calendar/></D:resourcetype>
    <C:supported-calendar-component-set><C:comp name="VEVENT"/></C:supported-calendar-component-set>
    <D:current-user-privilege-set><D:privilege><D:read/></D:privilege>
      <D:privilege><D:write/></D:privilege></D:current-user-privilege-set>
  </D:prop></D:propstat>
</D:response>
<D:response>
  <D:href>/123/calendars/308C970E-0BCB-4FBB-9E47-233DAE364F89/</D:href>
  <D:propstat><D:prop>
    <D:displayname>Reminders</D:displayname>
    <D:resourcetype><D:collection/><C:calendar/></D:resourcetype>
    <C:supported-calendar-component-set><C:comp name="VTODO"/></C:supported-calendar-component-set>
    <D:current-user-privilege-set><D:privilege><D:read/></D:privilege>
    </D:current-user-privilege-set>
  </D:prop></D:propstat>
</D:response>
<D:response>
  <D:href>/123/calendars/AAAA1111-2222-3333-4444-555566667777/</D:href>
  <D:propstat><D:prop>
    <D:displayname>&#20849;&#20139;</D:displayname>
    <D:resourcetype><D:collection/><C:calendar/></D:resourcetype>
    <C:supported-calendar-component-set><C:comp name="VEVENT"/></C:supported-calendar-component-set>
    <D:current-user-privilege-set><D:privilege><D:read/></D:privilege>
    </D:current-user-privilege-set>
  </D:prop></D:propstat>
</D:response>
</D:multistatus>"""

QUERY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<D:response><D:href>/123/calendars/x/a.ics</D:href><D:propstat><D:prop>
<D:getetag>"etag-1"</D:getetag>
<C:calendar-data>BEGIN:VCALENDAR
BEGIN:VEVENT
UID:a
SUMMARY:&#35838;&#34920;&#35;1
DTSTART;TZID=Asia/Shanghai:20261201T090000
RRULE:FREQ=DAILY;COUNT=2
END:VEVENT
END:VCALENDAR
</C:calendar-data></D:prop></D:propstat></D:response>
</D:multistatus>"""


class FakeResponse:
    def __init__(self, status: int, text: str = "", headers=None):
        self.status = status
        self._text = text
        self.headers = headers or {}

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """按 (method, url) 前缀返回预设响应，并记录全部请求。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method, url, **kwargs):
        headers = kwargs.get("headers") or {}
        self.calls.append((method, url, headers))
        for (expected_method, prefix), response in self.routes.items():
            if method == expected_method and url.startswith(prefix):
                if callable(response):
                    return response(len(self.calls))
                return response
        return FakeResponse(404, "")

    async def close(self):
        return None


def build(routes, sleeps=None) -> tuple[CalDAVClient, list[float]]:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    client = CalDAVClient(
        "u@example.com",
        "pw",
        "p01-caldav.icloud.com",
        timezone=TZ,
        session=FakeSession(routes),
        sleep=fake_sleep,
    )
    return client, delays


def run(coro):
    return asyncio.run(coro)


def discovery_routes(extra=None):
    routes = {
        ("PROPFIND", "https://p01-caldav.icloud.com/.well-known/caldav"): FakeResponse(
            207, PRINCIPAL_XML
        ),
        ("PROPFIND", "https://p01-caldav.icloud.com/123/principal/"): FakeResponse(
            207, HOME_XML
        ),
        ("PROPFIND", HOME): FakeResponse(207, CALENDARS_XML),
    }
    routes.update(extra or {})
    return routes


def test_calendars_parses_names_identifiers_and_write_privilege() -> None:
    client, _ = build(discovery_routes())
    calendars = run(client.calendars())
    by_id = {item.id.upper(): item for item in calendars}
    home = by_id["5DDA9D91-4251-472B-95E9-049B1243F08C"]
    assert home.name == "日程"
    assert home.writable and home.supports_events
    reminders = by_id["308C970E-0BCB-4FBB-9E47-233DAE364F89"]
    assert not reminders.supports_events
    shared = by_id["AAAA1111-2222-3333-4444-555566667777"]
    assert shared.supports_events and not shared.writable


def test_query_expands_recurrence_and_tags_calendar() -> None:
    client, _ = build(
        discovery_routes(
            {
                (
                    "REPORT",
                    HOME + "5DDA9D91-4251-472B-95E9-049B1243F08C/",
                ): FakeResponse(207, QUERY_XML)
            }
        )
    )
    calendars = run(client.calendars())
    home = next(item for item in calendars if item.name == "日程")
    events = run(
        client.query(
            home,
            datetime(2026, 11, 25, tzinfo=TZ),
            datetime(2026, 12, 10, tzinfo=TZ),
        )
    )
    assert [item["summary"] for item in events] == ["课表#1", "课表#1"]
    assert {item["calendar_id"] for item in events} == {home.id}
    assert [item["start"] for item in events] == [
        "2026-12-01T09:00:00+08:00",
        "2026-12-02T09:00:00+08:00",
    ]
    assert events[0]["etag"] == '"etag-1"'


def test_rate_limit_waits_then_gives_up_with_status() -> None:
    client, delays = build(
        {
            (
                "PROPFIND",
                "https://p01-caldav.icloud.com/.well-known/caldav",
            ): FakeResponse(429, "", {"Retry-After": "7"})
        }
    )
    with pytest.raises(CalDAVError) as excinfo:
        run(client.connect())
    assert excinfo.value.status == 429
    assert delays == [7.0, 7.0]


def test_write_and_delete_send_conditional_headers() -> None:
    client, _ = build(discovery_routes({("PUT", HOME): FakeResponse(201, "")}))
    calendars = run(client.calendars())
    home = next(item for item in calendars if item.name == "日程")
    run(client.save(home, "uid-1", "BEGIN:VCALENDAR"))
    headers = client._session.calls[-1][2]
    assert headers["If-None-Match"] == "*"

    run(client.save(home, "uid-1", "BEGIN:VCALENDAR", overwrite=True, etag='"e"'))
    assert client._session.calls[-1][2]["If-Match"] == '"e"'


def test_permission_denied_surfaces_status() -> None:
    client, delays = build(
        {("PROPFIND", "https://p01-caldav.icloud.com/"): FakeResponse(401, "")}
    )
    with pytest.raises(CalDAVError) as excinfo:
        run(client.connect())
    assert excinfo.value.status == 401
    assert delays == []
