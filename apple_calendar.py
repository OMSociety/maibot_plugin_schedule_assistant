"""Apple iCloud 日历：把 CalDAV 与 WebCal 数据整理成插件可用的事件。

协议细节在 ``caldav_client``，iCalendar 解析与序列化在 ``ical``，这里只做
编排：按窗口取数、合并订阅源、缓存、按日历身份路由写入与删除。
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from datetime import datetime, timedelta, tzinfo
from typing import Any
from urllib.parse import urlparse

import aiohttp

from .caldav_client import CalDAVClient, CalDAVError
from . import ical

CACHE_TTL_SECONDS = 300
WEBcal_TIMEOUT = 30
MAX_WEBcal_BYTES = 5 * 1024 * 1024


class AppleCalendar:
    """iCloud 日历客户端（CalDAV + WebCal）。"""

    def __init__(
        self,
        username: str | None = None,
        app_password: str | None = None,
        webcal_urls: list[str] | None = None,
        calendar_id: str | None = None,
        caldav_host: str | None = None,
        timezone: tzinfo | None = None,
        *,
        logger: Any = None,
        session: Any = None,
        sleep: Any = asyncio.sleep,
    ):
        self.username = (username or "").strip()
        self.app_password = app_password or ""
        self.webcal_urls = list(webcal_urls or [])
        self._calendar_id = (calendar_id or "").strip()
        self._caldav_host = (caldav_host or "").strip()
        self._tz = timezone
        self._logger = logger
        self._sleep = sleep
        self._session = session
        self._client: CalDAVClient | None = None
        self._events_cache: dict[int, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    # ---------- 日志 ----------

    def _log(self, level: str, message: str) -> None:
        if self._logger is not None:
            getattr(self._logger, level, self._logger.info)(message)

    # ---------- 连接 ----------

    @property
    def enabled(self) -> bool:
        return bool(self.username and self.app_password)

    async def _caldav(self) -> CalDAVClient | None:
        if not self.enabled:
            return None
        if self._client is None:
            self._client = CalDAVClient(
                self.username,
                self.app_password,
                self._caldav_host,
                timezone=self._tz,
                logger=self._logger,
                session=self._session,
                sleep=self._sleep,
            )
        return self._client

    async def list_calendars(self) -> list[dict[str, Any]]:
        """列出账号里的日历，供日志与工具展示。"""
        client = await self._caldav()
        if client is None:
            return []
        try:
            calendars = await client.calendars()
        except CalDAVError as exc:
            self._log("warning", f"[AppleCalendar] 读取日历列表失败: {exc}")
            return []
        return [
            {
                "id": item.id,
                "name": item.name,
                "writable": item.writable,
                "supports_events": item.supports_events,
            }
            for item in calendars
        ]

    # ---------- 读取 ----------

    def _window(self, days: int) -> tuple[datetime, datetime]:
        tz = self._tz or datetime.now().astimezone().tzinfo
        now = datetime.now(tz)
        return now - timedelta(days=1), now + timedelta(days=max(1, int(days)))

    async def get_all_events(self, days: int = 1) -> tuple[list[dict], list[str]]:
        """取窗口内的全部事件。

        Returns:
            ``(事件列表, 失败原因)``。任何一个来源读取失败都会在失败原因里留一条，
            调用方据此决定本轮是否可以删除本地已缺席的日程。
        """
        cached = self._events_cache.get(days)
        if cached is not None and time.monotonic() - cached["ts"] < CACHE_TTL_SECONDS:
            return list(cached["events"]), list(cached["issues"])

        start, end = self._window(days)
        events: dict[tuple[str, str], dict] = {}
        issues: list[str] = []

        client = await self._caldav()
        if client is not None:
            try:
                calendars = await client.calendars()
            except CalDAVError as exc:
                calendars = []
                issues.append(f"读取日历列表失败: {exc}")
            for calendar in calendars:
                if not calendar.supports_events:
                    continue
                try:
                    fetched = await client.query(calendar, start, end)
                except CalDAVError as exc:
                    issues.append(f"{calendar.name}: {exc}")
                    continue
                for event in fetched:
                    event.setdefault("calendar_id", calendar.id)
                    event.setdefault("calendar_name", calendar.name)
                    events[(event["uid"], event["occurrence"])] = event

        for url in self.webcal_urls:
            fetched, issue = await self.fetch_webcal_with_status(url)
            if issue:
                issues.append(f"WebCal {urlparse(url).netloc}: {issue}")
            for event in fetched:
                events.setdefault((event["uid"], event["occurrence"]), event)

        merged = list(events.values())
        self._events_cache[days] = {
            "ts": time.monotonic(),
            "events": merged,
            "issues": list(issues),
        }
        self._log(
            "debug",
            f"[AppleCalendar] 取数完成：窗口 {start:%Y-%m-%d %H:%M} ~ "
            f"{end:%Y-%m-%d %H:%M}，{len(merged)} 个事件，{len(issues)} 个来源异常",
        )
        return merged, issues

    async def find_events_by_summary(self, summary: str) -> list[tuple[dict, str]]:
        """按标题关键字在当前窗口中找事件，返回 ``(事件, 日历标识)``。"""
        keyword = (summary or "").strip()
        if not keyword:
            return []
        events, _ = await self.get_all_events(days=7)
        return [
            (event, event.get("calendar_id", ""))
            for event in events
            if keyword in event.get("summary", "")
        ]

    # ---------- WebCal ----------

    @staticmethod
    def _is_safe_webcal_url(url: str) -> bool:
        try:
            parsed = urlparse((url or "").replace("webcal://", "https://"))
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname
        if host in ("localhost", "127.0.0.1", "::1", "metadata.google.internal"):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return True
        return not (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        )

    async def fetch_webcal_with_status(self, url: str) -> tuple[list[dict], str | None]:
        """读取一个 WebCal 订阅源。

        只有拿到 2xx 正文才算读取成功；状态码非 2xx 时返回失败原因，避免把
        「源已失效」误判成「日历为空」而放行删除。
        """
        if not self._is_safe_webcal_url(url):
            self._log("warning", f"[AppleCalendar] 拒绝不安全的 WebCal 地址: {url}")
            return [], "地址不安全，已拒绝"
        http_url = url.replace("webcal://", "https://")
        tz = self._tz or datetime.now().astimezone().tzinfo
        timeout = aiohttp.ClientTimeout(total=WEBcal_TIMEOUT)
        session = self._session or aiohttp.ClientSession(timeout=timeout)
        try:
            async with session.get(
                http_url,
                headers={"User-Agent": "astrbot-plugin-schedule-assistant"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return [], f"HTTP {response.status}"
                raw = await response.content.read(MAX_WEBcal_BYTES + 1)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return [], f"请求失败: {exc}"
        finally:
            if self._session is None:
                await session.close()
        if len(raw) > MAX_WEBcal_BYTES:
            return [], "订阅内容过大"
        text = raw.decode("utf-8", errors="replace")
        if "BEGIN:VCALENDAR" not in text.upper():
            return [], "内容不是 iCalendar"
        start, end = self._window(7)
        parsed = ical.parse_events(text, tz)
        events = ical.expand_events(parsed, start, end)
        for event in events:
            event.setdefault("calendar_id", url)
            event.setdefault("calendar_name", urlparse(url).netloc)
        return events, None

    # ---------- 写入 ----------

    async def create_event(
        self,
        summary: str,
        start: datetime,
        end: datetime | None = None,
        calendar_id: str | None = None,
        description: str = "",
        all_day: bool = False,
        uid: str | None = None,
    ) -> str | None:
        """创建或覆盖一个事件。

        ``uid`` 为 ``None`` 时新建并生成新 UID；为非空字符串时按 CalDAV
        语义覆盖同一 UID 的事件。非 ``None`` 的空值会被拒绝——它既不是新建
        也不是有效的 URL 段，静默当成新建会让调用方误以为更新成功。

        Returns:
            成功返回 UID，失败返回 ``None``。
        """
        import uuid as _uuid

        if uid is not None and not (isinstance(uid, str) and uid.strip()):
            self._log(
                "warning",
                f"[AppleCalendar] create_event 收到非法 uid，拒绝执行: summary={summary} uid={uid!r}",
            )
            return None
        client = await self._caldav()
        if client is None:
            self._log("debug", "[AppleCalendar] 未配置 CalDAV，跳过写入")
            return None
        tz = self._tz
        if start.tzinfo is None and tz is not None:
            start = start.replace(tzinfo=tz)
        if end is not None and end.tzinfo is None and tz is not None:
            end = end.replace(tzinfo=tz)
        try:
            calendar = await client.resolve_calendar(calendar_id or self._calendar_id)
        except CalDAVError as exc:
            self._log("warning", f"[AppleCalendar] 无法确定目标日历: {exc}")
            return None
        if not calendar.writable:
            self._log("warning", f"[AppleCalendar] 日历「{calendar.name}」为只读")
            return None

        target_uid = uid or str(_uuid.uuid4())
        text = ical.build_event(
            uid=target_uid,
            summary=summary,
            start=start,
            end=end,
            description=description,
            all_day=all_day,
            sequence=1 if uid else 0,
        )
        try:
            ok = await client.save(calendar, target_uid, text, overwrite=bool(uid))
        except CalDAVError as exc:
            self._log("warning", f"[AppleCalendar] 写入失败: {exc}")
            return None
        if ok:
            self._events_cache.clear()
            self._log(
                "info",
                f"[AppleCalendar] 事件已写入「{calendar.name}」: {summary} (UID={target_uid})",
            )
            return target_uid
        self._log(
            "warning",
            f"[AppleCalendar] 写入未成功: {summary} (日历={calendar.name}, UID={target_uid})",
        )
        return None

    async def delete_event(self, uid: str, calendar_id: str | None = None) -> bool:
        """删除事件。

        指定 ``calendar_id`` 时只删那个日历；否则在可写日历中逐个尝试，
        命中即成功。事件实际所在的日历与配置值不一致时，逐个尝试比猜更可靠。
        """
        if not (isinstance(uid, str) and uid.strip()):
            return False
        client = await self._caldav()
        if client is None:
            return False
        try:
            calendars = await client.calendars()
        except CalDAVError as exc:
            self._log("warning", f"[AppleCalendar] 删除前读取日历失败: {exc}")
            return False
        candidates = [
            item for item in calendars if item.writable and item.supports_events
        ]
        if calendar_id:
            candidates = [
                item for item in candidates if item.id == calendar_id
            ] or candidates
        for calendar in candidates:
            try:
                if await client.delete(calendar, uid):
                    self._events_cache.clear()
                    self._log(
                        "info",
                        f"[AppleCalendar] 已删除事件 UID={uid}（日历={calendar.name}）",
                    )
                    return True
            except CalDAVError as exc:
                self._log(
                    "debug", f"[AppleCalendar] 删除尝试失败（{calendar.name}）: {exc}"
                )
        self._log("warning", f"[AppleCalendar] 未找到可删除的事件 UID={uid}")
        return False

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None
        self._events_cache.clear()
