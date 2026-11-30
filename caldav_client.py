"""CalDAV 协议层：发现、列日历、按时间窗查询、写入与删除。

只负责 HTTP 与 XML，事件正文交给 ``ical`` 解析。所有请求共用一条
``aiohttp`` 连接，遇到 429/5xx 按 ``Retry-After`` 或指数间隔退避。
"""

from __future__ import annotations

import asyncio
import base64
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any, Callable, Protocol
from urllib.parse import urljoin

import aiohttp

from . import ical

REQUEST_TIMEOUT = 30
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER = 30
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
HOSTS = ("caldav.icloud.com", "caldav.icloud.com.cn")

NS = {
    "D": "DAV:",
    "C": "urn:ietf:params:xml:ns:caldav",
    "CS": "http://calendarserver.org/ns/",
}
_PROP_PRINCIPAL = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<D:propfind xmlns:D="DAV:"><D:prop><D:current-user-principal/>'
    "</D:prop></D:propfind>"
)
_PROP_HOME = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
    "<D:prop><C:calendar-home-set/></D:prop></D:propfind>"
)
_PROP_CALENDARS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<D:propfind xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" '
    'xmlns:CS="http://calendarserver.org/ns/"><D:prop>'
    "<D:displayname/><D:resourcetype/><D:current-user-privilege-set/>"
    "<C:supported-calendar-component-set/><CS:getctag/>"
    "</D:prop></D:propfind>"
)


class CalDAVError(Exception):
    """CalDAV 请求失败，消息可直接展示给用户。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass
class CalendarInfo:
    """一个可用的日历集合。"""

    id: str
    name: str
    url: str
    writable: bool = True
    supports_events: bool = True


class _SessionLike(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> Any: ...

    def close(self) -> Any: ...


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(node: ET.Element, *path: str) -> str:
    found = node.find("/".join(path), NS)
    return (found.text or "").strip() if found is not None and found.text else ""


def _hrefs_and_bodies(xml_text: str) -> list[tuple[str, str, str]]:
    """从 multistatus 中取出 (href, etag, calendar-data)。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    rows: list[tuple[str, str, str]] = []
    for response in root:
        if _local(response.tag) != "response":
            continue
        href = ""
        etag = ""
        body = ""
        for child in response.iter():
            name = _local(child.tag)
            if name == "href" and not href and child.text:
                href = child.text.strip()
            elif name == "getetag" and child.text:
                etag = child.text.strip()
            elif name == "calendar-data" and child.text:
                body = child.text
        if href:
            rows.append((href, etag, body))
    return rows


class CalDAVClient:
    """iCloud CalDAV 客户端。"""

    def __init__(
        self,
        username: str,
        password: str,
        host: str = "",
        *,
        timezone: tzinfo | None = None,
        logger: Any = None,
        session: _SessionLike | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self._username = (username or "").strip()
        self._password = password or ""
        self._hosts = [host.strip()] if (host or "").strip() else []
        for candidate in HOSTS:
            if candidate not in self._hosts:
                self._hosts.append(candidate)
        self._tz = timezone
        self._log = logger
        self._session = session
        self._owns_session = session is None
        self._sleep = sleep
        self._entry = ""
        self._principal = ""
        self._home = ""
        self._calendars: dict[str, CalendarInfo] = {}
        self._calendar_cache: list[CalendarInfo] | None = None
        self._lock = asyncio.Lock()

    # ---------- 基础 ----------

    @property
    def home_url(self) -> str:
        return self._home

    def _auth(self) -> dict[str, str]:
        token = base64.b64encode(f"{self._username}:{self._password}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    async def _get_session(self) -> _SessionLike:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            )
        return self._session

    def _delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), MAX_RETRY_AFTER)
            except ValueError:
                pass
        return float(2**attempt)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body: str | None = None,
        depth: str | None = None,
        headers: dict[str, str] | None = None,
        allow: tuple[int, ...] = (200, 201, 204, 207),
    ) -> tuple[int, str, dict[str, str]]:
        session = await self._get_session()
        merged: dict[str, str] = {"Authorization": self._auth()["Authorization"]}
        if body is not None:
            merged["Content-Type"] = "application/xml; charset=utf-8"
        if depth is not None:
            merged["Depth"] = depth
        merged["User-Agent"] = "astrbot-plugin-schedule-assistant"
        merged.update(headers or {})

        last_error = "请求失败"
        last_status = 0
        for attempt in range(MAX_ATTEMPTS):
            try:
                async with session.request(
                    method,
                    url,
                    data=body.encode("utf-8") if body is not None else None,
                    headers=merged,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                    allow_redirects=False,
                ) as response:
                    text = await response.text()
                    if response.status in allow:
                        return response.status, text, dict(response.headers)
                    if response.status in (429, 503):
                        if attempt + 1 < MAX_ATTEMPTS:
                            await self._sleep(
                                self._delay(
                                    attempt, response.headers.get("Retry-After")
                                )
                            )
                            continue
                        raise CalDAVError("请求过于频繁，稍后再试", response.status)
                    if response.status >= 500:
                        if attempt + 1 < MAX_ATTEMPTS:
                            await self._sleep(self._delay(attempt, None))
                            continue
                        raise CalDAVError(
                            f"服务器错误 {response.status}", response.status
                        )
                    return response.status, text, dict(response.headers)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error, last_status = f"网络请求失败: {exc}", 0
                if attempt + 1 < MAX_ATTEMPTS:
                    await self._sleep(self._delay(attempt, None))
        raise CalDAVError(last_error, last_status)

    # ---------- 发现 ----------

    async def connect(self) -> None:
        """定位 principal 与 calendar-home。"""
        async with self._lock:
            if self._home:
                return
            errors: list[str] = []
            for host in self._hosts:
                for path in ("/.well-known/caldav", "/"):
                    entry = f"https://{host}{path}"
                    try:
                        status, text, headers = await self._request(
                            "PROPFIND", entry, body=_PROP_PRINCIPAL, depth="0"
                        )
                    except CalDAVError as exc:
                        if exc.status in (401, 403, 429):
                            raise
                        errors.append(f"{entry}: {exc}")
                        continue
                    if status in (401, 403):
                        raise CalDAVError(
                            f"{entry}: HTTP {status}（账号或应用专用密码有问题）",
                            status,
                        )
                    if status not in (200, 207):
                        errors.append(f"{entry}: HTTP {status}")
                        continue
                    self._entry = entry
                    principal = self._extract_first(text, "current-user-principal")
                    if not principal:
                        root = (headers.get("Location") or entry).rstrip("/")
                        principal = root + "/../principal/"
                    self._principal = urljoin(entry, principal)
                    try:
                        await self._resolve_home()
                    except CalDAVError as exc:
                        errors.append(f"{self._principal}: {exc}")
                        continue
                    if self._log is not None:
                        self._log.info(f"[CalDAV] 已连接: {entry} (home={self._home})")
                    return
            raise CalDAVError("；".join(errors) or "无法连接 iCloud 日历")

    async def _resolve_home(self) -> None:
        status, text, _ = await self._request(
            "PROPFIND", self._principal, body=_PROP_HOME, depth="0"
        )
        home = self._extract_first(text, "calendar-home-set")
        if not home:
            raise CalDAVError(f"账号未返回 calendar-home-set（HTTP {status}）", status)
        self._home = urljoin(self._principal, home).rstrip("/") + "/"

    @staticmethod
    def _extract_first(xml_text: str, suffix: str) -> str:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return ""
        for node in root.iter():
            if _local(node.tag) != suffix:
                continue
            for child in node.iter():
                if _local(child.tag) == "href" and child.text:
                    return child.text.strip()
        return ""

    # ---------- 日历列表 ----------

    async def calendars(self, refresh: bool = False) -> list[CalendarInfo]:
        if self._calendar_cache is not None and not refresh:
            return list(self._calendar_cache)
        await self.connect()
        status, text, _ = await self._request(
            "PROPFIND", self._home, body=_PROP_CALENDARS, depth="1"
        )
        if status not in (200, 207):
            raise CalDAVError(f"读取日历列表失败（HTTP {status}）", status)
        found: dict[str, CalendarInfo] = {}
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise CalDAVError(f"日历列表格式异常: {exc}") from exc

        for response in root:
            if _local(response.tag) != "response":
                continue
            href = ""
            display = ""
            is_calendar = False
            comps: set[str] = set()
            writable = False
            for node in response.iter():
                name = _local(node.tag)
                if name == "href" and not href and node.text:
                    href = node.text.strip()
                elif name == "displayname" and node.text:
                    display = node.text.strip()
                elif name == "calendar":
                    is_calendar = True
                elif name == "comp" and node.get("name"):
                    comps.add((node.get("name") or "").upper())
                elif name in ("write", "write-content", "bind"):
                    writable = True
            if not href or not is_calendar:
                continue
            url = urljoin(self._home, href).rstrip("/")
            if url.rstrip("/") == self._home.rstrip("/"):
                continue
            uuid = UUID_RE.search(href)
            ident = uuid.group(0) if uuid else href.rstrip("/").rsplit("/", 1)[-1]
            info = CalendarInfo(
                id=ident,
                name=display or ident,
                url=url,
                writable=writable,
                supports_events=not comps or "VEVENT" in comps,
            )
            found[info.id.lower()] = info
        self._calendars = found
        self._calendar_cache = list(found.values())
        return list(self._calendar_cache)

    async def resolve_calendar(self, ident: str = "") -> CalendarInfo:
        """按 ID 或名称定位日历；为空时取第一个可写且支持事件的日历。"""
        calendars = await self.calendars()
        if not calendars:
            raise CalDAVError("账号里没有可用的日历")
        wanted = (ident or "").strip()
        if wanted:
            for info in calendars:
                if info.id.lower() == wanted.lower() or info.name == wanted:
                    return info
            raise CalDAVError(f"找不到日历「{wanted}」")
        for info in calendars:
            if info.writable and info.supports_events:
                return info
        return calendars[0]

    # ---------- 查询 ----------

    def _query_body(self, start: datetime, end: datetime) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
            '<C:filter><C:comp-filter name="VCALENDAR">'
            '<C:comp-filter name="VEVENT">'
            f'<C:time-range start="{ical.format_utc(start)}" '
            f'end="{ical.format_utc(end)}"/>'
            "</C:comp-filter></C:comp-filter></C:filter>"
            "</C:calendar-query>"
        )

    async def query(
        self, calendar: CalendarInfo, start: datetime, end: datetime
    ) -> list[dict]:
        """取回时间窗内的事件，周期事件已展开。"""
        status, text, _ = await self._request(
            "REPORT", calendar.url + "/", body=self._query_body(start, end), depth="1"
        )
        if status not in (200, 207):
            raise CalDAVError(
                f"查询日历「{calendar.name}」失败（HTTP {status}）", status
            )
        events: list[dict] = []
        for _, etag, body in _hrefs_and_bodies(text):
            if not body:
                continue
            parsed = ical.parse_events(body, self._tz)
            for instance in ical.expand_events(parsed, start, end):
                instance["calendar_id"] = calendar.id
                instance["calendar_name"] = calendar.name
                instance["etag"] = etag
                events.append(instance)
        return events

    # ---------- 写入 ----------

    async def save(
        self,
        calendar: CalendarInfo,
        uid: str,
        text: str,
        *,
        etag: str | None = None,
        overwrite: bool = False,
    ) -> bool:
        """写入一个事件。

        ``overwrite`` 为假时要求目标资源不存在（``If-None-Match: *``），
        避免同名事件被静默替换；为真时按 ``etag`` 做乐观并发控制。
        """
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if overwrite:
            if etag:
                headers["If-Match"] = etag
        else:
            headers["If-None-Match"] = "*"
        url = f"{calendar.url}/{uid}.ics"
        status, _, _ = await self._request(
            "PUT", url, body=text, headers=headers, allow=(200, 201, 204, 207, 412)
        )
        return status in (200, 201, 204, 207)

    async def delete(self, calendar: CalendarInfo, uid: str, etag: str = "") -> bool:
        url = f"{calendar.url}/{uid}.ics"
        headers = {"If-Match": etag} if etag else {}
        status, _, _ = await self._request(
            "DELETE", url, headers=headers, allow=(200, 204, 404, 412)
        )
        return status in (200, 204)

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            result = self._session.close()
            if asyncio.iscoroutine(result):
                await result
        self._session = None
        self._home = ""
