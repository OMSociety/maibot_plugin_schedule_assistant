"""iCalendar 纯函数层的边界测试。"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from schedule_assistant.ical import (
    build_event,
    expand_event,
    expand_events,
    fold_line,
    parse_events,
    unescape_text,
)

TZ = ZoneInfo("Asia/Shanghai")
WINDOW_START = datetime(2026, 11, 25, tzinfo=TZ)
WINDOW_END = datetime(2027, 1, 10, tzinfo=TZ)


def wrap(*lines: str) -> str:
    body = "\r\n".join(lines)
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n{body}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"


def test_unfold_joins_continued_lines_and_keeps_text_intact() -> None:
    folded = wrap(
        "UID:x",
        "SUMMARY:这是一个很长的标题用来测试折行是否被正确拼接，",
        " 折行之后的情形应该是连在一起的一句话",
        "DTSTART;TZID=Asia/Shanghai:20261201T090000",
    )
    event = parse_events(folded, TZ)[0]
    assert (
        event.summary
        == "这是一个很长的标题用来测试折行是否被正确拼接，折行之后的情形应该是连在一起的一句话"
    )


def test_unescape_restores_commas_semicolons_and_backslashes() -> None:
    assert unescape_text("a\\, b\\; c\\\\ d\\nE") == "a, b; c\\ d\nE"
    raw = wrap(
        "UID:x",
        "SUMMARY:读书会\\, 第三章\\; 讨论",
        "DESCRIPTION:第一行\\n第二行",
        "DTSTART;TZID=Asia/Shanghai:20261201T090000",
    )
    event = parse_events(raw, TZ)[0]
    assert event.summary == "读书会, 第三章; 讨论"
    assert event.description == "第一行\n第二行"


def test_parse_datetime_date_and_duration() -> None:
    raw = wrap(
        "UID:all-day",
        "SUMMARY:全天",
        "DTSTART;VALUE=DATE:20261205",
        "END:VEVENT\r\nBEGIN:VEVENT",
        "UID:timed",
        "SUMMARY:定时",
        "DTSTART;TZID=Asia/Shanghai:20261206T080000",
        "DURATION:PT1H30M",
    )
    day, timed = parse_events(raw, TZ)
    assert day.all_day and day.start.isoformat() == "2026-12-05"
    assert timed.start.utcoffset().total_seconds() == 8 * 3600
    assert timed.end - timed.start == timedelta(hours=1, minutes=30)


def test_expand_weekly_rule_with_interval_and_count() -> None:
    event = parse_events(
        wrap(
            "UID:weekly",
            "SUMMARY:例会",
            "DTSTART;TZID=Asia/Shanghai:20261130T100000",
            "DTEND;TZID=Asia/Shanghai:20261130T110000",
            "RRULE:FREQ=WEEKLY;COUNT=3;INTERVAL=2;BYDAY=MO",
        ),
        TZ,
    )[0]
    instances = expand_event(event, WINDOW_START, WINDOW_END)
    assert [item["start"][:10] for item in instances] == [
        "2026-11-30",
        "2026-12-14",
        "2026-12-28",
    ]
    assert all(item["recurring"] for item in instances)


def test_rule_that_never_fires_stays_a_single_event() -> None:
    event = parse_events(
        wrap(
            "UID:vestigial",
            "SUMMARY:单次",
            "DTSTART;TZID=Asia/Shanghai:20261202T135000",
            "RRULE:FREQ=YEARLY;UNTIL=19490430T160000Z;BYMONTH=5",
        ),
        TZ,
    )[0]
    instances = expand_event(event, WINDOW_START, WINDOW_END)
    assert [item["start"] for item in instances] == ["2026-12-02T13:50:00+08:00"]


def test_exdate_removes_one_occurrence() -> None:
    event = parse_events(
        wrap(
            "UID:skip",
            "SUMMARY:值班",
            "DTSTART;TZID=Asia/Shanghai:20261201T190000",
            "RRULE:FREQ=DAILY;COUNT=3",
            "EXDATE;TZID=Asia/Shanghai:20261202T190000",
        ),
        TZ,
    )[0]
    instances = expand_event(event, WINDOW_START, WINDOW_END)
    assert [item["start"][:10] for item in instances] == ["2026-12-01", "2026-12-03"]


def test_recurrence_override_replaces_generated_instance() -> None:
    master = parse_events(
        wrap(
            "UID:move",
            "SUMMARY:课",
            "DTSTART;TZID=Asia/Shanghai:20261201T090000",
            "RRULE:FREQ=DAILY;COUNT=2",
        ),
        TZ,
    )[0]
    override = parse_events(
        wrap(
            "UID:move",
            "RECURRENCE-ID:20261202T090000",
            "SUMMARY:课（调课）",
            "DTSTART;TZID=Asia/Shanghai:20261202T150000",
        ),
        TZ,
    )[0]
    instances = expand_events([master, override], WINDOW_START, WINDOW_END)
    assert [(item["occurrence"], item["summary"]) for item in instances] == [
        ("20261201T090000", "课"),
        ("20261202T150000", "课（调课）"),
    ]


def test_window_excludes_events_outside_range() -> None:
    event = parse_events(
        wrap(
            "UID:late",
            "SUMMARY:晚点",
            "DTSTART;TZID=Asia/Shanghai:20270205T090000",
        ),
        TZ,
    )[0]
    assert expand_event(event, WINDOW_START, WINDOW_END) == []


def test_build_event_writes_utc_folds_long_lines_and_escapes() -> None:
    text = build_event(
        uid="abc",
        summary="很长的标题" * 20,
        start=datetime(2026, 12, 1, 9, 0, tzinfo=TZ),
        end=datetime(2026, 12, 1, 10, 30, tzinfo=TZ),
        description="带,逗号 带;分号",
    )
    assert "DTSTART:20261201T010000Z" in text
    assert "DTEND:20261201T023000Z" in text
    assert "带\\,逗号 带\\;分号" in text
    assert text.endswith("\r\n")
    for line in text.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75
    assert fold_line("x" * 200).count("\r\n ") == 2
