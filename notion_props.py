"""Notion 属性编解码：属性值读成文本，简单值写成 Notion 写入结构。

纯数据变换：不发网络请求、不依赖宿主框架。只读属性（formula / rollup /
created_* / last_edited_* / unique_id / verification / button）在写入方向一律
拒绝并给出中文说明，因为这些类型由 Notion 自己维护。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

MAX_RICH_TEXT = 2000

READ_ONLY_TYPES = frozenset(
    {
        "formula",
        "rollup",
        "created_time",
        "created_by",
        "last_edited_time",
        "last_edited_by",
        "unique_id",
        "verification",
        "button",
    }
)
TEXT_TYPES = frozenset({"title", "rich_text", "url", "email", "phone_number"})
CHOICE_TYPES = frozenset({"select", "status"})

UNARY_OPS = frozenset({"is_empty", "is_not_empty"})
TEXT_OPS = (
    "equals",
    "does_not_equal",
    "contains",
    "does_not_contain",
    "starts_with",
    "ends_with",
    "is_empty",
    "is_not_empty",
)
NUMBER_OPS = (
    "equals",
    "does_not_equal",
    "greater_than",
    "greater_than_or_equal_to",
    "less_than",
    "less_than_or_equal_to",
    "is_empty",
    "is_not_empty",
)
DATE_OPS = (
    "equals",
    "before",
    "after",
    "on_or_before",
    "on_or_after",
    "is_empty",
    "is_not_empty",
)
CHOICE_OPS = ("equals", "does_not_equal", "is_empty", "is_not_empty")
LIST_OPS = ("contains", "does_not_contain", "is_empty", "is_not_empty")
CHECKBOX_OPS = ("equals", "does_not_equal")

# 自动识别用：日期属性与状态属性的常见命名（小写比较）
DATE_KEYS = (
    "截止日",
    "截止日期",
    "到期日",
    "期限",
    "日期",
    "ddl",
    "due",
    "deadline",
    "date",
)
STATUS_KEYS = ("进度", "状态", "status", "state")

_SLASH_DATE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")
_RANGE_SEP = re.compile(r"\s*(?:~|～|至|到)\s*")
_LIST_SEP = re.compile(r"[,，、;；]")


class NotionValueError(ValueError):
    """属性值无法编码，或该属性不允许通过 API 修改。"""


# ── schema 定位 ────────────────────────────────────────────


def type_of(schema: Any) -> str:
    return str((schema or {}).get("type") or "") if isinstance(schema, dict) else ""


def find_property(
    properties: dict[str, Any], key: str
) -> tuple[str, dict[str, Any]] | None:
    """按名字、属性 id、大小写或空格差异定位属性，返回 (真实名, schema)。"""
    text = str(key or "").strip()
    if not text or not properties:
        return None
    if text in properties:
        return text, properties[text]
    for name, schema in properties.items():
        if isinstance(schema, dict) and str(schema.get("id") or "") == text:
            return name, schema
    lowered = text.lower()
    for name, schema in properties.items():
        if name.lower() == lowered:
            return name, schema
    squeezed = lowered.replace(" ", "")
    for name, schema in properties.items():
        if name.lower().replace(" ", "") == squeezed:
            return name, schema
    return None


def title_property(properties: dict[str, Any]) -> str:
    for name, schema in properties.items():
        if type_of(schema) == "title":
            return name
    return ""


def status_property(properties: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """优先真正的 status 属性，其次是取名像状态的 select 属性。"""
    for name, schema in properties.items():
        if type_of(schema) == "status":
            return name, schema
    lowered = {key.lower() for key in STATUS_KEYS}
    for name, schema in properties.items():
        if type_of(schema) == "select" and name.lower() in lowered:
            return name, schema
    return None


def date_property(properties: dict[str, Any]) -> str:
    """按常见命名找日期属性，找不到就退回第一个 date 属性。"""
    target = {key.lower() for key in DATE_KEYS}
    for name, schema in properties.items():
        if type_of(schema) == "date" and name.lower() in target:
            return name
    for name, schema in properties.items():
        if type_of(schema) == "date":
            return name
    return ""


def option_names(schema: Any) -> list[str]:
    """select / multi_select / status 的选项名清单。"""
    kind = type_of(schema)
    source = (schema or {}).get(kind) or {}
    if not isinstance(source, dict):
        return []
    return [
        str(option.get("name") or "")
        for option in source.get("options") or []
        if isinstance(option, dict) and option.get("name")
    ]


def status_groups(schema: Any) -> dict[str, set[str]]:
    """状态属性的分组视图：{分组名: {选项名}}；select 属性的分组名为空串。"""
    kind = type_of(schema)
    source = (schema or {}).get(kind) or {}
    if not isinstance(source, dict):
        return {}
    if kind == "status":
        by_id = {
            str(option.get("id") or ""): str(option.get("name") or "")
            for option in source.get("options") or []
            if isinstance(option, dict)
        }
        groups: dict[str, set[str]] = {}
        for group in source.get("groups") or []:
            if not isinstance(group, dict):
                continue
            names = {
                by_id.get(str(option_id), "")
                for option_id in group.get("option_ids") or []
            }
            groups[str(group.get("name") or "")] = names - {""}
        return groups
    if kind == "select":
        return {"": set(option_names(schema))}
    return {}


def complete_options(schema: Any) -> set[str]:
    """Notion 视为「已完成」的选项名（状态属性的 Complete 分组）。"""
    return set(status_groups(schema).get("Complete") or ())


# ── 读：属性值 → 文本 ──────────────────────────────────────


def rich_text_text(items: Any) -> str:
    """富文本数组 → 纯文本（库标题、标题属性共用）。"""
    return _rich_text(items)


def _rich_text(items: Any) -> str:
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = item.get("plain_text")
        if text is None:
            text = (item.get("text") or {}).get("content") or ""
        parts.append(str(text))
    return "".join(parts).strip()


def _number_text(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _moment_text(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    has_time = "T" in text or " " in text
    return parsed.strftime("%Y-%m-%d %H:%M" if has_time else "%Y-%m-%d")


def _date_text(value: Any) -> str:
    if isinstance(value, str):
        return _moment_text(value)
    if not isinstance(value, dict):
        return ""
    start = _moment_text(value.get("start"))
    end = _moment_text(value.get("end"))
    if start and end and end != start:
        return f"{start} ~ {end}"
    return start


def _person_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    name = str(value.get("name") or "").strip()
    if name:
        return name
    return str(value.get("id") or "")


def _file_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    name = str(value.get("name") or "").strip()
    container = value.get("external") or value.get("file") or {}
    url = (
        str((container or {}).get("url") or "").strip()
        if isinstance(container, dict)
        else ""
    )
    return name or url


def _unique_id_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    prefix = str(value.get("prefix") or "").strip()
    number = value.get("number")
    if number is None:
        return prefix
    return f"{prefix}-{number}" if prefix else str(number)


def _formula_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    kind = str(value.get("type") or "")
    if kind == "date":
        return _date_text(value.get("date"))
    if kind in ("string", "number", "boolean"):
        inner = value.get(kind)
        if inner is None:
            return ""
        return _number_text(inner) if kind == "number" else str(inner)
    return ""


def _rollup_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    kind = str(value.get("type") or "")
    if kind == "number":
        inner = value.get("number")
        return "" if inner is None else _number_text(inner)
    if kind == "date":
        return _date_text(value.get("date"))
    if kind == "array":
        parts = [
            property_text(item) if isinstance(item, dict) else str(item)
            for item in value.get("array") or []
        ]
        return "、".join(part for part in parts if part)
    return ""


def property_text(prop: Any) -> str:
    """把一个页面属性的值渲染成纯文本；未知类型返回空串。"""
    if not isinstance(prop, dict):
        return ""
    kind = str(prop.get("type") or "")
    value = prop.get(kind)
    if kind in ("title", "rich_text"):
        return _rich_text(value)
    if kind in CHOICE_TYPES:
        return str((value or {}).get("name") or "") if isinstance(value, dict) else ""
    if kind == "multi_select":
        return "、".join(
            str(item.get("name") or "")
            for item in value or []
            if isinstance(item, dict) and item.get("name")
        )
    if kind == "number":
        return "" if value is None else _number_text(value)
    if kind == "date":
        return _date_text(value)
    if kind == "checkbox":
        return "是" if value else "否"
    if kind in ("url", "email", "phone_number"):
        return str(value or "")
    if kind == "people":
        return "、".join(
            part for part in (_person_text(item) for item in value or []) if part
        )
    if kind == "files":
        return "、".join(
            part for part in (_file_text(item) for item in value or []) if part
        )
    if kind == "formula":
        return _formula_text(value)
    if kind == "rollup":
        return _rollup_text(value)
    if kind == "relation":
        return "、".join(
            str(item.get("id") or "")
            for item in value or []
            if isinstance(item, dict) and item.get("id")
        )
    if kind in ("created_time", "last_edited_time"):
        return _moment_text(value)
    if kind in ("created_by", "last_edited_by"):
        return _person_text(value)
    if kind == "unique_id":
        return _unique_id_text(value)
    if kind == "verification":
        return str((value or {}).get("state") or "") if isinstance(value, dict) else ""
    if kind == "button":
        return "—"
    return ""


# ── 写：简单值 → 写入结构 ──────────────────────────────────


def _split_list(text: str) -> list[str]:
    return [part.strip() for part in _LIST_SEP.split(text) if part.strip()]


def _rich_text_payload(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        chunks: list[str] = []
        for item in raw:
            chunks.append(str(item))
    else:
        chunks = [str(raw)]
    payload: list[dict[str, Any]] = []
    for chunk in chunks:
        if not chunk:
            continue
        for start in range(0, len(chunk), MAX_RICH_TEXT):
            payload.append({"text": {"content": chunk[start : start + MAX_RICH_TEXT]}})
    return payload


def normalize_moment(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        raise NotionValueError("日期不能为空；要清空日期请把值设为 null")
    slash = _SLASH_DATE.match(text)
    if slash:
        text = "{}-{:02d}-{:02d}".format(
            int(slash.group(1)), int(slash.group(2)), int(slash.group(3))
        )
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise NotionValueError(
            f"日期格式无法解析：{raw!r}；可用 2026-03-11、2026-03-11 09:00 或 2026-03-11T09:00:00+08:00"
        ) from exc
    return text


def _date_payload_parts(parts: list[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {"start": normalize_moment(parts[0])}
    if len(parts) > 1 and parts[1].strip():
        payload["end"] = normalize_moment(parts[1])
    return payload


def split_date_range(text: str) -> list[str]:
    """把日期输入拆成 [开始, 结束]。支持 ``开始~结束``、``开始/结束``、``开始 至 结束``。"""
    raw = (text or "").strip()
    if not raw:
        return []
    separated = [part for part in _RANGE_SEP.split(raw) if part.strip()]
    if len(separated) > 1:
        return separated
    if "/" in raw and not _SLASH_DATE.match(raw):
        halves = [part.strip() for part in raw.split("/") if part.strip()]
        if len(halves) == 2:
            return halves
    return [raw]


def date_payload(raw: Any, *, field: str = "date") -> dict[str, Any]:
    """生成 ``{"date": {...}}``；``null`` / 空串表示清空。"""
    if raw is None:
        return {field: None}
    if isinstance(raw, dict):
        start = raw.get("start")
        end = raw.get("end")
        if not start and not end:
            return {field: None}
        payload: dict[str, Any] = {"start": normalize_moment(start) if start else None}
        if not payload["start"]:
            raise NotionValueError("日期区间必须给出开始日期")
        if end:
            payload["end"] = normalize_moment(end)
        time_zone = str(raw.get("time_zone") or "").strip()
        if time_zone:
            payload["time_zone"] = time_zone
        return {field: payload}
    parts = split_date_range(str(raw))
    if not parts:
        return {field: None}
    return {field: _date_payload_parts(parts)}


def checkbox_payload(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"true", "1", "yes", "y", "是", "对", "on"}:
        return True
    if text in {"false", "0", "no", "n", "否", "不", "off", ""}:
        return False
    raise NotionValueError(f"复选框只接受 true/false，收到 {raw!r}")


def _choice_name(raw: Any, names: list[str], label: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        name = str(raw.get("name") or "").strip()
    else:
        name = str(raw or "").strip()
    if not name:
        return {"name": ""}
    if names and name not in names:
        raise NotionValueError(
            f"{label}没有选项「{name}」；可用选项：{'、'.join(names)}"
        )
    return {"name": name}


def property_payload(schema: Any, raw: Any) -> dict[str, Any]:
    """把简单值转成 Notion 写入结构：``{"<type>": <value>}``。

    调用方负责把结果包进 ``properties[name]``。只读类型与未知类型抛
    :class:`NotionValueError`。
    """
    if not isinstance(schema, dict):
        raise NotionValueError("属性定义缺失")
    kind = type_of(schema)
    name = str(schema.get("name") or "").strip()
    label = f"「{name}」" if name else "该属性"
    if kind in READ_ONLY_TYPES:
        raise NotionValueError(
            f"{label}是 {kind} 类型，由 Notion 自行维护，不能通过 API 修改"
        )
    if kind == "title":
        return {"title": _rich_text_payload(raw)}
    if kind == "rich_text":
        return {"rich_text": _rich_text_payload(raw)}
    if kind == "number":
        if raw is None or raw == "":
            return {"number": None}
        if isinstance(raw, bool):
            raise NotionValueError(f"{label}是数字类型，不要给 true/false")
        try:
            number = float(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise NotionValueError(f"{label}是数字类型，{raw!r} 不是数字") from exc
        return {"number": int(number) if number.is_integer() else number}
    if kind in CHOICE_TYPES:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return {kind: None}
        choice = _choice_name(raw, option_names(schema), label)
        return {kind: None if not choice["name"] else choice}
    if kind == "multi_select":
        if raw is None:
            return {"multi_select": []}
        values = raw if isinstance(raw, (list, tuple)) else _split_list(str(raw))
        names = option_names(schema)
        chosen: list[dict[str, Any]] = []
        for item in values:
            choice = _choice_name(item, names, label)
            if choice["name"]:
                chosen.append(choice)
        return {"multi_select": chosen}
    if kind == "date":
        return date_payload(raw)
    if kind == "checkbox":
        return {"checkbox": checkbox_payload(raw)}
    if kind in ("url", "email", "phone_number"):
        text = str(raw or "").strip()
        return {kind: text or None}
    if kind == "people":
        if raw is None:
            return {"people": []}
        values = raw if isinstance(raw, (list, tuple)) else _split_list(str(raw))
        ids = [
            str(item.get("id") or "").strip()
            if isinstance(item, dict)
            else str(item).strip()
            for item in values
        ]
        return {"people": [{"id": value} for value in ids if value]}
    if kind == "files":
        if raw is None:
            return {"files": []}
        values = raw if isinstance(raw, (list, tuple)) else _split_list(str(raw))
        files: list[dict[str, Any]] = []
        for item in values:
            if isinstance(item, dict):
                url = str(item.get("url") or "").strip()
                name = str(item.get("name") or "").strip()
            else:
                url = str(item).strip()
                name = ""
            if not url:
                continue
            entry: dict[str, Any] = {"type": "external", "external": {"url": url}}
            if name:
                entry["name"] = name
            files.append(entry)
        return {"files": files}
    if kind == "relation":
        if raw is None:
            return {"relation": []}
        values = raw if isinstance(raw, (list, tuple)) else _split_list(str(raw))
        ids = [
            str(item.get("id") or "").strip()
            if isinstance(item, dict)
            else str(item).strip()
            for item in values
        ]
        return {"relation": [{"id": value} for value in ids if value]}
    raise NotionValueError(f"{label}的类型 {kind or '未知'} 不支持通过 API 写入")


# ── 描述：给工具输出用的属性概览 ───────────────────────────


def describe_lines(
    properties: dict[str, Any], *, skip: tuple[str, ...] = ()
) -> list[str]:
    """把属性 schema 渲染成 ``名称 (类型)：选项`` 形式的行。"""
    lines: list[str] = []
    for name, schema in properties.items():
        if name in skip:
            continue
        kind = type_of(schema)
        extra = ""
        if kind == "status":
            groups = status_groups(schema)
            parts = [
                f"{group}（{'/'.join(sorted(names))}）"
                for group, names in groups.items()
                if names
            ]
            extra = "；分组：" + "，".join(parts) if parts else ""
            if not parts:
                names = option_names(schema)
                extra = f"：{'、'.join(names)}" if names else ""
        elif kind in ("select", "multi_select"):
            names = option_names(schema)
            extra = f"：{'、'.join(names)}" if names else ""
        elif kind in READ_ONLY_TYPES:
            extra = "（只读）"
        lines.append(f"{name} ({kind}){extra}")
    return lines
