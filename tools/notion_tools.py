"""Notion 数据库工具核心逻辑（MaiBot 插件版）

纯逻辑函数：看库、查库、看待办、新建、修改页面。@Tool 装饰器在 plugin.py 定义，
本模块提供实现，接收 (plugin, 参数..., 工具上下文)。

五个工具共用同一套客户端与权限校验；所有失败都转成中文提示文本返回，
不向上抛异常，避免打断对话。
"""

import json

from ..notion_client import NotionError
from ..notion_props import NotionValueError, describe_lines, property_text
from ..targets import UNKNOWN_CALLER, parse_user_target, tool_target
from .schedule_tools import FALLBACK_ERROR

NOTION_DISABLED = (
    "Notion 未启用：请先在插件配置的「外部服务」一节填写 "
    "notion_token 与 notion_databases"
)
TOOL_NOT_ENABLED = "当前调用者未获 Notion 工具授权，请检查插件配置中的 user_ids。"
MAX_LIMIT = 100
DEFAULT_LIMIT = 20
MAX_RECENT = 50
DEFAULT_RECENT = 10


def _client_of(plugin):
    return getattr(plugin, "notion_client", None) if plugin is not None else None


def _log(plugin):
    return plugin.ctx.logger


def _reject_unlisted_target(plugin, target: str) -> str | None:
    if target in _allowed_targets(plugin):
        return None
    return TOOL_NOT_ENABLED


def _allowed_targets(plugin) -> set[str]:
    conf = getattr(getattr(plugin, "config", None), "basic", None)
    result = set()
    for raw in getattr(conf, "user_ids", None) or []:
        platform, bare = parse_user_target(str(raw))
        if bare:
            result.add(f"{platform}:{bare}")
    return result


async def _guard(plugin, context) -> tuple[object | None, str]:
    """返回 (客户端, 空串) 或 (None, 拒绝理由)。"""
    target = tool_target(context)
    if not target:
        return None, UNKNOWN_CALLER
    rejection = _reject_unlisted_target(plugin, target)
    if rejection:
        return None, rejection
    await plugin._ensure_services()
    client = _client_of(plugin)
    if client is None:
        return None, NOTION_DISABLED
    return client, ""


def _as_mapping(value, label: str):
    """接受 dict、JSON 字符串或 None。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise NotionValueError(f"{label} 需要 JSON；解析失败：{exc}") from exc
    if not isinstance(parsed, dict):
        raise NotionValueError(f"{label} 需要 JSON 对象，收到 {type(parsed).__name__}")
    return parsed


def _title_of(page: dict, properties: dict) -> str:
    for name, schema in properties.items():
        if schema.get("type") == "title":
            return property_text((page.get("properties") or {}).get(name)) or "(无标题)"
    return "(无标题)"


def _format_rows(rows, properties) -> str:
    if not rows:
        return "没有符合条件的页面。"
    lines = []
    for index, page in enumerate(rows, start=1):
        props = page.get("properties") or {}
        title = _title_of(page, properties)
        parts = []
        for name, schema in properties.items():
            if schema.get("type") == "title":
                continue
            text = property_text(props.get(name))
            if text:
                parts.append(f"{name}={text}")
        detail = "；".join(parts[:8])
        lines.append(f"{index}. {title}（id={page.get('id', '')}）{detail}")
    return "\n".join(lines)


async def list_databases(
    plugin,
    with_schema: bool = False,
    query: str = "",
    context: dict | None = None,
) -> str:
    """列配置里的库（可带属性结构）；给了 query 就改搜工作区。"""
    client, rejection = await _guard(plugin, context)
    if client is None:
        return rejection
    try:
        keyword = str(query or "").strip()
        if keyword:
            found = await client.search(keyword, limit=10)
            if not found:
                return f"工作区里没有搜到与「{keyword}」相关的数据库；请确认库已分享给集成。"
            lines = [f"搜索「{keyword}」找到 {len(found)} 个结果："]
            for item in found:
                title = "、".join(
                    str(part.get("plain_text") or "")
                    for part in item.get("title") or []
                    if isinstance(part, dict)
                )
                lines.append(f"- {title or '(未命名)'}（id={item.get('id', '')}）")
            lines.append(
                "把上面的 id 填进 notion_databases 配置，或直接作为 database 参数使用。"
            )
            return "\n".join(lines)

        databases = await client.configured_databases()
        if not databases:
            return f"{NOTION_DISABLED}（notion_databases 为空）"
        lines = [f"共 {len(databases)} 个已配置的 Notion 数据库："]
        for entry in databases:
            if entry.get("error"):
                lines.append(
                    f"- {entry['label']}（id={entry['handle']}）读取失败：{entry['error']}"
                )
                continue
            lines.append(
                f"- {entry['label']}（id={entry['database_id']}，"
                f"data_source={','.join(entry['data_sources'])}）"
            )
            if with_schema:
                for line in describe_lines(entry["properties"]):
                    lines.append(f"    {line}")
        return "\n".join(lines)
    except (NotionError, NotionValueError) as exc:
        return f"读取 Notion 数据库失败：{exc}"
    except Exception:
        _log(plugin).exception("Notion 列表工具失败")
        return f"读取 Notion 数据库失败，{FALLBACK_ERROR}"


async def query_database(
    plugin,
    database: str = "",
    filter=None,
    sorts=None,
    limit=None,
    context: dict | None = None,
) -> str:
    """按过滤与排序条件查询页面。"""
    client, rejection = await _guard(plugin, context)
    if client is None:
        return rejection
    try:
        handle = client.handle_for(database or "")
        if not handle:
            return f"{NOTION_DISABLED}（notion_databases 为空）"
        filter_spec = _as_mapping(filter, "filter")
        if isinstance(sorts, str) and sorts.strip():
            try:
                sorts = json.loads(sorts)
            except ValueError as exc:
                raise NotionValueError(f"sorts 需要 JSON；解析失败：{exc}") from exc
        try:
            count = int(str(limit or DEFAULT_LIMIT).strip())
        except ValueError:
            count = DEFAULT_LIMIT
        count = max(1, min(count, MAX_LIMIT))

        info = await client.describe(handle)
        rows = await client.query(handle, filter=filter_spec, sorts=sorts, limit=count)
        header = f"库「{info.get('title') or handle}」查询到 {len(rows)} 条"
        if not rows:
            return (
                header + "：没有符合条件的页面。可以放宽 filter，"
                "或用 notion_list_databases 查看属性名与可选项。"
            )
        return header + "：\n" + _format_rows(rows, info["properties"])
    except (NotionError, NotionValueError) as exc:
        return f"查询 Notion 失败：{exc}"
    except Exception:
        _log(plugin).exception("Notion 查询工具失败")
        return f"查询 Notion 失败，{FALLBACK_ERROR}"


async def recent_todos(
    plugin,
    database: str = "",
    limit=None,
    include_completed=False,
    context: dict | None = None,
) -> str:
    """列出最近的待办，默认跳过已完成与已搁置、按截止日升序。"""
    client, rejection = await _guard(plugin, context)
    if client is None:
        return rejection
    try:
        handle = ""
        if str(database or "").strip():
            handle = client.handle_for(database)
            if not handle:
                return f"{NOTION_DISABLED}（notion_databases 为空）"
        try:
            count = int(str(limit or DEFAULT_RECENT).strip())
        except ValueError:
            count = DEFAULT_RECENT
        count = max(1, min(count, MAX_RECENT))

        rows = await client.recent_todos(
            handle, limit=count, include_completed=bool(include_completed)
        )
        if not rows:
            return (
                "没有找到待办。可以用 notion_query_database 放宽条件，"
                "或用 notion_list_databases 查看库与属性。"
            )
        order = "按最近修改倒序" if include_completed else "按截止日升序"
        lines = [f"最近 {len(rows)} 条待办（{order}）："]
        for index, row in enumerate(rows, start=1):
            parts = [
                str(value)
                for value in (
                    row.get("ddl") or "无截止",
                    row.get("status") or "",
                    row.get("db_name") or "",
                )
                if str(value)
            ]
            lines.append(
                f"{index}. {row.get('title', '')}（{' | '.join(parts)}，"
                f"id={row.get('page_id', '')}）"
            )
        return "\n".join(lines)
    except (NotionError, NotionValueError) as exc:
        return f"读取 Notion 待办失败：{exc}"
    except Exception:
        _log(plugin).exception("Notion 待办工具失败")
        return f"读取 Notion 待办失败，{FALLBACK_ERROR}"


async def create_page(
    plugin,
    database: str = "",
    properties=None,
    context: dict | None = None,
) -> str:
    """在库里新建一页。"""
    client, rejection = await _guard(plugin, context)
    if client is None:
        return rejection
    try:
        handle = client.handle_for(database or "")
        if not handle:
            return f"{NOTION_DISABLED}（notion_databases 为空）"
        values = _as_mapping(properties, "properties")
        if not values:
            return '请给出要写入的属性，例如 {"内容": "写开题报告"}'
        info = await client.describe(handle)
        page = await client.create_page(handle, values)
        title = _title_of(page, info["properties"])
        return (
            f"已在「{info.get('title') or handle}」新建页面："
            f"{title}（id={page.get('id', '')}）"
        )
    except (NotionError, NotionValueError) as exc:
        return f"新建页面失败：{exc}"
    except Exception:
        _log(plugin).exception("Notion 新建页面工具失败")
        return f"新建页面失败，{FALLBACK_ERROR}"


async def update_page(
    plugin,
    page_id: str = "",
    properties=None,
    archive=None,
    context: dict | None = None,
) -> str:
    """修改页面属性，或调整归档状态。"""
    client, rejection = await _guard(plugin, context)
    if client is None:
        return rejection
    try:
        identifier = str(page_id or "").strip()
        if not identifier:
            return "请提供 page_id；可以用 notion_query_database 查到"
        values = _as_mapping(properties, "properties")
        if values is None and archive is None:
            return "没有要修改的内容：请给 properties 或 archive"
        page = await client.update_page(
            identifier,
            properties=values,
            archive=None if archive is None else bool(archive),
        )
        changed = "、".join(values) if values else ""
        action = "已归档" if page.get("in_trash") else "已更新"
        detail = f"属性：{changed}" if changed else "归档状态"
        return f"{action}页面（id={page.get('id') or identifier}），{detail}"
    except (NotionError, NotionValueError) as exc:
        return f"修改页面失败：{exc}"
    except Exception:
        _log(plugin).exception("Notion 修改页面工具失败")
        return f"修改页面失败，{FALLBACK_ERROR}"
