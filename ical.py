"""iCalendar（RFC 5545）的最小读写实现。

只处理插件实际需要的部分：VEVENT 的解析、周期展开与序列化。所有函数都是
纯函数，不触碰网络与宿主框架，便于离线断言。

行折行（folding）、TEXT 转义（``\\,`` ``\\;`` ``\\\\`` ``\\n``）、``TZID``
参数、``VALUE=DATE`` 全天事件、``DURATION`` 与 ``RRULE``/``RDATE``/``EXDATE``
都在这里处理，其余模块只消费展开后的事件。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.rrule import rrulestr

# 单个周期事件在窗口内最多展开这么多次，防止 RRULE 写错时无限膨胀
MAX_OCCURRENCES = 500
# RFC 5545 要求每行不超过 75 个八位组，折行处续行以一个空格开头
MAX_LINE_OCTETS = 75
_DATE_KEYS = ("DTSTART", "DTEND", "DUE", "RECURRENCE-ID")
_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)
_TEXT_ESCAPES = {"n": "\n", "N": "\n", "\\": "\\", ",": ",", ";": ";"}


@dataclass
class IcalEvent:
    """一个 VEVENT 的原始内容（尚未按窗口展开）。"""

    uid: str = ""
    summary: str = ""
    description: str = ""
    location: str = ""
    start: datetime | date | None = None
    end: datetime | date | None = None
    all_day: bool = False
    rrule: str = ""
    rdates: list[datetime | date] = field(default_factory=list)
    exdates: list[datetime | date] = field(default_factory=list)
    recurrence_id: str = ""
    sequence: int = 0
    status: str = ""


def unfold(text: str) -> str:
    """还原被折断的逻辑行。"""
    return re.sub(r"\r?\n[ \t]", "", text.replace("\r\n", "\n"))


def split_line(line: str) -> tuple[str, dict[str, str], str]:
    """把 ``NAME;PARAM=value:VALUE`` 拆成名字、参数与值。"""
    quote = False
    cut = -1
    for index, char in enumerate(line):
        if char == '"':
            quote = not quote
        elif char == ":" and not quote:
            cut = index
            break
    if cut < 0:
        return line.strip().upper(), {}, ""
    head, value = line[:cut], line[cut + 1 :]
    parts = head.split(";")
    name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for part in parts[1:]:
        key, _, raw = part.partition("=")
        params[key.strip().upper()] = raw.strip().strip('"')
    return name, params, value


def unescape_text(value: str) -> str:
    """还原 TEXT 值里的转义序列。"""
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            nxt = value[index + 1]
            out.append(_TEXT_ESCAPES.get(nxt, nxt))
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def escape_text(value: str) -> str:
    """把文本写成合法的 TEXT 值。"""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def fold_line(line: str) -> str:
    """按 75 个八位组折行，续行以一个空格开头。"""
    encoded = line.encode("utf-8")
    if len(encoded) <= MAX_LINE_OCTETS:
        return line
    chunks: list[bytes] = []
    start = 0
    limit = MAX_LINE_OCTETS
    while start < len(encoded):
        end = min(start + limit, len(encoded))
        while end > start and end < len(encoded):
            try:
                encoded[start:end].decode("utf-8")
                break
            except UnicodeDecodeError:
                end -= 1
        chunks.append(encoded[start:end])
        start = end
        limit = MAX_LINE_OCTETS - 1
    return "\r\n ".join(chunk.decode("utf-8") for chunk in chunks)


def _zone(tzid: str | None, default: tzinfo | None) -> tzinfo | None:
    if not tzid:
        return default
    try:
        return ZoneInfo(tzid)
    except (ZoneInfoNotFoundError, ValueError):
        return default


def parse_moment(
    value: str, params: dict[str, str], default_tz: tzinfo | None
) -> datetime | date | None:
    """解析 DATE 或 DATE-TIME 值。"""
    raw = value.strip()
    if not raw:
        return None
    if params.get("VALUE", "").upper() == "DATE" or (len(raw) == 8 and raw.isdigit()):
        try:
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        except ValueError:
            return None
    utc = raw.endswith("Z")
    core = raw[:-1] if utc else raw
    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            naive = datetime.strptime(core, fmt)
        except ValueError:
            continue
        if utc:
            return naive.replace(tzinfo=ZoneInfo("UTC"))
        return naive.replace(tzinfo=_zone(params.get("TZID"), default_tz))
    return None


def parse_duration(value: str) -> timedelta | None:
    """解析 DURATION 值（只支持日与时间单位）。"""
    match = _DURATION_RE.match(value.strip().upper())
    if not match:
        return None
    parts = {key: int(val) for key, val in match.groupdict().items() if val}
    return timedelta(**parts) if parts else None


def parse_events(text: str, default_tz: tzinfo | None = None) -> list[IcalEvent]:
    """解析文本中的全部 VEVENT。"""
    events: list[IcalEvent] = []
    current: IcalEvent | None = None
    for line in unfold(text).split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.upper() == "BEGIN:VEVENT":
            current = IcalEvent()
            continue
        if stripped.upper() == "END:VEVENT":
            if current is not None and (current.uid or current.start):
                events.append(current)
            current = None
            continue
        if current is None:
            continue
        name, params, value = split_line(stripped)
        if name in _DATE_KEYS:
            moment = parse_moment(value, params, default_tz)
            if name == "DTSTART":
                current.start = moment
                current.all_day = isinstance(moment, date) and not isinstance(
                    moment, datetime
                )
            elif name == "DTEND":
                current.end = moment
            elif name == "RECURRENCE-ID":
                current.recurrence_id = (
                    _occurrence_key(moment)
                    if isinstance(moment, (date, datetime))
                    else value.strip()
                )
        elif name == "SUMMARY":
            current.summary = unescape_text(value).strip()
        elif name == "DESCRIPTION":
            current.description = unescape_text(value).strip()
        elif name == "LOCATION":
            current.location = unescape_text(value).strip()
        elif name == "UID":
            current.uid = value.strip()
        elif name == "RRULE":
            current.rrule = value.strip()
        elif name == "RDATE":
            moment = parse_moment(value, params, default_tz)
            if moment is not None:
                current.rdates.append(moment)
        elif name == "EXDATE":
            moment = parse_moment(value, params, default_tz)
            if moment is not None:
                current.exdates.append(moment)
        elif name == "SEQUENCE":
            try:
                current.sequence = int(value.strip())
            except ValueError:
                current.sequence = 0
        elif name == "STATUS":
            current.status = value.strip().upper()
        elif name == "DURATION" and current.end is None:
            span = parse_duration(value)
            if span is not None and isinstance(current.start, datetime):
                current.end = current.start + span
    return events


def _naive(moment: datetime | date) -> datetime:
    if isinstance(moment, datetime):
        return moment.replace(tzinfo=None, microsecond=0)
    return datetime.combine(moment, time.min)


def _occurrence_key(moment: datetime | date) -> str:
    if isinstance(moment, datetime):
        return moment.strftime("%Y%m%dT%H%M%S")
    return moment.strftime("%Y%m%d")


def _event_span(event: IcalEvent) -> timedelta:
    """事件持续时间；缺 DTEND 时按全天一天、定时事件零长处理。"""
    if event.start is None:
        return timedelta(0)
    if isinstance(event.start, datetime):
        if isinstance(event.end, datetime):
            return event.end - event.start
        return timedelta(0)
    if isinstance(event.end, date) and not isinstance(event.end, datetime):
        return timedelta(days=(event.end - event.start).days or 1)
    return timedelta(days=1)


def expand_event(
    event: IcalEvent, window_start: datetime, window_end: datetime
) -> list[dict]:
    """把单个 VEVENT 展开成落在窗口内的实例。

    返回的字典与插件既有的事件形状一致，并额外带上日历身份与实例起点。
    """
    if event.status == "CANCELLED" or event.start is None:
        return []
    span = _event_span(event)

    def build(starts_at: datetime | date) -> dict:
        if isinstance(starts_at, datetime):
            end = starts_at + span
        else:
            end = starts_at + timedelta(days=max(span.days, 1))
        return {
            "uid": event.uid,
            "summary": event.summary or "无标题",
            "description": event.description,
            "location": event.location,
            "start": starts_at.isoformat(),
            "end": end.isoformat(),
            "all_day": event.all_day,
            "occurrence": _occurrence_key(starts_at),
            "recurring": bool(event.rrule or event.rdates or event.recurrence_id),
        }

    if not event.rrule and not event.rdates:
        start = event.start
        moment = (
            start
            if isinstance(start, datetime)
            else datetime.combine(start, time.min, tzinfo=window_start.tzinfo)
        )
        if window_start <= moment <= window_end:
            return [build(start)]
        return []

    anchor = _naive(event.start)
    excluded = {_occurrence_key(item) for item in event.exdates}
    starts: list[datetime | date] = []
    if event.rrule:
        try:
            rule = rrulestr(f"RRULE:{event.rrule}", dtstart=anchor)
        except (ValueError, TypeError):
            rule = None
        if rule is not None:
            for moment in rule.between(
                window_start.replace(tzinfo=None),
                window_end.replace(tzinfo=None),
                inc=True,
            ):
                starts.append(moment)
    if not starts:
        # RRULE 实际不产生实例（iCloud 常用 UNTIL 早于 DTSTART 的残迹规则），
        # 此时按单次事件处理。
        starts.append(anchor)
    for item in event.rdates:
        starts.append(_naive(item))

    tz = window_start.tzinfo
    out: list[dict] = []
    for moment in starts[:MAX_OCCURRENCES]:
        if _occurrence_key(moment) in excluded:
            continue
        if isinstance(event.start, datetime):
            aware = (
                moment.replace(tzinfo=event.start.tzinfo)
                if event.start.tzinfo
                else moment.replace(tzinfo=tz)
            )
            starts_at: datetime | date = aware
        else:
            starts_at = moment.date()
        out.append(build(starts_at))
    return out


def expand_events(
    events: list[IcalEvent], window_start: datetime, window_end: datetime
) -> list[dict]:
    """展开一组 VEVENT，并把 RECURRENCE-ID 覆盖项替换掉同 UID 的生成实例。"""
    overrides: dict[tuple[str, str], IcalEvent] = {}
    masters: list[IcalEvent] = []
    for event in events:
        if event.recurrence_id:
            overrides[(event.uid, event.recurrence_id)] = event
        else:
            masters.append(event)

    out: list[dict] = []
    for event in masters:
        for instance in expand_event(event, window_start, window_end):
            key = (instance["uid"], instance["occurrence"])
            override = overrides.get(key)
            if override is not None and override.start is not None:
                replaced = expand_event(
                    IcalEvent(
                        uid=override.uid,
                        summary=override.summary or instance["summary"],
                        description=override.description or instance["description"],
                        location=override.location,
                        start=override.start,
                        end=override.end,
                        all_day=override.all_day,
                        status=override.status,
                    ),
                    window_start,
                    window_end,
                )
                if not replaced:
                    continue
                instance = {**replaced[0], "recurring": True}
            out.append(instance)
    return out


def format_utc(moment: datetime) -> str:
    """把时刻写成 UTC 的 DATE-TIME 值。"""
    return moment.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")


def build_event(
    *,
    uid: str,
    summary: str,
    start: datetime,
    end: datetime | None = None,
    description: str = "",
    location: str = "",
    sequence: int = 0,
    all_day: bool = False,
) -> str:
    """序列化一个 VEVENT，定时事件的时间统一写 UTC。"""
    finish = end or start + timedelta(hours=1)
    if all_day:
        start_line = f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}"
        end_line = f"DTEND;VALUE=DATE:{finish.strftime('%Y%m%d')}"
    else:
        start_line = f"DTSTART:{format_utc(start)}"
        end_line = f"DTEND:{format_utc(finish)}"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//astrbot-plugin-schedule-assistant//Calendar//CN",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{format_utc(datetime.now(ZoneInfo('UTC')))}",
        start_line,
        end_line,
        f"SUMMARY:{escape_text(summary) or '无标题'}",
        f"SEQUENCE:{sequence}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{escape_text(description)}")
    if location:
        lines.append(f"LOCATION:{escape_text(location)}")
    lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_line(line) for line in lines) + "\r\n"
