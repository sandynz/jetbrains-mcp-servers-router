#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=1.27.1,<2",
#   "httpx>=0.27",
# ]
# ///
"""
JetBrains MCP Router — routes MCP tool calls to the correct JetBrains IDE.

Exposes a single MCP server over stdio. On each tool call it:
  1. Resolves the project path (from ``projectPath`` arg → env var → CWD)
  2. Looks up a file-based cache for the IDE URL that owns that project
  3. On cache miss, checks known IDEs before remaining ports and calls
     ``get_repositories`` on each responding IDE to find the right one
  4. Forwards the call to the correct IDE's ``/stream`` endpoint (MCP
     Streamable HTTP), injecting the resolved ``projectPath`` into the args

Environment variables
---------------------
JBMCP_PORT_START       First port to probe  (default: 64342)
JBMCP_PORT_COUNT       Number of ports      (default: 220)
JBMCP_HOST             IDE host             (default: 127.0.0.1)
JBMCP_CACHE            Cache file path      (default: ~/.jetbrains-mcp-servers-router/cache.json)
JBMCP_DEFAULT_PROJECT  Fallback project when no projectPath in args and CWD unknown
JBMCP_CONNECT_TIMEOUT  HTTP connect timeout in seconds (default: 1.5)
JBMCP_READ_TIMEOUT     HTTP read timeout in seconds; 0/none disables it (default: 60)
JBMCP_PROBE_TIMEOUT    Read timeout in seconds for routing probes and their handshake;
                         0/none disables it (default: 10)
JBMCP_WRITE_TIMEOUT    HTTP write timeout in seconds (default: 10)
JBMCP_POOL_TIMEOUT     HTTP pool timeout in seconds (default: 5)
JBMCP_TIMEOUT_GRACE    Extra seconds added when deriving router timeout from tool timeout
                         (default: 5)
JBMCP_DEBUG            Set to 1 to include DEBUG messages on stderr
JBMCP_LOG_FILE         Log file path (default: ~/.jetbrains-mcp-servers-router/router.log);
                         set to empty string to disable file logging
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import math
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum, auto
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from time import monotonic, perf_counter, sleep
from typing import Any

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import ValidationError

_PACKAGE = "jetbrains-mcp-servers-router"
try:
    _VERSION = version(_PACKAGE)
except PackageNotFoundError:  # Standalone execution via uv run router.py
    _VERSION = "dev"

log = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────

def _configured_ports() -> range | tuple[int, ...]:
    explicit = os.environ.get("JBMCP_PORTS", "").strip()
    if explicit:
        try:
            ports = tuple(dict.fromkeys(int(p) for p in explicit.split(",")))
        except ValueError as exc:
            raise ValueError("JBMCP_PORTS must be a comma-separated list of integers") from exc
        if not all(1 <= p <= 65535 for p in ports):
            raise ValueError("JBMCP_PORTS must contain ports between 1 and 65535")
        return ports

    start = int(os.environ.get("JBMCP_PORT_START", "64342"))
    count = int(os.environ.get("JBMCP_PORT_COUNT", "220"))
    if not 1 <= start <= 65535 or count < 1:
        raise ValueError("JBMCP_PORT_START must be 1–65535 and JBMCP_PORT_COUNT must be positive")
    return range(start, min(start + count, 65536))


_PORTS = _configured_ports()
_PROBE_BATCH_SIZE = 220
_HTTP_LIMITS = httpx.Limits(max_connections=_PROBE_BATCH_SIZE + 20, max_keepalive_connections=20)
_HOST = os.environ.get("JBMCP_HOST", "127.0.0.1")


def _configured_cache_path() -> Path:
    default = Path.home() / ".jetbrains-mcp-servers-router" / "cache.json"
    return Path(os.environ.get("JBMCP_CACHE", str(default)))


_CACHE_PATH = _configured_cache_path()
_TIMEOUT_UNSET = object()


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0, got {raw!r}")
    return value


def _optional_float_env(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    if raw.lower() in {"0", "none", "null", "off", "disabled"}:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number or 'none', got {raw!r}") from exc
    if value <= 0:
        return None
    return value


def _probe_timeout_env() -> float | None:
    raw = os.environ.get("JBMCP_PROBE_TIMEOUT")
    if not raw:
        return 10.0
    if raw.lower() in {"none", "null", "off", "disabled"}:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"JBMCP_PROBE_TIMEOUT must be a number or 'none', got {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"JBMCP_PROBE_TIMEOUT must be finite, got {raw!r}")
    return value if value > 0 else None


_CONNECT_TIMEOUT_SECONDS = _float_env("JBMCP_CONNECT_TIMEOUT", 1.5)
_READ_TIMEOUT_SECONDS = _optional_float_env("JBMCP_READ_TIMEOUT", 60.0)
_PROBE_TIMEOUT_SECONDS = _probe_timeout_env()
_WRITE_TIMEOUT_SECONDS = _float_env("JBMCP_WRITE_TIMEOUT", 10.0)
_POOL_TIMEOUT_SECONDS = _float_env("JBMCP_POOL_TIMEOUT", 5.0)
_TIMEOUT_GRACE_SECONDS = _optional_float_env("JBMCP_TIMEOUT_GRACE", 5.0) or 0.0


def _stream_url(port: int) -> str:
    return f"http://{_HOST}:{port}/stream"


def _port_description() -> str:
    if isinstance(_PORTS, range):
        return f"{_PORTS.start}–{_PORTS.stop - 1}"
    return ", ".join(map(str, _PORTS))


def _port_batches() -> Iterator[range | tuple[int, ...]]:
    for offset in range(0, len(_PORTS), _PROBE_BATCH_SIZE):
        yield _PORTS[offset:offset + _PROBE_BATCH_SIZE]


# ── Path normalisation ────────────────────────────────────────────────────────


def _norm(p: str) -> str:
    """Resolve and case-fold (Windows) a path for stable cache keys."""
    resolved = str(Path(p).resolve())
    return resolved.casefold() if sys.platform == "win32" else resolved


# ── Persistent route cache ────────────────────────────────────────────────────

_route_cache: dict[str, str] = {}  # normalised project path → IDE stream URL
_LOCK_TIMEOUT = 0.5


@contextmanager
def _cache_lock() -> Iterator[None]:
    # The cache itself is replaced on each write, so lock a stable sibling file.
    with _CACHE_PATH.with_name(_CACHE_PATH.name + ".lock").open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)  # locking starts at the current position
        else:
            import fcntl

        deadline = monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                if sys.platform == "win32":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for cache lock") from exc
                sleep(min(0.01, remaining))
        try:
            yield
        finally:
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _read_cache(allowed: set[str]) -> dict[str, str]:
    try:
        data = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError) as exc:
        log.warning("Ignoring corrupt cache %s: %s", _CACHE_PATH, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: url for key, url in data.items() if isinstance(url, str) and url in allowed}


def _load_cache() -> None:
    try:
        routes = _read_cache({_stream_url(port) for port in _PORTS})
        _route_cache.update(routes)
        log.info("Loaded %d route(s) from %s", len(routes), _CACHE_PATH)
    except Exception as exc:
        log.error("Cache load failed: %s", exc)


def _save_cache(path: str, url: str | None, *, expected_url: str | None = None) -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _cache_lock():
            allowed = {_stream_url(port) for port in _PORTS}
            routes = _read_cache(allowed)
            if url is None and expected_url is not None and routes.get(path) != expected_url:
                return
            if url is not None and url in allowed:
                routes[path] = url
            else:
                routes.pop(path, None)
            _replace_cache(routes)
    except Exception as exc:
        log.error("Cache save failed: %s", exc)


def _replace_cache(routes: dict[str, str]) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=_CACHE_PATH.parent, delete=False
        ) as stream:
            temp = Path(stream.name)
            json.dump(routes, stream, indent=2, ensure_ascii=False)
        os.replace(temp, _CACHE_PATH)
        temp = None
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("Cache cleanup failed: %s", exc)


# ── HTTP client + MCP Streamable HTTP helpers ─────────────────────────────────

_http: httpx.AsyncClient  # initialised in _run()
_req_id = 0
_session_ids: dict[str, str] = {}  # IDE URL → Mcp-Session-Id (empty string = none)
_timeout_is_ms: dict[str, bool] = {}  # Last successful tools/list; False means ambiguous.


def _next_id() -> int:
    global _req_id
    _req_id += 1
    return _req_id


def _extract_sse(text: str) -> list[dict]:
    """Return all JSON-RPC objects from ``data:`` lines in an SSE response body."""
    out: list[dict] = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                raw = line[6:].strip()
                if raw and raw != "[DONE]":
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            out.append(obj)
                    except json.JSONDecodeError:
                        pass
    return out


def _build_headers(url: str) -> dict[str, str]:
    headers = {"Accept": "application/json, text/event-stream"}
    sid = _session_ids.get(url, "")
    if sid:
        headers["Mcp-Session-Id"] = sid
    return headers


def _timeout(read_timeout: float | None | object = _TIMEOUT_UNSET) -> httpx.Timeout:
    resolved_read_timeout = (
        _READ_TIMEOUT_SECONDS if read_timeout is _TIMEOUT_UNSET else read_timeout
    )
    return httpx.Timeout(
        connect=_CONNECT_TIMEOUT_SECONDS,
        read=resolved_read_timeout,
        write=_WRITE_TIMEOUT_SECONDS,
        pool=_POOL_TIMEOUT_SECONDS,
    )


def _milliseconds_to_seconds(value: Any, name: str) -> float | None:
    if type(value) not in (int, float):
        raise ValueError(f"{name} must be a number of milliseconds, got {value!r}")
    if value <= 0:
        return None
    return float(value) / 1000.0


def _has_millisecond_timeout(schema: dict[str, Any]) -> bool | None:
    properties = schema.get("properties")
    if not isinstance(properties, dict) or "timeout" not in properties:
        return None
    timeout_schema = properties["timeout"]
    if not isinstance(timeout_schema, dict):
        return False
    timeout_type = timeout_schema.get("type")
    description = str(timeout_schema.get("description", "")).lower()
    has_numeric_type = timeout_type in {"integer", "number"}
    mentions_milliseconds = any(
        keyword in description for keyword in ("milliseconds", "millisecond", " ms")
    )
    return has_numeric_type and mentions_milliseconds


def _resolve_tool_read_timeout(name: str, args: dict[str, Any]) -> float | None | object:
    if type(args.get("timeout")) not in (int, float):
        return _TIMEOUT_UNSET
    unit_is_ms = _timeout_is_ms.get(name)
    if unit_is_ms is False:
        log.warning(
            "Tool %s timeout argument is not known to be milliseconds; "
            "using default router HTTP read timeout",
            name,
        )
        return _TIMEOUT_UNSET
    if unit_is_ms is None:
        log.warning(
            "Tool %s provided timeout before its schema was classified; "
            "using default router HTTP read timeout",
            name,
        )
        return _TIMEOUT_UNSET
    tool_timeout = _milliseconds_to_seconds(args["timeout"], "timeout")
    if tool_timeout is None:
        return None
    return tool_timeout + _TIMEOUT_GRACE_SECONDS


def _tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if isinstance(schema, dict):
        return schema
    return {"type": "object", "properties": {}}


def _rpc_result(resp: httpx.Response) -> dict:
    if "text/event-stream" in resp.headers.get("content-type", ""):
        messages = _extract_sse(resp.text)
    else:
        raw = resp.json()
        messages = raw if isinstance(raw, list) else [raw]
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if isinstance(msg.get("result"), dict):
            return msg["result"]
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(err.get("message", str(err)))
    raise RuntimeError(f"No JSON-RPC result from {resp.url}")


async def _initialize(
    url: str, *, read_timeout: float | None | object = _TIMEOUT_UNSET
) -> None:
    """Run MCP initialize + initialized handshake; cache session ID if provided."""
    payload = {
        "jsonrpc": "2.0",
        "id": _next_id(),
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": _PACKAGE, "version": _VERSION},
        },
    }
    timeout = _timeout(read_timeout)
    resp = await _http.post(
        url, json=payload, headers={"Accept": "application/json, text/event-stream"}, timeout=timeout
    )
    resp.raise_for_status()
    result = _rpc_result(resp)
    info = result.get("serverInfo", {})
    capabilities = result.get("capabilities", {})
    if not (
        isinstance(info, dict)
        and isinstance(info.get("name"), str)
        and isinstance(capabilities, dict)
        and isinstance(capabilities.get("tools"), dict)
    ):
        raise ConnectionError(f"No MCP tool server at {url}")
    _session_ids[url] = resp.headers.get("Mcp-Session-Id", "")

    # Send initialized notification (fire-and-forget; response may be empty 202)
    try:
        await _http.post(
            url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            headers=_build_headers(url),
            timeout=timeout,
        )
    except Exception:
        pass


async def _post(
    url: str,
    method: str,
    params: dict,
    *,
    read_timeout: float | None | object = _TIMEOUT_UNSET,
    probe: bool = False,
    _retry: bool = True,
) -> dict:
    """Only replay discovery requests. Other tools may already have run."""
    can_retry = _retry and (
        method == "tools/list" or (method == "tools/call" and params.get("name") == "get_repositories")
    )
    if probe:
        read_timeout = _PROBE_TIMEOUT_SECONDS
    if url not in _session_ids:
        try:
            await _initialize(url, read_timeout=read_timeout if probe else _TIMEOUT_UNSET)
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"IDE at {url} timed out during initialization") from exc
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            # Do not send tool arguments to a failed handshake. Retry on the next discovery.
            raise ConnectionError(f"Cannot initialize {url}: {exc}") from exc

    payload = {"jsonrpc": "2.0", "id": _next_id(), "method": method, "params": params}
    try:
        resp = await _http.post(
            url, json=payload, headers=_build_headers(url), timeout=_timeout(read_timeout)
        )
    except httpx.RemoteProtocolError as exc:
        _session_ids.pop(url, None)
        if can_retry:
            log.warning("Stale connection to %s (%s); reinitialising and retrying", url, exc)
            return await _post(
                url, method, params, read_timeout=read_timeout, probe=probe, _retry=False
            )
        raise ConnectionError(
            f"IDE at {url} protocol error: {exc}. Outcome unknown; check before retrying."
        ) from exc
    except httpx.ConnectError as exc:
        raise ConnectionError(f"IDE at {url} unreachable: {exc}") from exc
    except httpx.TimeoutException as exc:
        log.warning("IDE at %s timed out while handling %s: %s", url, method, exc)
        raise TimeoutError(f"IDE at {url} timed out while handling {method}: {exc}") from exc

    if resp.status_code == 404:
        _session_ids.pop(url, None)
        if can_retry:
            log.warning("Session at %s expired (404); reinitialising", url)
            return await _post(
                url, method, params, read_timeout=read_timeout, probe=probe, _retry=False
            )
        raise ConnectionError(f"IDE at {url} returned 404. Check the project and session before retrying.")

    resp.raise_for_status()

    return _rpc_result(resp)


# ── IDE discovery ─────────────────────────────────────────────────────────────


def _append_project_path(paths: list[str], repo: Any) -> None:
    if not isinstance(repo, dict):
        return
    path = repo.get("path") or repo.get("projectPath") or repo.get("rootPath") or ""
    if path:
        paths.append(_norm(path))


def _append_project_paths(paths: list[str], data: Any) -> None:
    if isinstance(data, dict) and isinstance(data.get("projects"), list):
        repos = data["projects"]
    elif isinstance(data, list):
        repos = data
    else:
        repos = [data]
    for repo in repos:
        _append_project_path(paths, repo)


def _parse_project_paths_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    marker = "Currently open projects:"
    marker_index = text.find(marker)
    if marker_index < 0:
        return None
    fragment = text[marker_index + len(marker):].strip()
    if not fragment:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(fragment)
        return data
    except json.JSONDecodeError:
        return None


def _project_paths_from_result(result: dict[str, Any]) -> list[str]:
    paths: list[str] = []

    struct = result.get("structuredContent") or {}
    if "projects" in struct:
        _append_project_paths(paths, struct)
        return paths

    for item in result.get("content", []):
        if item.get("type") != "text":
            continue
        data = _parse_project_paths_json(item["text"])
        if data is not None:
            _append_project_paths(paths, data)
    return paths


class _Match(Enum):
    MATCH = auto()
    MISMATCH = auto()
    UNAVAILABLE = auto()


async def _project_matches_at(url: str, project_path: str) -> _Match:
    """Only explicit evidence that a project is absent can invalidate its route."""
    try:
        result = await _post(
            url,
            "tools/call",
            {"name": "get_repositories", "arguments": {"projectPath": project_path}},
            probe=True,
        )
        if result.get("isError") is True:
            if any(
                "doesn't correspond to any open project" in item.get("text", "")
                for item in result.get("content", [])
            ):
                return _Match.MISMATCH
            paths = _project_paths_from_result(result)
            projects = (result.get("structuredContent") or {}).get("projects")
            if projects == [] or (paths and _norm(project_path) not in paths):
                return _Match.MISMATCH
            return _Match.UNAVAILABLE
        if result.get("isError", False) is False:
            types.CallToolResult.model_validate({"content": [], **result})
            if "content" in result or "structuredContent" in result:
                return _Match.MATCH
    except (ConnectionError, TimeoutError) as exc:
        log.debug("get_repositories at %s unreachable: %s", url, exc)
    except Exception as exc:
        log.warning("get_repositories at %s failed unexpectedly: %s", url, exc)
    return _Match.UNAVAILABLE


def _candidate_batches(cached: str | None) -> Iterator[tuple[str, list[str]]]:
    # Snapshot once so concurrent handshakes cannot move a port between passes.
    known = set(_session_ids)
    if cached:
        yield "cache", [cached]
    for source in ("known", "discovery"):
        if source == "known" and not known:
            continue
        for batch in _port_batches():
            urls = [_stream_url(port) for port in batch]
            candidates = [u for u in urls if u != cached and (u in known) == (source == "known")]
            if candidates:
                yield source, candidates


_inflight_routes: dict[str, asyncio.Task[str]] = {}


def _route_done(path: str, task: asyncio.Task[str]) -> None:
    if _inflight_routes.get(path) is task:
        del _inflight_routes[path]
    if not task.cancelled():
        task.exception()  # Observe failures even if all waiters cancelled.


async def _route(project_path: str) -> str:
    """Share only overlapping lookups. Each caller executes its own tool."""
    path = _norm(project_path)
    task = _inflight_routes.get(path)
    if task is None or task.done():
        task = asyncio.create_task(_resolve_route(path))
        _inflight_routes[path] = task
        task.add_done_callback(lambda done: _route_done(path, done))
    else:
        log.debug("route shared=true")
    return await asyncio.shield(task)


async def _resolve_route(path: str) -> str:
    started = perf_counter()
    cached = _route_cache.get(path)
    checked = 0
    rejected = False
    for source, urls in _candidate_batches(cached):
        checked += len(urls)
        if len(urls) == 1:
            results = [await _project_matches_at(urls[0], path)]
        else:
            results = await asyncio.gather(*(_project_matches_at(url, path) for url in urls))
        if source == "cache":
            rejected = results[0] is _Match.MISMATCH
        for url, status in zip(urls, results):
            if status is _Match.MATCH:
                if cached != url:
                    _route_cache[path] = url
                    await asyncio.to_thread(_save_cache, path, url)
                log.debug("route source=%s url=%s checked=%d elapsed_ms=%.2f",
                          source, url, checked, (perf_counter() - started) * 1000)
                return url

    if rejected:
        del _route_cache[path]
        await asyncio.to_thread(_save_cache, path, None, expected_url=cached)
    log.debug("route source=none checked=%d elapsed_ms=%.2f", checked, (perf_counter() - started) * 1000)
    if cached and not rejected:
        raise RuntimeError(f"Cannot verify cached IDE at {cached} for {path}. It may be busy or offline.")
    raise RuntimeError(
        f"No JetBrains IDE found for project: {path}\n"
        f"Checked ports {_port_description()}. "
        "Is the IDE running with its built-in MCP server enabled?"
    )


# ── MCP server ────────────────────────────────────────────────────────────────

server = Server(_PACKAGE, version=_VERSION)


_OPTIONAL_METADATA_FIELDS = {"annotations", "outputSchema", "title", "_meta"}


def _output_schema_key(schema: Any) -> str | None:
    """Return canonical JSON for a dict outputSchema, or None when absent/invalid.

    Python's dict ``==`` treats ``True == 1`` and ``False == 0``, which JSON Schema
    does not. Comparing sorted JSON strings is a conservative approximation of JSON equality.
    """
    if not isinstance(schema, dict):
        return None
    try:
        return json.dumps(schema, sort_keys=True)
    except (TypeError, ValueError):
        return None


def _build_tool(name: str, raw: dict[str, Any], schema: dict[str, Any], port: int) -> types.Tool:
    metadata = {field: raw.get(field) for field in _OPTIONAL_METADATA_FIELDS}
    description = raw.get("description", "")
    try:
        return types.Tool(name=name, description=description, inputSchema=schema, **metadata)
    except ValidationError as exc:
        dropped = set()
        for error in exc.errors():
            loc = error["loc"]
            if not loc:
                raise
            field = "_meta" if loc[0] == "meta" else loc[0]
            if field not in _OPTIONAL_METADATA_FIELDS:
                raise
            dropped.add(field)
        if not dropped:
            raise
        for field in dropped:
            del metadata[field]
        log.warning("Tool %s on port %d: dropping invalid metadata fields: %s",
                    name, port, ", ".join(sorted(dropped)))
        return types.Tool(name=name, description=description, inputSchema=schema, **metadata)


@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    """Return the union of tool lists from all responding IDEs.

    Different JetBrains IDEs expose IDE-specific tools (e.g. ``runNotebookCell``
    in PyCharm, ``run_inspection_kts`` in RustRover). Returning the union ensures
    the coding agent can see and invoke all available tools regardless of which
    IDE happens to respond first.

    Probe concurrently in bounded batches, preserving configured port order.
    """
    global _timeout_is_ms
    timeout_is_ms: dict[str, bool] = {}
    seen: dict[str, tuple[int, types.Tool]] = {}

    async def _fetch_from(port: int) -> list[dict]:
        url = _stream_url(port)
        try:
            result = await _post(url, "tools/list", {})
            tools = result.get("tools", [])
            log.info("Collected %d tools from port %d", len(tools), port)
            return tools
        except (ConnectionError, TimeoutError) as exc:
            log.debug("tools/list at port %d unreachable: %s", port, exc)
            return []
        except Exception as exc:
            log.warning("tools/list at port %d failed unexpectedly: %s", port, exc)
            return []

    for batch in _port_batches():
        results = await asyncio.gather(*(_fetch_from(p) for p in batch))
        for port, tools in zip(batch, results):
            for t in tools:
                name = t["name"]
                schema = _tool_schema(t.get("inputSchema"))
                # Any unclear unit overrides clear ones, regardless of port order.
                is_ms = _has_millisecond_timeout(schema)
                if is_ms is not None:
                    timeout_is_ms[name] = is_ms and timeout_is_ms.get(name, True)
                if name in seen:
                    first_port, first = seen[name]
                    if first.inputSchema != schema:
                        log.debug("Different inputSchema for %s: keeping port %d over %d",
                                  name, first_port, port)
                    if first.outputSchema is not None:
                        if _output_schema_key(t.get("outputSchema")) != _output_schema_key(first.outputSchema):
                            seen[name] = (first_port, first.model_copy(update={"outputSchema": None}))
                            log.info("Different outputSchema for %s: omitting (port %d vs %d)",
                                     name, first_port, port)
                    continue
                tool = _build_tool(name, t, schema, port)
                seen[name] = (port, tool)

    if not seen:
        raise RuntimeError(
            f"No JetBrains IDE found in ports {_port_description()}. "
            "Start an IDE with MCP server enabled."
        )
    # Publish the complete snapshot only after discovery and validation succeed.
    for name, is_ms in timeout_is_ms.items():
        if not is_ms and _timeout_is_ms.get(name) is not False:
            log.warning("Tool %s has unclear timeout units; using default HTTP read timeout", name)
    _timeout_is_ms = timeout_is_ms
    log.info("Returning %d tools (union of all responding IDEs)", len(seen))
    return [tool for _, tool in seen.values()]


@server.call_tool()
async def handle_call_tool(
    name: str,
    arguments: dict[str, Any] | None,
) -> types.CallToolResult:
    """Route a tool call to the IDE that owns the resolved ``projectPath``."""
    args = dict(arguments or {})

    # Resolve projectPath: arg → env var → CWD; always re-inject normalised absolute path
    project_path: str = (
        args.get("projectPath")
        or os.environ.get("JBMCP_DEFAULT_PROJECT", "")
        or os.getcwd()
    )
    resolved = str(Path(project_path).resolve())
    args["projectPath"] = resolved
    read_timeout = _resolve_tool_read_timeout(name, args)

    url = await _route(resolved)
    log.info("tool=%s → %s (project: %s)", name, url, resolved)
    started = perf_counter()
    try:
        result = await _post(
            url, "tools/call", {"name": name, "arguments": args}, read_timeout=read_timeout
        )
    finally:
        log.debug("tool=%s url=%s elapsed_ms=%.2f", name, url, (perf_counter() - started) * 1000)

    # Some IDE responses omit content when only structured data is available.
    if "content" not in result:
        result = {**result, "content": [{"type": "text", "text": json.dumps(result)}]}
    return types.CallToolResult.model_validate(result)


# ── Entry point ───────────────────────────────────────────────────────────────


async def _run() -> None:
    global _http
    _load_cache()
    _http = httpx.AsyncClient(timeout=_timeout(), limits=_HTTP_LIMITS)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        await _http.aclose()


def _make_log_handlers() -> list[logging.Handler]:
    stderr_level = logging.DEBUG if os.environ.get("JBMCP_DEBUG") else logging.WARNING
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(stderr_level)
    handlers: list[logging.Handler] = [stderr_handler]

    default_log_file = str(_CACHE_PATH.parent / "router.log")
    log_file = os.environ.get("JBMCP_LOG_FILE", default_log_file)
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        handlers.append(file_handler)

    return handlers


def main() -> None:
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    handlers = _make_log_handlers()

    # Root logger accepts everything; per-handler levels do the filtering.
    logging.basicConfig(level=logging.DEBUG, format=fmt, handlers=handlers)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
