"""Notion 官方 API 客户端：库解析、查询、页面写入与播报适配。

只做传输与编排：属性编解码在 :mod:`notion_props`，推送文案在 :mod:`notices`。
所有 Notion 侧的失败都抛 :class:`NotionError`，消息是可直接展示给用户的中文。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, tzinfo
from typing import Any

import aiohttp

from .notion_props import (
    CHECKBOX_OPS,
    CHOICE_OPS,
    DATE_OPS,
    LIST_OPS,
    NUMBER_OPS,
    TEXT_OPS,
    UNARY_OPS,
    NotionValueError,
    checkbox_payload,
    complete_options,
    date_property,
    find_property,
    normalize_moment,
    option_names,
    property_payload,
    property_text,
    rich_text_text,
    status_property,
    title_property,
    type_of,
)

API_BASE = "https://api.notion.com/v1"
NOTION_VERSION = "2026-03-11"
DEFAULT_TIMEOUT = 30
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER = 30
MIN_QUERY_INTERVAL = 0.34
MIN_REQUEST_INTERVAL = 0.05
SCHEMA_TTL = 300
PENDING_TTL = 300
MAX_PENDING_ROWS = 300
DEFAULT_RECENT_ROWS = 10
MAX_RECENT_ROWS = 50
MAX_PAGE_SIZE = 100
MAX_RESULT_LIMIT = 10_000

_RETRY_STATUSES = frozenset({429, 529})
_STATUS_HINTS = {
    400: "请求体被 Notion 拒绝，检查属性名与选项是否与库结构一致",
    401: "令牌无效或已被撤销，请在 Notion 重新创建个人访问令牌",
    403: "令牌身份没有该库的权限，确认令牌属于这个工作区、库还在工作区里；若用的是旧式连接令牌，需先在库页面把它添加为连接",
    404: "对象不存在，或令牌身份看不到这个库",
    409: "对象正被其它请求修改，请稍后重试",
    413: "请求体过大，请减少一次提交的属性数量",
    429: "请求过于频繁，Notion 限流后会自动重试",
}


class NotionError(Exception):
    """Notion 调用失败；``message`` 已包含状态码与处理提示。"""

    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class NotionClient:
    """面向数据库（data source）的 Notion 客户端。

    ``databases`` 是 ``[(名称, 库 ID 或 data source ID), ...]``；名称为空时用
    Notion 里的库标题。``sleep`` / ``clock`` / ``session`` 可注入，便于离线测试。
    """

    def __init__(
        self,
        api_key: str = "",
        databases: list[tuple[str, str]] | None = None,
        timezone: tzinfo | None = None,
        *,
        ignored_statuses: list[str] | None = None,
        due_horizon_days: int = 7,
        logger: logging.Logger | None = None,
        session: Any = None,
        sleep: Any = None,
        clock: Any = None,
    ):
        self._api_key = (api_key or "").strip()
        self._tz = timezone
        self._databases = [
            (str(name).strip(), str(value).strip())
            for name, value in (databases or [])
            if str(value).strip()
        ]
        self._ignored = [
            str(item).strip() for item in (ignored_statuses or []) if str(item).strip()
        ]
        self._horizon = max(0, int(due_horizon_days))
        self._logger = logger or logging.getLogger(__name__)
        self._session = session
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic

        self._resolved: dict[str, dict[str, Any]] = {}
        self._schemas: dict[str, tuple[float, dict[str, Any]]] = {}
        self._pending: tuple[float, list[dict[str, Any]]] | None = None
        self._last_query_at = 0.0
        self._last_request_at = 0.0

    # ── 基础 ────────────────────────────────────────────────

    def _now(self) -> datetime:
        return datetime.now(self._tz) if self._tz else datetime.now()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    async def _get_session(self) -> Any:
        if self._session is None or getattr(self._session, "closed", False):
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        session = self._session
        self._session = None
        if session is not None and not getattr(session, "closed", True):
            await session.close()

    def invalidate(self) -> None:
        """写入后清掉播报缓存，下次读取拿最新数据。"""
        self._pending = None

    def _warn(self, template: str, *args: Any) -> None:
        try:
            self._logger.warning(template, *args)
        except Exception:  # noqa: BLE001 - 日志失败不影响业务
            pass

    # ── HTTP ────────────────────────────────────────────────

    async def _throttle(self, is_query: bool) -> None:
        gap = MIN_QUERY_INTERVAL if is_query else MIN_REQUEST_INTERVAL
        last = self._last_query_at if is_query else self._last_request_at
        delay = gap - (self._clock() - last)
        if delay > 0:
            await self._sleep(delay)
        if is_query:
            self._last_query_at = self._clock()
        else:
            self._last_request_at = self._clock()

    async def _read_body(self, response: Any) -> Any:
        try:
            text = await response.text()
        except Exception:  # noqa: BLE001 - 读体失败按空响应处理
            return {}
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {"message": text[:200]}

    def _error(self, status: int, body: Any) -> NotionError:
        code = ""
        message = ""
        if isinstance(body, dict):
            code = str(body.get("code") or "")
            message = str(body.get("message") or "")
        elif body:
            message = str(body)[:200]
        hint = _STATUS_HINTS.get(status, "")
        detail = f"{code}: {message}" if code else message
        text = f"Notion 返回 {status}"
        if detail:
            text += f"（{detail}）"
        if hint:
            text += f"；{hint}"
        return NotionError(text, status=status, code=code)

    async def _retry_delay(self, response: Any, attempt: int) -> float:
        raw = None
        headers = getattr(response, "headers", None)
        if headers:
            try:
                raw = headers.get("Retry-After")
            except Exception:  # noqa: BLE001 - 头部读取失败按默认退避
                raw = None
        try:
            delay = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            delay = 0.0
        if delay <= 0:
            delay = min(2.0**attempt, 8.0)
        return min(delay, MAX_RETRY_AFTER)

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        query: bool = False,
    ) -> Any:
        url = f"{API_BASE}/{path.lstrip('/')}"
        headers = self._headers()
        last_error: Exception | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._throttle(query)
            try:
                session = await self._get_session()
                async with session.request(
                    method,
                    url,
                    headers=headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
                ) as response:
                    status = int(getattr(response, "status", 0))
                    if status in _RETRY_STATUSES or status >= 500:
                        if attempt >= MAX_ATTEMPTS:
                            raise self._error(status, await self._read_body(response))
                        await self._sleep(await self._retry_delay(response, attempt))
                        continue
                    body = await self._read_body(response)
                    if status in (0, 200, 201, 204):
                        return body
                    raise self._error(status, body)
            except NotionError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= MAX_ATTEMPTS:
                    break
                await self._sleep(min(0.5 * attempt, 5))
        raise NotionError(
            f"连接 Notion 失败（已重试 {MAX_ATTEMPTS} 次）：{last_error}"
        ) from last_error

    # ── 库解析与 schema ─────────────────────────────────────

    async def resolve_database(self, handle: str) -> dict[str, Any]:
        """把库 ID / data source ID 解析成 ``{database_id, data_sources, title}``。"""
        key = (handle or "").strip()
        if not key:
            raise NotionError("数据库 ID 为空，请先在配置里填写")
        cached = self._resolved.get(key)
        if cached is not None:
            return cached

        dashed = _dash_id(key)
        info: Any = None
        try:
            info = await self._request("GET", f"databases/{dashed}")
        except NotionError as exc:
            if exc.status != 404:
                raise
        if info is None:
            source = await self._request("GET", f"data_sources/{dashed}")
            if not isinstance(source, dict):
                raise NotionError(f"无法解析数据库 {key}")
            resolved = {
                "database_id": str(
                    (source.get("parent") or {}).get("database_id") or ""
                ),
                "data_sources": [str(source.get("id") or dashed)],
                "title": rich_text_text(source.get("title")),
            }
        else:
            data_sources = [
                str(item.get("id") or "")
                for item in info.get("data_sources") or []
                if isinstance(item, dict) and item.get("id")
            ]
            if not data_sources:
                raise NotionError(
                    f"数据库 {key} 没有可查询的 data source；请确认它是新版数据库"
                )
            resolved = {
                "database_id": str(info.get("id") or dashed),
                "data_sources": data_sources,
                "title": rich_text_text(info.get("title")),
            }
        by_dash = {
            str(value).replace("-", ""): resolved for value in resolved["data_sources"]
        }
        self._resolved.update({key: resolved, dashed: resolved, **by_dash})
        return resolved

    async def describe(self, handle: str) -> dict[str, Any]:
        """库的结构：``{handle, title, database_id, data_sources, properties}``。"""
        resolved = await self.resolve_database(handle)
        key = f"{resolved['database_id']}|{','.join(resolved['data_sources'])}"
        cached = self._schemas.get(key)
        if cached is not None and self._clock() - cached[0] < SCHEMA_TTL:
            return cached[1]

        properties: dict[str, dict[str, Any]] = {}
        data_sources: list[str] = []
        title = resolved["title"]
        for data_source_id in resolved["data_sources"]:
            source = await self._request("GET", f"data_sources/{data_source_id}")
            if not isinstance(source, dict):
                raise NotionError(f"无法读取 data source {data_source_id}")
            data_sources.append(str(source.get("id") or data_source_id))
            title = title or rich_text_text(source.get("title"))
            for name, schema in (source.get("properties") or {}).items():
                if name in properties or not isinstance(schema, dict):
                    continue
                merged = dict(schema)
                merged["name"] = name
                properties[name] = merged

        info = {
            "handle": handle,
            "title": title,
            "database_id": resolved["database_id"],
            "data_sources": data_sources,
            "properties": properties,
        }
        self._schemas[key] = (self._clock(), info)
        return info

    async def configured_databases(self) -> list[dict[str, Any]]:
        """配置里的库及其结构；单个库失败时带 ``error`` 而不中断。"""
        result: list[dict[str, Any]] = []
        for name, handle in self._databases:
            try:
                info = await self.describe(handle)
            except NotionError as exc:
                result.append(
                    {"label": name or handle, "handle": handle, "error": str(exc)}
                )
                continue
            result.append(
                {
                    "label": name or info["title"] or handle,
                    "handle": handle,
                    "title": info["title"],
                    "database_id": info["database_id"],
                    "data_sources": info["data_sources"],
                    "properties": info["properties"],
                }
            )
        return result

    def handle_for(self, key: str) -> str:
        """把库名、别名或 ID 换成库标识；空值退回第一个已配置的库。"""
        text = str(key or "").strip()
        if not text:
            return self._databases[0][1] if self._databases else ""
        for label, handle in self._databases:
            if text in (label, handle):
                return handle
        for label, handle in self._databases:
            if label and (text in label or label in text):
                return handle
        return text

    # ── 查询 ────────────────────────────────────────────────

    async def query(
        self,
        handle: str,
        *,
        filter: Any = None,
        sorts: Any = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """按原生或简化过滤条件查询，返回归一化的页面列表。"""
        info = await self.describe(handle)
        native_filter = (
            self.build_filter(info["properties"], filter) if filter else None
        )
        native_sorts = self.build_sorts(info["properties"], sorts) if sorts else None
        wanted = None
        if limit is not None:
            wanted = max(1, min(int(limit), MAX_RESULT_LIMIT))
        rows: list[dict[str, Any]] = []
        for data_source_id in info["data_sources"]:
            batch = await self._query_source(
                data_source_id, native_filter, native_sorts, wanted
            )
            rows.extend(batch)
            if wanted is not None and len(rows) >= wanted:
                break
        return rows[:wanted] if wanted is not None else rows

    async def _query_source(
        self,
        data_source_id: str,
        filter: Any,
        sorts: Any,
        limit: int | None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            payload: dict[str, Any] = {"page_size": MAX_PAGE_SIZE}
            if filter:
                payload["filter"] = filter
            if sorts:
                payload["sorts"] = sorts
            if cursor:
                payload["start_cursor"] = cursor
            body = await self._request(
                "POST", f"data_sources/{data_source_id}/query", payload, query=True
            )
            if not isinstance(body, dict):
                raise NotionError("Notion 查询返回了非预期的响应")
            for page in body.get("results") or []:
                rows.append(_normalize_page(page))
            if limit is not None and len(rows) >= limit:
                return rows[:limit]
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                return rows

    def build_filter(
        self, properties: dict[str, Any], spec: Any
    ) -> dict[str, Any] | None:
        """把 ``{property, equals}`` / ``{and|or: [...]}`` 编译成 Notion 过滤条件。"""
        if spec is None:
            return None
        if isinstance(spec, list):
            if not spec:
                return None
            children = [self.build_filter(properties, item) for item in spec]
            children = [item for item in children if item]
            if not children:
                return None
            return children[0] if len(children) == 1 else {"and": children}
        if not isinstance(spec, dict):
            raise NotionValueError(
                'filter 需要对象，例如 {"property": "进度", "equals": "未开始"}'
            )
        for combinator in ("and", "or"):
            if combinator in spec:
                children = spec[combinator]
                if not isinstance(children, list) or not children:
                    raise NotionValueError(f"{combinator} 需要一个非空的过滤条件数组")
                compiled = [self.build_filter(properties, child) for child in children]
                compiled = [item for item in compiled if item]
                if len(compiled) == 1:
                    return compiled[0]
                if not compiled:
                    return None
                return {combinator: compiled}

        raw_name = spec.get("property") or spec.get("name")
        if not raw_name:
            raise NotionValueError(
                '每个过滤条件都要给出 property，例如 {"property": "截止日", "on_or_before": "2026-03-11"}'
            )
        found = find_property(properties, str(raw_name))
        if found is None:
            raise NotionValueError(
                f"没有属性「{raw_name}」；可用属性：{_names(properties)}"
            )
        name, schema = found
        kind = type_of(schema)
        operators = _operators_for(kind)
        if not operators:
            raise NotionValueError(f"属性「{name}」的类型 {kind or '未知'} 不支持过滤")
        chosen = [
            (key, value)
            for key, value in spec.items()
            if key not in ("property", "name")
        ]
        if len(chosen) != 1:
            raise NotionValueError(
                f"属性「{name}」要且只给一个操作符，可用：{'、'.join(operators)}"
            )
        operator, raw_value = chosen[0]
        if operator not in operators:
            raise NotionValueError(
                f"属性「{name}」（{kind}）不支持操作符 {operator}；可用：{'、'.join(operators)}"
            )
        if operator in UNARY_OPS:
            return {"property": name, kind: {operator: True}}
        return {
            "property": name,
            kind: {operator: _filter_value(kind, name, raw_value)},
        }

    def build_sorts(
        self, properties: dict[str, Any], spec: Any
    ) -> list[dict[str, Any]]:
        """把 ``[{property, direction}]`` 校验成 Notion 排序数组。"""
        if spec is None:
            return []
        items = [spec] if isinstance(spec, dict) else spec
        if not isinstance(items, list):
            raise NotionValueError('sorts 需要对象数组，例如 [{"property": "截止日"}]')
        result: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise NotionValueError("sorts 的每一项都要是对象")
            direction = str(item.get("direction") or "ascending").strip().lower()
            if direction not in ("ascending", "descending"):
                raise NotionValueError(
                    f"direction 只能是 ascending 或 descending，收到 {direction!r}"
                )
            timestamp = str(item.get("timestamp") or "").strip()
            if timestamp:
                if timestamp not in ("created_time", "last_edited_time"):
                    raise NotionValueError(
                        "timestamp 排序只支持 created_time 与 last_edited_time"
                    )
                result.append({"timestamp": timestamp, "direction": direction})
                continue
            found = find_property(properties, str(item.get("property") or ""))
            if found is None:
                raise NotionValueError(
                    f"排序字段「{item.get('property')}」不存在；可用属性：{_names(properties)}"
                )
            name, schema = found
            kind = type_of(schema)
            if kind in ("relation", "rollup", "formula", "people", "files"):
                raise NotionValueError(f"属性「{name}」（{kind}）不支持排序")
            result.append({"property": name, "direction": direction})
        return result

    async def search(
        self, query: str = "", *, object_type: str = "data_source", limit: int = 10
    ) -> list[dict[str, Any]]:
        """搜索工作区里共享给集成的 data source（或页面）。"""
        payload: dict[str, Any] = {
            "page_size": max(1, min(int(limit), MAX_PAGE_SIZE)),
        }
        if query:
            payload["query"] = query
        if object_type in ("page", "data_source"):
            payload["filter"] = {"property": "object", "value": object_type}
        body = await self._request("POST", "search", payload)
        if not isinstance(body, dict):
            return []
        return [item for item in body.get("results") or [] if isinstance(item, dict)]

    # ── 写入 ────────────────────────────────────────────────

    def encode_properties(self, properties: dict[str, Any], raw: Any) -> dict[str, Any]:
        """把 ``{属性名: 简单值}`` 编成 Notion 写入结构。"""
        data = raw
        if isinstance(data, str):
            text = data.strip()
            if not text:
                raise NotionValueError("properties 为空，至少要给一个属性")
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise NotionValueError(
                    f"properties 需要 JSON 对象，解析失败：{exc}"
                ) from exc
        if not isinstance(data, dict) or not data:
            raise NotionValueError(
                'properties 需要一个非空对象，例如 {"内容": "写开题报告", "截止日": "2026-03-11"}'
            )
        payload: dict[str, Any] = {}
        for key, value in data.items():
            found = find_property(properties, str(key))
            if found is None:
                raise NotionValueError(
                    f"没有属性「{key}」；可用属性：{_names(properties)}"
                )
            name, schema = found
            payload[name] = property_payload(schema, value)
        return payload

    async def create_page(self, handle: str, properties: Any) -> dict[str, Any]:
        """在数据库里新建一页。标题属性必须出现。"""
        info = await self.describe(handle)
        schema = info["properties"]
        payload = self.encode_properties(schema, properties)
        title = title_property(schema)
        if title and title not in payload:
            raise NotionValueError(
                f"缺少标题属性「{title}」，请在 properties 里给出「{title}」"
            )
        last_error: NotionError | None = None
        for data_source_id in info["data_sources"]:
            try:
                page = await self._request(
                    "POST",
                    "pages",
                    {
                        "parent": {
                            "type": "data_source_id",
                            "data_source_id": data_source_id,
                        },
                        "properties": payload,
                    },
                )
            except NotionError as exc:
                last_error = exc
                if exc.status not in (400, 404):
                    raise
                continue
            self.invalidate()
            return _normalize_page(page)
        if last_error is not None:
            raise last_error
        raise NotionError("数据库没有可写入的 data source")

    async def page_schema(self, page_id: str) -> dict[str, Any]:
        """按页面所属 data source 取回该库的属性结构。"""
        page = await self._request("GET", f"pages/{_dash_id(page_id)}")
        if not isinstance(page, dict):
            raise NotionError(f"无法读取页面 {page_id}")
        parent = page.get("parent") or {}
        data_source_id = str(parent.get("data_source_id") or "")
        if data_source_id:
            return await self.describe(data_source_id)
        database_id = str(parent.get("database_id") or "")
        if database_id:
            return await self.describe(database_id)
        raise NotionError("该页面不在数据库里，没有可用的属性结构")

    async def update_page(
        self,
        page_id: str,
        *,
        properties: Any = None,
        archive: bool | None = None,
    ) -> dict[str, Any]:
        """改属性或归档（``in_trash``）一个页面。"""
        if not str(page_id or "").strip():
            raise NotionValueError("page_id 不能为空")
        payload: dict[str, Any] = {}
        if properties is not None:
            info = await self.page_schema(page_id)
            payload["properties"] = self.encode_properties(
                info["properties"], properties
            )
        if archive is not None:
            payload["in_trash"] = bool(archive)
        if not payload:
            raise NotionValueError("没有要修改的内容：请给 properties 或 archive")
        page = await self._request("PATCH", f"pages/{_dash_id(page_id)}", payload)
        self.invalidate()
        return _normalize_page(page)

    # ── 播报适配 ────────────────────────────────────────────

    async def pending_tasks(
        self, use_cache: bool = True
    ) -> list[dict[str, Any]] | None:
        """未完成任务；任一库读取失败返回 ``None``（区别于「确实没有待办」）。"""
        if not self._databases:
            return []
        cached = self._pending
        if use_cache and cached is not None:
            if self._clock() - cached[0] < PENDING_TTL:
                return cached[1]

        rows: list[dict[str, Any]] = []
        for name, handle in self._databases:
            batch = await self._pending_from(name, handle)
            if batch is None:
                return None
            rows.extend(batch)

        rows.sort(
            key=lambda row: (
                self._ddl_sort(row.get("ddl")),
                row.get("db_name", ""),
                row.get("title", ""),
            )
        )
        self._pending = (self._clock(), rows)
        return rows

    async def _pending_from(
        self, name: str, handle: str
    ) -> list[dict[str, Any]] | None:
        try:
            info = await self.describe(handle)
            return await self._pending_rows(name, handle, info)
        except Exception as exc:  # noqa: BLE001 - 单个库失败不拖垮整份播报
            self._warn("Notion 读取失败 db=%s: %s", name or handle, exc)
            return None

    async def _pending_rows(
        self, name: str, handle: str, info: dict[str, Any]
    ) -> list[dict[str, Any]]:
        schema = info["properties"]
        status = status_property(schema)
        title_name = title_property(schema)
        due_name = date_property(schema)

        status_name = ""
        skip: set[str] = set()
        conditions: list[dict[str, Any]] = []
        if status is not None:
            status_name, status_schema = status
            skip = set(self._ignored) | complete_options(status_schema)
            existing = set(option_names(status_schema))
            conditions.extend(
                {"property": status_name, "does_not_equal": option}
                for option in sorted(skip & existing)
            )
        if due_name and self._horizon > 0:
            horizon = (self._now() + timedelta(days=self._horizon)).strftime("%Y-%m-%d")
            conditions.append(
                {
                    "or": [
                        {"property": due_name, "is_empty": True},
                        {"property": due_name, "on_or_before": horizon},
                    ]
                }
            )

        spec: Any = None
        if len(conditions) == 1:
            spec = conditions[0]
        elif conditions:
            spec = {"and": conditions}
        sorts = [{"property": due_name, "direction": "ascending"}] if due_name else None
        label = name or info.get("title") or handle
        pages = await self.query(
            handle, filter=spec, sorts=sorts, limit=MAX_PENDING_ROWS
        )

        rows: list[dict[str, Any]] = []
        for page in pages:
            row = _todo_row(page, label, status_name, title_name, due_name)
            if row["status"] in skip:
                continue
            rows.append(row)
        return rows

    async def recent_todos(
        self,
        handle: str = "",
        limit: int = DEFAULT_RECENT_ROWS,
        include_completed: bool = False,
    ) -> list[dict[str, Any]]:
        """按库取最近的待办；``handle`` 为空时合并全部已配置的库。

        ``include_completed`` 为真时不再过滤状态，改按最近编辑时间倒序，
        用于找回刚被改过状态（含误标为已完成）的那条。
        """
        wanted = max(1, min(int(limit), MAX_RECENT_ROWS))
        targets = list(self._databases)
        if handle:
            label = next((name for name, item in targets if item == handle), "")
            targets = [(label, handle)]

        rows: list[dict[str, Any]] = []
        for name, item in targets:
            info = await self.describe(item)
            schema = info["properties"]
            status = status_property(schema)
            title_name = title_property(schema)
            due_name = date_property(schema)
            status_name = status[0] if status is not None else ""

            skip: set[str] = set()
            spec: Any = None
            if status is not None and not include_completed:
                skip = set(self._ignored) | complete_options(status[1])
                existing = set(option_names(status[1]))
                conditions = [
                    {"property": status_name, "does_not_equal": option}
                    for option in sorted(skip & existing)
                ]
                if len(conditions) == 1:
                    spec = conditions[0]
                elif conditions:
                    spec = {"and": conditions}

            sorts: Any
            if include_completed:
                sorts = [{"timestamp": "last_edited_time", "direction": "descending"}]
            elif due_name:
                sorts = [{"property": due_name, "direction": "ascending"}]
            else:
                sorts = None

            label = name or info.get("title") or item
            pages = await self.query(item, filter=spec, sorts=sorts, limit=wanted)
            for page in pages:
                row = _todo_row(page, label, status_name, title_name, due_name)
                if row["status"] in skip:
                    continue
                row["edited"] = str(page.get("last_edited_time") or "")
                rows.append(row)

        if include_completed:
            rows.sort(key=lambda row: str(row.get("edited") or ""), reverse=True)
        else:
            rows.sort(
                key=lambda row: (
                    self._ddl_sort(row.get("ddl")),
                    row.get("db_name", ""),
                    row.get("title", ""),
                )
            )
        return rows[:wanted]

    def _ddl_sort(self, ddl: Any) -> datetime:
        text = str(ddl or "").strip()
        if not text:
            return datetime.max
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return datetime.max
        try:
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(self._tz) if self._tz else parsed
        except (OverflowError, ValueError):
            pass
        return parsed.replace(tzinfo=None)


def _dash_id(value: str) -> str:
    """把 32 位无连字符 ID 补成 UUID 形式；其它形式原样返回。"""
    text = str(value or "").strip()
    compact = text.replace("-", "")
    if len(compact) == 32 and all(char in "0123456789abcdefABCDEF" for char in compact):
        compact = compact.lower()
        return (
            f"{compact[:8]}-{compact[8:12]}-{compact[12:16]}-"
            f"{compact[16:20]}-{compact[20:]}"
        )
    return text


def _names(properties: dict[str, Any]) -> str:
    names = "、".join(str(name) for name in properties)
    return names or "(空)"


def _operators_for(kind: str) -> tuple[str, ...]:
    if kind == "title" or kind == "rich_text":
        return TEXT_OPS
    if kind == "url" or kind == "email" or kind == "phone_number":
        return ("equals", "does_not_equal", "contains", "does_not_contain")
    if kind == "number":
        return NUMBER_OPS
    if kind in ("select", "status"):
        return CHOICE_OPS
    if kind in ("multi_select", "people", "relation"):
        return LIST_OPS
    if kind == "date":
        return DATE_OPS
    if kind == "checkbox":
        return CHECKBOX_OPS
    return ()


def _filter_value(kind: str, name: str, raw: Any) -> Any:
    if kind in ("title", "rich_text"):
        return str(raw if raw is not None else "")
    if kind in ("url", "email", "phone_number"):
        return str(raw or "")
    if kind == "number":
        if isinstance(raw, bool):
            raise NotionValueError(f"属性「{name}」是数字类型，不要给 true/false")
        try:
            number = float(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise NotionValueError(
                f"属性「{name}」是数字类型，{raw!r} 不是数字"
            ) from exc
        return int(number) if number.is_integer() else number
    if kind in ("select", "status"):
        text = str(raw.get("name") or "") if isinstance(raw, dict) else str(raw or "")
        text = text.strip()
        if not text:
            raise NotionValueError(f"属性「{name}」的过滤值不能为空")
        return text
    if kind == "multi_select":
        text = str(raw.get("name") or "") if isinstance(raw, dict) else str(raw or "")
        text = text.strip()
        if not text:
            raise NotionValueError(f"属性「{name}」的过滤值不能是空选项")
        return text
    if kind in ("people", "relation"):
        text = str(raw.get("id") or "") if isinstance(raw, dict) else str(raw or "")
        text = text.strip()
        if not text:
            raise NotionValueError(f"属性「{name}」的过滤值需要一个 ID")
        return text
    if kind == "date":
        return normalize_moment(raw)
    if kind == "checkbox":
        return checkbox_payload(raw)
    raise NotionValueError(f"属性「{name}」的类型 {kind} 不支持过滤")


def _todo_row(
    page: dict[str, Any],
    label: str,
    status_name: str,
    title_name: str,
    due_name: str,
) -> dict[str, Any]:
    """把页面归一化成播报与待办列表共用的一行。"""
    props = page.get("properties") or {}
    ddl = ""
    if due_name:
        raw = props.get(due_name)
        container = raw.get("date") if isinstance(raw, dict) else None
        if isinstance(container, dict):
            ddl = str(container.get("start") or "")
    title = property_text(props.get(title_name)) if title_name else ""
    return {
        "page_id": page.get("id", ""),
        "db_name": label,
        "title": title or "(无标题)",
        "status": property_text(props.get(status_name)) if status_name else "",
        "ddl": ddl,
        "url": page.get("url", ""),
    }


def _normalize_page(page: Any) -> dict[str, Any]:
    raw = page if isinstance(page, dict) else {}
    properties = raw.get("properties")
    return {
        "id": str(raw.get("id") or ""),
        "url": str(raw.get("url") or ""),
        "created_time": str(raw.get("created_time") or ""),
        "last_edited_time": str(raw.get("last_edited_time") or ""),
        "in_trash": bool(raw.get("in_trash")),
        "properties": properties if isinstance(properties, dict) else {},
    }
