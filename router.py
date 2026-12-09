#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "mcp>=1.0,<2",
#   "httpx>=0.27",
# ]
# ///
"""
JetBrains MCP Router — routes MCP tool calls to the correct JetBrains IDE.

Exposes a single MCP server over stdio. On each tool call it:
  1. Resolves the project path (from ``projectPath`` arg → env var → CWD)
  2. Looks up a file-based cache for the IDE URL that owns that project
  3. On cache miss, concurrently probes candidate ports and calls
     ``get_repositories`` on each responding IDE to find the right one
  4. Forwards the call to the correct IDE's ``/stream`` endpoint (MCP
     Streamable HTTP), injecting the resolved ``projectPath`` into the args

Environment variables
---------------------
JBMCP_PORT_START       First port to probe  (default: 64342)
JBMCP_PORT_COUNT       Number of ports      (default: 10)
JBMCP_HOST             IDE host             (default: 127.0.0.1)
JBMCP_CACHE            Cache file path      (default: ~/.jetbrains-mcp-router/cache.json)
JBMCP_DEFAULT_PROJECT  Fallback project when no projectPath in args and CWD unknown
JBMCP_CONNECT_TIMEOUT  HTTP connect timeout in seconds (default: 1.5)
JBMCP_READ_TIMEOUT     HTTP read timeout in seconds; 0/none disables it (default: 60)
JBMCP_WRITE_TIMEOUT    HTTP write timeout in seconds (default: 10)
JBMCP_POOL_TIMEOUT     HTTP pool timeout in seconds (default: 5)
JBMCP_TIMEOUT_GRACE    Extra seconds added when deriving router timeout from tool timeout
                         (default: 5)
JBMCP_PROBE_TIMEOUT    Read timeout in seconds for a single routing probe (get_repositories)
                         and for tools/list; 0/none disables it, and tools/list then uses
                         JBMCP_READ_TIMEOUT (default: 10)
JBMCP_PROBE_BUDGET     Seconds to keep retrying probes that time out or fail; 0/none retries
                         without limit (default: 60)
JBMCP_DEBUG            Set to 1 to include DEBUG messages on stderr
JBMCP_LOG_FILE         Log file path (default: ~/.jetbrains-mcp-router/router.log);
                         set to empty string to disable file logging
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from enum import Enum, auto
from pathlib import Path
from typing import Any

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

log = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────

_PORT_START = int(os.environ.get("JBMCP_PORT_START", "64342"))
_PORT_COUNT = int(os.environ.get("JBMCP_PORT_COUNT", "10"))
_HOST = os.environ.get("JBMCP_HOST", "127.0.0.1")
_CACHE_PATH = Path(
    os.environ.get(
        "JBMCP_CACHE",
        str(Path.home() / ".jetbrains-mcp-router" / "cache.json"),
    )
)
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


_CONNECT_TIMEOUT_SECONDS = _float_env("JBMCP_CONNECT_TIMEOUT", 1.5)
_READ_TIMEOUT_SECONDS = _optional_float_env("JBMCP_READ_TIMEOUT", 60.0)
_WRITE_TIMEOUT_SECONDS = _float_env("JBMCP_WRITE_TIMEOUT", 10.0)
_POOL_TIMEOUT_SECONDS = _float_env("JBMCP_POOL_TIMEOUT", 5.0)
_TIMEOUT_GRACE_SECONDS = _optional_float_env("JBMCP_TIMEOUT_GRACE", 5.0) or 0.0
_PROBE_TIMEOUT_SECONDS = _optional_float_env("JBMCP_PROBE_TIMEOUT", 10.0)
_PROBE_BUDGET_SECONDS = _optional_float_env("JBMCP_PROBE_BUDGET", 60.0)
_PROBE_RETRY_SECONDS = 1.0  # pause between retries of an inconclusive probe
_TRANSIENT_HTTP_STATUSES = frozenset({408, 429})  # besides 5xx


def _stream_url(port: int) -> str:
    return f"http://{_HOST}:{port}/stream"


# ── Probe outcome ─────────────────────────────────────────────────────────────


class ProbeResult(Enum):
    """Outcome of asking the IDE at one endpoint whether it has a project open."""

    MATCHED = auto()  # the IDE accepted projectPath
    NOT_MATCHED = auto()  # nothing listening there, or the IDE does not have it open
    INDETERMINATE = auto()  # the endpoint accepted the connection, then stalled or failed


class IdeHTTPError(Exception):
    """An IDE endpoint answered with an HTTP error status."""

    def __init__(self, url: str, method: str, status_code: int) -> None:
        super().__init__(f"IDE at {url} returned HTTP {status_code} for {method}")
        self.url = url
        self.method = method
        self.status_code = status_code


class IdeBusyError(RuntimeError):
    """No IDE would confirm or deny a project before the probe budget ran out."""


def _log_http_failure(action: str, status_code: int) -> None:
    """Log an HTTP error status returned by an IDE endpoint.

    401 comes from an IDE's restricted endpoint, which needs an auth token. It is
    expected whenever a candidate port happens to be one, so it is not a warning.
    """
    if status_code == 401:
        log.debug("%s: HTTP 401 (restricted endpoint, skipped)", action)
    else:
        log.warning("%s failed: HTTP %d", action, status_code)


def _classify_probe_failure(
    exc: Exception,
    *,
    inconclusive_before: bool = False,
    ide_known_there: bool = False,
) -> ProbeResult:
    """Map a failed probe to a :class:`ProbeResult`.

    An endpoint that accepted the connection and then stalled or failed leaves the
    question open: a busy IDE looks exactly like that. So does one that accepts the
    connection and cuts it without answering, which a port with nothing on it cannot
    do. Nothing listening, a rejected connection, an HTTP client error or any other
    definite answer means the port does not route the project.

    A connection that is not even made normally means that nothing is listening. An
    overloaded IDE can get there as well: one that first stalls can go on to refuse
    connections or to stop accepting them in time, and that is the same IDE and no
    evidence that the project is closed. So the question is left open while the port
    is known to have an IDE behind it: when an earlier attempt of the same probe was
    inconclusive (``inconclusive_before``), and when the connection timed out instead
    of being refused on a port this router holds a session with (``ide_known_there``).
    The latter only holds where a port with nothing on it refuses the connection at
    once; on Windows such a port times out, so there a timeout says nothing.
    """
    if isinstance(exc, IdeHTTPError):
        transient = exc.status_code >= 500 or exc.status_code in _TRANSIENT_HTTP_STATUSES
        return ProbeResult.INDETERMINATE if transient else ProbeResult.NOT_MATCHED
    if isinstance(exc, TimeoutError) and not isinstance(
        exc.__cause__, httpx.ConnectTimeout
    ):
        return ProbeResult.INDETERMINATE
    if isinstance(exc.__cause__, httpx.RemoteProtocolError):
        # The connection was made; the IDE cut it without answering.
        return ProbeResult.INDETERMINATE
    if inconclusive_before:
        return ProbeResult.INDETERMINATE
    if (
        ide_known_there
        and isinstance(exc.__cause__, httpx.ConnectTimeout)
        and sys.platform != "win32"
    ):
        return ProbeResult.INDETERMINATE
    return ProbeResult.NOT_MATCHED


def _probe_budget_label() -> str:
    if _PROBE_BUDGET_SECONDS is None:
        return "the probe budget"
    return f"{_PROBE_BUDGET_SECONDS:g}s"


# ── Path normalisation ────────────────────────────────────────────────────────


def _norm(p: str) -> str:
    """Resolve and case-fold (Windows) a path for stable cache keys."""
    resolved = str(Path(p).resolve())
    return resolved.casefold() if sys.platform == "win32" else resolved


# ── Persistent route cache ────────────────────────────────────────────────────

_route_cache: dict[str, str] = {}  # normalised project path → IDE stream URL


def _load_cache() -> None:
    try:
        if _CACHE_PATH.exists():
            data = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _route_cache.update(data)
                log.info("Loaded %d route(s) from %s", len(_route_cache), _CACHE_PATH)
    except Exception as exc:
        log.error("Cache load failed: %s", exc)


def _save_cache() -> None:
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(
            json.dumps(_route_cache, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        log.error("Cache save failed: %s", exc)


# ── HTTP client + MCP Streamable HTTP helpers ─────────────────────────────────

_http: httpx.AsyncClient  # initialised in _run()
_req_id = 0
_session_ids: dict[str, str] = {}  # IDE URL → Mcp-Session-Id (empty string = none)
_millisecond_timeout_tools: set[str] = set()
_ambiguous_timeout_tools: set[str] = set()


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


def _remember_tool_timeout_semantics(name: str, schema: dict[str, Any]) -> None:
    has_millisecond_timeout = _has_millisecond_timeout(schema)
    if has_millisecond_timeout is None:
        return
    if has_millisecond_timeout:
        if name not in _ambiguous_timeout_tools:
            _millisecond_timeout_tools.add(name)
        return
    _millisecond_timeout_tools.discard(name)
    if name not in _ambiguous_timeout_tools:
        log.warning(
            "Tool %s has a timeout argument with unclear semantics; "
            "router will not derive HTTP read timeout from it. schema=%s",
            name,
            json.dumps(schema.get("properties", {}).get("timeout"), ensure_ascii=False),
        )
    _ambiguous_timeout_tools.add(name)


def _resolve_tool_read_timeout(name: str, args: dict[str, Any]) -> float | None | object:
    if type(args.get("timeout")) not in (int, float):
        return _TIMEOUT_UNSET
    if name in _ambiguous_timeout_tools:
        log.warning(
            "Tool %s timeout argument is not known to be milliseconds; "
            "using default router HTTP read timeout",
            name,
        )
        return _TIMEOUT_UNSET
    if name not in _millisecond_timeout_tools:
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


async def _initialize(
    url: str, *, read_timeout: float | None | object = _TIMEOUT_UNSET
) -> None:
    """Run MCP initialize + initialized handshake; cache session ID if provided.

    The handshake uses the caller's ``read_timeout`` so that a probe's own timeout also
    bounds the handshake, not just the request that follows it.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": _next_id(),
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "jetbrains-mcp-router", "version": "0.1.0"},
        },
    }
    timeout = _timeout(read_timeout)
    resp = await _http.post(
        url,
        json=payload,
        headers={"Accept": "application/json, text/event-stream"},
        timeout=timeout,
    )
    resp.raise_for_status()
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
    _retry: bool = True,
    timeout_log_level: int = logging.WARNING,
) -> dict:
    """POST a JSON-RPC request; auto-initialises session and retries once on stale.

    ``timeout_log_level`` lets callers that retry a failure themselves (routing probes,
    which warn once when their budget runs out) keep each attempt out of the warnings:
    a timeout, and a connection the IDE cuts, which such a caller retries as well.

    A port that cannot be connected to is skipped quietly. A connection that is not even
    opened in time is as quiet, but it ends the call: nothing would reach that endpoint.
    An endpoint that accepts the connection and then times out during the handshake is
    reported at ``timeout_log_level`` and ends the call the same way, since the request
    that follows would only wait out the same timeout again.
    """
    if url not in _session_ids:
        try:
            await _initialize(url, read_timeout=read_timeout)
        except httpx.ConnectError as exc:
            # Port unreachable — expected during startup probing of dead ports.
            # Do NOT mark url as initialized — allows re-init on the next call
            # so IDEs that start up after the router can be discovered later.
            log.debug("initialize at %s unreachable: %s", url, exc)
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                # What a dead port looks like where a connection is not refused at once.
                log.debug("initialize at %s unreachable: %s", url, exc)
            else:
                log.log(
                    timeout_log_level,
                    "IDE at %s timed out during initialize: %s",
                    url,
                    exc,
                )
            raise TimeoutError(
                f"IDE at {url} timed out during initialize: {exc}"
            ) from exc
        except httpx.HTTPStatusError as exc:
            _log_http_failure(f"initialize at {url}", exc.response.status_code)
        except Exception as exc:
            # At the caller's level: a routing probe comes here again on each retry.
            log.log(timeout_log_level, "initialize at %s failed unexpectedly: %s", url, exc)

    payload = {"jsonrpc": "2.0", "id": _next_id(), "method": method, "params": params}
    try:
        resp = await _http.post(
            url, json=payload, headers=_build_headers(url), timeout=_timeout(read_timeout)
        )
    except httpx.RemoteProtocolError as exc:
        # Stale keepalive connection (IDE closed it while router was idle).
        # httpx removes the dead connection from its pool; reinitialise and retry once.
        if _retry:
            log.log(
                timeout_log_level,
                "Stale connection to %s (%s); reinitialising and retrying",
                url,
                exc,
            )
            _session_ids.pop(url, None)
            return await _post(
                url,
                method,
                params,
                read_timeout=read_timeout,
                _retry=False,
                timeout_log_level=timeout_log_level,
            )
        raise ConnectionError(f"IDE at {url} protocol error: {exc}") from exc
    except httpx.ConnectError as exc:
        raise ConnectionError(f"IDE at {url} unreachable: {exc}") from exc
    except httpx.TimeoutException as exc:
        log.log(
            timeout_log_level,
            "IDE at %s timed out while handling %s: %s",
            url,
            method,
            exc,
        )
        raise TimeoutError(f"IDE at {url} timed out while handling {method}: {exc}") from exc

    if resp.status_code == 404 and _retry:
        # Session expired (IDE restarted); reinitialise and retry once
        log.warning("Session at %s expired (404); reinitialising", url)
        _session_ids.pop(url, None)
        return await _post(
            url,
            method,
            params,
            read_timeout=read_timeout,
            _retry=False,
            timeout_log_level=timeout_log_level,
        )

    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise IdeHTTPError(url, method, resp.status_code) from exc

    ct = resp.headers.get("content-type", "")
    if "text/event-stream" in ct:
        messages = _extract_sse(resp.text)
    else:
        raw = resp.json()
        messages = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])

    for msg in messages:
        if "result" in msg:
            return msg["result"]
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(err.get("message", str(err)))

    raise RuntimeError(f"No JSON-RPC result from {url}: {resp.text[:300]}")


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


async def _project_paths_at(url: str) -> list[str]:
    """Return normalised project paths open in the IDE at ``url``, or [] on failure.

    When ``get_repositories`` is called without ``projectPath`` the IDE returns
    ``isError: true`` but still reports the open-project list. Newer IDE builds may
    use ``structuredContent.projects``; some builds embed the same JSON after the
    ``Currently open projects:`` marker in ``content[0].text``.
    """
    try:
        result = await _post(url, "tools/call", {"name": "get_repositories", "arguments": {}})
        return _project_paths_from_result(result)
    except (ConnectionError, TimeoutError) as exc:
        log.debug("get_repositories at %s unreachable: %s", url, exc)
        return []
    except Exception as exc:
        log.warning("get_repositories at %s failed unexpectedly: %s", url, exc)
        return []


async def _project_matches_at(
    url: str,
    project_path: str,
    *,
    read_timeout: float | None | object = _TIMEOUT_UNSET,
    inconclusive_before: bool = False,
) -> ProbeResult:
    """Ask the IDE at ``url`` (one attempt) whether it has ``project_path`` open.

    A single attempt is enough to conclude ``MATCHED`` or ``NOT_MATCHED``. A timeout or
    server-side failure is reported as ``INDETERMINATE``: a busy IDE looks exactly like
    that, and only repeated attempts can tell. :func:`_probe_project` does the retrying,
    and passes ``inconclusive_before`` once an attempt came out that way, so that a
    connection which then fails is not taken for an empty port; see
    :func:`_classify_probe_failure`.
    """
    # Inconclusive failures are retried by _probe_project, which warns once if its
    # budget runs out, so the individual attempts stay at DEBUG.
    try:
        result = await _post(
            url,
            "tools/call",
            {"name": "get_repositories", "arguments": {"projectPath": project_path}},
            read_timeout=read_timeout,
            timeout_log_level=logging.DEBUG,
        )
    except (ConnectionError, TimeoutError) as exc:
        log.debug("get_repositories at %s failed: %s", url, exc)
        return _classify_probe_failure(
            exc, inconclusive_before=inconclusive_before, ide_known_there=url in _session_ids
        )
    except IdeHTTPError as exc:
        state = _classify_probe_failure(exc)
        if state is ProbeResult.NOT_MATCHED:
            _log_http_failure(f"get_repositories at {url}", exc.status_code)
        else:
            log.debug("get_repositories at %s failed: %s", url, exc)
        return state
    except Exception as exc:
        log.warning("get_repositories at %s failed unexpectedly: %s", url, exc)
        return ProbeResult.NOT_MATCHED

    if result.get("isError") is True:
        open_projects = _project_paths_from_result(result)
        if open_projects:
            log.debug(
                "IDE at %s rejected project %s; open projects: %s",
                url,
                project_path,
                open_projects,
            )
        return ProbeResult.NOT_MATCHED
    return ProbeResult.MATCHED


def _probe_deadline() -> float | None:
    if _PROBE_BUDGET_SECONDS is None:
        return None
    return time.monotonic() + _PROBE_BUDGET_SECONDS


async def _probe_project(
    url: str,
    project_path: str,
    *,
    deadline: float | None = None,
    stop: asyncio.Event | None = None,
) -> ProbeResult:
    """Ask the IDE at ``url`` about ``project_path``, retrying while it stays inconclusive.

    Inconclusive answers are retried until the probe budget (``deadline``, counted from
    the first attempt) runs out, so that an IDE which is merely slow to answer still ends
    up routed. ``stop`` ends the retrying early, once a sibling probe has matched. The
    last attempt is shortened to whatever is left of the budget, the pause before the
    next attempt never outlives it, and the result is ``INDETERMINATE`` when the budget
    runs out first.

    An IDE that was inconclusive once stays so for the rest of the probe, connections
    that now fail outright included: an overloaded IDE goes from not answering to not
    accepting, which is no sign of the project being closed. Its own definite answer,
    that it does not have the project, still ends the probe as usual.
    """
    if deadline is None:
        deadline = _probe_deadline()

    def spent() -> ProbeResult:
        log.warning(
            "IDE at %s kept timing out or failing for %s (project: %s)",
            url,
            _probe_budget_label(),
            project_path,
        )
        return ProbeResult.INDETERMINATE

    inconclusive_before = False
    while True:
        if stop is not None and stop.is_set():
            log.debug("Skipping probe at %s: another IDE already matched", url)
            return ProbeResult.INDETERMINATE
        attempt_timeout = _PROBE_TIMEOUT_SECONDS
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None:
            if remaining <= 0:
                return spent()
            if attempt_timeout is None or attempt_timeout > remaining:
                attempt_timeout = remaining
        state = await _project_matches_at(
            url,
            project_path,
            read_timeout=attempt_timeout,
            inconclusive_before=inconclusive_before,
        )
        if state is not ProbeResult.INDETERMINATE:
            return state
        inconclusive_before = True
        # The attempt took time: decide on what is left now, not on what was left
        # before it, so that an attempt which used up the budget is not followed by
        # one more pause.
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None:
            if remaining <= 0:
                return spent()
            pause = min(_PROBE_RETRY_SECONDS, remaining)
        else:
            pause = _PROBE_RETRY_SECONDS
        await asyncio.sleep(pause)


async def _discover_ide(project_path: str) -> str | None:
    """Concurrently probe all candidate ports; return the URL that owns the project.

    Probing stops as soon as one IDE matches. Returns ``None`` only when every port
    conclusively does not have the project. Raises :class:`IdeBusyError` when no IDE
    matched but at least one stayed inconclusive until the budget ran out: that is not
    evidence that the project is closed, so the caller must not treat it as such.
    """
    normalized = _norm(project_path)
    deadline = _probe_deadline()
    matched = asyncio.Event()

    async def probe(port: int) -> tuple[int, str, ProbeResult]:
        url = _stream_url(port)
        state = await _probe_project(
            url, normalized, deadline=deadline, stop=matched
        )
        if state is ProbeResult.MATCHED:
            matched.set()
        return port, url, state

    tasks = [
        asyncio.ensure_future(probe(p))
        for p in range(_PORT_START, _PORT_START + _PORT_COUNT)
    ]
    states: dict[int, tuple[str, ProbeResult]] = {}
    pending: set[asyncio.Future] = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                port, url, state = task.result()
                states[port] = (url, state)
            if any(state is ProbeResult.MATCHED for _, state in states.values()):
                break
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    for _, (url, state) in sorted(states.items()):
        if state is ProbeResult.MATCHED:
            log.info("Discovered %s → %s", normalized, url)
            return url

    inconclusive = [
        url for url, state in states.values() if state is ProbeResult.INDETERMINATE
    ]
    if inconclusive:
        raise IdeBusyError(
            f"No JetBrains IDE answered for project: {normalized}\n"
            f"{', '.join(inconclusive)} kept timing out or failing for "
            f"{_probe_budget_label()}. The IDE may be busy, or the project is simply "
            "not open; nothing was changed. Retry the call once the IDE responds."
        )
    return None


async def _route(project_path: str) -> str:
    """Return the IDE URL for ``project_path``, using the cache when valid."""
    normalized = _norm(project_path)

    if normalized in _route_cache:
        url = _route_cache[normalized]
        state = await _probe_project(url, normalized)
        if state is ProbeResult.MATCHED:
            return url
        if state is ProbeResult.INDETERMINATE:
            # A busy IDE is not proof that the project was closed: keep the cached
            # route and fail the call instead of re-probing every port.
            raise IdeBusyError(
                f"IDE at {url} did not answer for project {normalized} within "
                f"{_probe_budget_label()} (it may be busy or unresponsive). "
                "The cached route was kept; retry the call once the IDE responds."
            )
        log.warning(
            "IDE at %s no longer has project %s (port reassigned?); re-discovering",
            url, normalized,
        )
        del _route_cache[normalized]
        _session_ids.pop(url, None)
        _save_cache()

    url = await _discover_ide(normalized)
    if url is None:
        raise RuntimeError(
            f"No JetBrains IDE found for project: {normalized}\n"
            f"Scanned {_PORT_COUNT} port(s) starting at {_PORT_START}. "
            "Is the IDE running with its built-in MCP server enabled?"
        )
    _route_cache[normalized] = url
    _save_cache()
    return url


# ── MCP server ────────────────────────────────────────────────────────────────

server = Server("jetbrains-mcp-router")


@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    """Return the union of tool lists from all responding IDEs.

    Different JetBrains IDEs expose IDE-specific tools (e.g. ``runNotebookCell``
    in PyCharm, ``run_inspection_kts`` in RustRover). Returning the union ensures
    the coding agent can see and invoke all available tools regardless of which
    IDE happens to respond first.

    All candidate ports are probed concurrently to avoid sequential timeouts on
    dead ports (each dead port takes ~2 s on Windows; sequential × 8 dead = 16+ s).
    """
    seen: dict[str, types.Tool] = {}  # name → Tool (first schema wins for duplicates)
    # Sent to every candidate port, dead or alive, so it waits no longer than a probe.
    list_read_timeout: float | None | object = (
        _TIMEOUT_UNSET if _PROBE_TIMEOUT_SECONDS is None else _PROBE_TIMEOUT_SECONDS
    )

    async def _fetch_from(port: int) -> list[dict]:
        url = _stream_url(port)
        try:
            result = await _post(url, "tools/list", {}, read_timeout=list_read_timeout)
            tools = result.get("tools", [])
            log.info("Collected %d tools from port %d", len(tools), port)
            return tools
        except (ConnectionError, TimeoutError) as exc:
            log.debug("tools/list at port %d unreachable: %s", port, exc)
            return []
        except IdeHTTPError as exc:
            _log_http_failure(f"tools/list at port {port}", exc.status_code)
            return []
        except Exception as exc:
            log.warning("tools/list at port %d failed unexpectedly: %s", port, exc)
            return []

    all_results = await asyncio.gather(
        *(_fetch_from(p) for p in range(_PORT_START, _PORT_START + _PORT_COUNT)),
        return_exceptions=False,
    )
    for tools in all_results:
        for t in tools:
            name = t["name"]
            input_schema = _tool_schema(t.get("inputSchema"))
            _remember_tool_timeout_semantics(name, input_schema)
            if name not in seen:
                seen[name] = types.Tool(
                    name=name,
                    description=t.get("description", ""),
                    inputSchema=input_schema,
                )

    if not seen:
        raise RuntimeError(
            f"No JetBrains IDE found in ports {_PORT_START}–{_PORT_START + _PORT_COUNT - 1}. "
            "Start an IDE with MCP server enabled."
        )
    log.info("Returning %d tools (union of all responding IDEs)", len(seen))
    return list(seen.values())


@server.call_tool()
async def handle_call_tool(
    name: str,
    arguments: dict[str, Any] | None,
) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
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
    result = await _post(
        url, "tools/call", {"name": name, "arguments": args}, read_timeout=read_timeout
    )

    items: list[types.TextContent | types.ImageContent | types.EmbeddedResource] = []
    for item in result.get("content", []):
        t = item.get("type")
        if t == "text":
            items.append(types.TextContent(type="text", text=item["text"]))
        elif t == "image":
            items.append(
                types.ImageContent(
                    type="image",
                    data=item["data"],
                    mimeType=item.get("mimeType", "image/png"),
                )
            )
    if not items:
        # Fallback: wrap entire result as JSON text
        items.append(types.TextContent(type="text", text=json.dumps(result)))
    return items


# ── Entry point ───────────────────────────────────────────────────────────────


async def _run() -> None:
    global _http
    _load_cache()
    _http = httpx.AsyncClient(timeout=_timeout())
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
