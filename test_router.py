#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "mcp>=1.27.1,<2"]
# ///
"""Unit tests for jetbrains-mcp-servers-router router.py internal logic."""

import asyncio
import errno
import json
import multiprocessing
import os
import runpy
import sys
import tempfile
from contextlib import chdir
from pathlib import Path
from unittest.mock import ANY, AsyncMock, Mock, call, patch

import httpx
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).parent))
import router


def _fake_path(name: str) -> str:
    """Return a platform-appropriate fake project path for test fixtures."""
    if sys.platform == "win32":
        return rf"C:\path\to\{name}"
    return f"/path/to/{name}"

P = "\u2705"
F = "\u274c"

def make_json_resp(result, status=200, session_id="", url="http://test"):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
    hdrs = {"content-type": "application/json"}
    if session_id:
        hdrs["mcp-session-id"] = session_id
    r = httpx.Response(status, content=body, headers=hdrs)
    r.request = httpx.Request("POST", url)
    return r

def make_404(url="http://test"):
    body = json.dumps({"error": {"code": -32000, "message": "Session expired"}}).encode()
    r = httpx.Response(404, content=body, headers={"content-type": "application/json"})
    r.request = httpx.Request("POST", url)
    return r

def make_notif_resp(url="http://test"):
    r = httpx.Response(202, content=b"")
    r.request = httpx.Request("POST", url)
    return r


def make_tool_resp(text="ok", url="http://test"):
    return make_json_resp({"content": [{"type": "text", "text": text}]}, url=url)


def reset():
    router._route_cache.clear()
    router._session_ids.clear()
    router._timeout_is_ms.clear()
    router._req_id = 0

def make_mock(seq):
    """seq: list of httpx.Response or Exception instances, returned/raised in order."""
    box = [0]
    async def _side(*a, **kw):
        i = box[0]
        box[0] += 1
        item = seq[i]
        if isinstance(item, BaseException):
            raise item
        return item
    m = AsyncMock()
    m.post.side_effect = _side
    return m, box

def req(port=9999):
    return httpx.Request("POST", f"http://127.0.0.1:{port}/stream")


def assert_read_timeout(timeout, expected):
    actual = timeout.as_dict()["read"]
    assert actual == expected, f"expected read timeout {expected}, got {actual}"

# Init sequence helper: [initialize-resp, notif-resp]
INIT_RESULT = {"serverInfo": {"name": "PyCharm MCP Server"}, "capabilities": {"tools": {}}}


def init_seq(session_id="s1"):
    return [make_json_resp(INIT_RESULT, session_id=session_id), make_notif_resp()]


# ── T1: _extract_sse ─────────────────────────────────────────────────────────
def t1_extract_sse():
    print("T1: _extract_sse")
    sse = 'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\ndata: [DONE]\n\n'
    res = router._extract_sse(sse)
    assert len(res) == 1 and res[0]["result"]["ok"] is True
    print(f"  {P} parses data lines, skips [DONE]")
    assert router._extract_sse("event: ping\n\n") == []
    print(f"  {P} ignores event-only blocks")
    multi = 'data: {"id":1,"result":{"a":1}}\n\ndata: {"id":2,"result":{"b":2}}\n\n'
    res2 = router._extract_sse(multi)
    assert len(res2) == 2
    print(f"  {P} parses multiple data blocks\n")


# ── T2: _norm normalizes paths ───────────────────────────────────────────────
def t2_norm():
    print("T2: _norm normalizes paths")
    proj = _fake_path("my_project")
    a = router._norm(proj)
    assert a == router._norm(proj), "same input must produce same output"
    print(f"  {P} consistent: same path normalizes identically")
    if sys.platform == "win32":
        assert router._norm(proj.upper()) == a, "Windows: casefold should match"
        print(f"  {P} Windows: mixed-case path compares equal (casefold)")
    else:
        print(f"  {P} non-Windows: no casefold applied")
    print()


# ── T3: cache save / load ─────────────────────────────────────────────────────
def t3_cache():
    print("T3: cache save/load")
    with tempfile.TemporaryDirectory() as tmp:
        old = router._CACHE_PATH
        router._CACHE_PATH = Path(tmp) / "cache.json"
        try:
            reset()
            key = router._norm(_fake_path("test_proj"))
            url = router._stream_url(router._PORTS[0])
            obsolete = router._stream_url(0)
            router._CACHE_PATH.write_text(json.dumps({key: url, "old": obsolete, "bad": []}))
            router._load_cache()
            assert router._route_cache == {key: url}
            router._CACHE_PATH.write_text(json.dumps({"other": url, "old": obsolete}))
            router._save_cache("new", url)
            assert json.loads(router._CACHE_PATH.read_text()) == {"other": url, "new": url}
            router._save_cache("other", None)
            router._save_cache("invalid", obsolete)
            assert json.loads(router._CACHE_PATH.read_text()) == {"new": url}
            print(f"  {P} saved and reloaded correctly\n")
        finally:
            router._CACHE_PATH = old
            reset()


# ── T13: log file parent directory is created ────────────────────────────────
def t13_log_file_parent_created():
    print("T13: log file parent directory is created")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "nested" / "logs" / "router.log"
        old = os.environ.get("JBMCP_LOG_FILE")
        os.environ["JBMCP_LOG_FILE"] = str(log_file)
        handlers = []
        try:
            handlers = router._make_log_handlers()
            assert log_file.exists(), "FileHandler should create the log file"
            assert log_file.parent.is_dir(), "log parent directory should be created"
            print(f"  {P} created missing log directory before FileHandler\n")
        finally:
            for handler in handlers:
                handler.close()
            if old is None:
                os.environ.pop("JBMCP_LOG_FILE", None)
            else:
                os.environ["JBMCP_LOG_FILE"] = old


# ── T4: _post RemoteProtocolError → retry once, succeed ──────────────────────
async def t4_stale_retry():
    print("T4: _post RemoteProtocolError -> retry once")
    reset()
    url = "http://127.0.0.1:9994/stream"
    seq = [
        *init_seq("s1"),                                              # first _initialize
        httpx.RemoteProtocolError("stale", request=req(9994)),        # actual call -> stale
        *init_seq("s2"),                                              # re-_initialize
        make_json_resp({"tools": []}),                                # retry succeeds
    ]
    mock, box = make_mock(seq)
    router._http = mock

    result = await router._post(url, "tools/list", {})
    assert result == {"tools": []}, f"unexpected: {result}"
    assert router._session_ids.get(url) == "s2", "session should be s2"
    assert box[0] == 6, f"expected 6 HTTP calls, got {box[0]}"
    print(f"  {P} stale: reinit + retry -> success, session updated to s2")
    print(f"  {P} exactly 6 HTTP calls (init*2 + notif*2 + stale + retry)\n")


# ── T5: _post 404 → session reinit + retry ───────────────────────────────────
async def t5_404_retry():
    print("T5: _post 404 -> session reinit + retry")
    reset()
    url = "http://127.0.0.1:9993/stream"
    seq = [
        *init_seq("old"),
        make_404(),                                  # 404 on first actual call
        *init_seq("new"),
        make_json_resp({"tools": [{"name": "x"}]}),  # retry succeeds
    ]
    mock, box = make_mock(seq)
    router._http = mock

    result = await router._post(url, "tools/list", {})
    assert result.get("tools") == [{"name": "x"}]
    assert router._session_ids.get(url) == "new"
    print(f"  {P} 404: reinit + retry -> success")
    print(f"  {P} session updated to 'new'\n")


# ── T6: _post no infinite retry on persistent RemoteProtocolError ─────────────
async def t6_no_infinite_retry():
    print("T6: _post no infinite retry on persistent RemoteProtocolError")
    reset()
    url = "http://127.0.0.1:9992/stream"
    seq = [
        *init_seq("s1"),
        httpx.RemoteProtocolError("stale", request=req(9992)),  # stale -> retry
        *init_seq("s2"),
        httpx.RemoteProtocolError("still stale", request=req(9992)),  # stale again (_retry=False)
    ]
    mock, _ = make_mock(seq)
    router._http = mock

    try:
        await router._post(url, "tools/list", {})
        assert False, "should have raised"
    except ConnectionError as e:
        assert "protocol error" in str(e).lower(), str(e)
        print(f"  {P} second RemoteProtocolError -> ConnectionError (no infinite loop)\n")


async def t7_dead_port():
    print("T7: a dead port is unavailable and leaves no session")
    reset()
    url = router._stream_url(9991)
    router._http, _ = make_mock([httpx.ConnectError("refused", request=req(9991))])
    assert await router._project_matches_at(url, ".") is router._Match.UNAVAILABLE
    router._http.post.assert_awaited_once()
    assert url not in router._session_ids


async def t11_late_start_ide():
    print("T11: a newly started IDE is retried on the next lookup")
    reset()
    url = router._stream_url(9980)
    router._http, _ = make_mock([
        httpx.ConnectTimeout("not yet", request=req(9980)),
        *init_seq("late-s"),
        make_tool_resp(),
    ])
    assert await router._project_matches_at(url, ".") is router._Match.UNAVAILABLE
    assert url not in router._session_ids
    assert await router._project_matches_at(url, ".") is router._Match.MATCH
    assert router._session_ids[url] == "late-s"


# ── T8: _project_paths_from_result parses structuredContent.projects ──────────────────
def t8_structured_content():
    print("T8: _project_paths_from_result parses structuredContent.projects (isError=true case)")
    reset()
    ide_result = {
        "isError": True,
        "content": [{"type": "text", "text": "Unable to determine..."}],
        "structuredContent": {"projects": [
            {"path": _fake_path("project_a")},
            {"path": _fake_path("project_b")},
        ]},
    }
    paths = router._project_paths_from_result(ide_result)
    assert router._norm(_fake_path("project_a")) in paths
    assert router._norm(_fake_path("project_b")) in paths
    print(f"  {P} extracted {len(paths)} paths, both present\n")


# ── T19: _project_paths_from_result parses embedded Currently open projects JSON ──────
def t19_embedded_open_projects_text():
    print("T19: _project_paths_from_result parses embedded Currently open projects JSON")
    reset()
    project_a = _fake_path("project_a")
    project_b = _fake_path("project_b")
    open_projects = json.dumps(
        {"projects": [{"path": project_a}, {"path": project_b}]}
    )
    ide_result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": (
                    "Unable to determine the target project for the current MCP tool call.\n"
                    f"Currently open projects: {open_projects}"
                ),
            }
        ],
    }
    paths = router._project_paths_from_result(ide_result)
    assert router._norm(project_a) in paths
    assert router._norm(project_b) in paths
    print(f"  {P} extracted {len(paths)} embedded paths, both present\n")


# ── T9: _route cache-hit validation success (no re-discovery) ─────────────────
async def t9_cache_hit():
    print("T9: _route cache hit -> validation passes -> no re-discovery")
    reset()
    url = "http://127.0.0.1:9989/stream"
    project = _fake_path("project_a")
    norm = router._norm(project)

    router._route_cache[norm] = url
    router._session_ids[url] = "s1"  # already initialized

    ide_result = {
        "isError": False,
        "structuredContent": {"roots": [{"pathRelativeToProject": ""}]},
    }
    seq = [make_json_resp(ide_result)]  # only 1 call: get_repositories for validation
    mock, box = make_mock(seq)
    router._http = mock

    result_url = await router._route(project)
    assert result_url == url
    sent_params = mock.post.call_args_list[0].kwargs["json"]["params"]
    assert sent_params["arguments"]["projectPath"] == norm
    assert box[0] == 1, f"expected 1 HTTP call (validation only), got {box[0]}"
    print(f"  {P} validated cached URL by passing projectPath to get_repositories\n")


# ── T10: _route cache stale -> re-discovers correct IDE ──────────────────────
async def t10_cache_stale():
    print("T10: _route stale cache (wrong port) -> re-discovers correct IDE")
    reset()
    stale_url  = "http://127.0.0.1:9988/stream"  # wrong IDE (doesn't have the project)
    correct_url = "http://127.0.0.1:9987/stream" # correct IDE
    project = _fake_path("project_a")
    norm = router._norm(project)

    router._route_cache[norm] = stale_url
    router._session_ids[stale_url] = "stale-s"

    # Cache validation: stale_url rejects the requested projectPath.
    open_projects = json.dumps({"projects": [{"path": _fake_path("other_project")}]})
    stale_result = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": (
                    f"`projectPath`=`{project}` doesn't correspond to any open project.\n"
                    f"Currently open projects: {open_projects}"
                ),
            }
        ],
    }

    old_ports = router._PORTS
    router._PORTS = range(9987, 9989)

    # Port 9987: correct IDE accepts the projectPath; port 9988 rejects it.
    call_counts = {"9987": 0, "9988": 0}
    async def smart_post(target_url, **kw):
        port = target_url.split(":")[2].split("/")[0]
        call_counts[port] = call_counts.get(port, 0) + 1
        if port == "9987":
            # _initialize + notif + get_repositories
            if call_counts["9987"] == 1:
                return make_json_resp(INIT_RESULT, session_id="new-s")
            elif call_counts["9987"] == 2:
                return make_notif_resp()
            else:
                return make_json_resp(
                    {
                        "isError": False,
                        "structuredContent": {"roots": [{"pathRelativeToProject": ""}]},
                    }
                )
        elif port == "9988":
            if kw["json"]["method"] == "initialize":
                return make_json_resp(INIT_RESULT)
            if kw["json"]["method"] == "notifications/initialized":
                return make_notif_resp()
            return make_json_resp(stale_result)

    mock_client = AsyncMock()
    mock_client.post.side_effect = smart_post
    router._http = mock_client

    try:
        result_url = await router._route(project)
        assert result_url == correct_url, f"expected {correct_url}, got {result_url}"
        assert norm not in router._route_cache or router._route_cache[norm] == correct_url
        print(f"  {P} stale cache detected, re-discovered correct IDE at {correct_url}\n")
    finally:
        router._PORTS = old_ports
        reset()


# ── T12: _route raises RuntimeError when no IDE owns the project ──────────────
async def t12_route_no_ide_found():
    print("T12: _route raises RuntimeError when no IDE found")
    reset()
    project = _fake_path("orphan_project")

    old_ports = router._PORTS
    router._PORTS = range(9970, 9972)

    async def all_dead(target_url, **kw):
        raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

    mock = AsyncMock()
    mock.post.side_effect = all_dead
    router._http = mock

    try:
        try:
            await router._route(project)
            assert False, "should have raised RuntimeError"
        except RuntimeError as e:
            assert "No JetBrains IDE found" in str(e), str(e)
            print(f"  {P} RuntimeError raised: 'No JetBrains IDE found'\n")
    finally:
        router._PORTS = old_ports
        reset()


# ── T14: timeout schema classification ───────────────────────────────────────
def t14_timeout_schema_classification():
    print("T14: timeout schema classification")
    safe_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
    }
    ambiguous_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Retry timeout count"}},
    }
    no_timeout_schema = {"type": "object", "properties": {"projectPath": {"type": "string"}}}

    assert router._has_millisecond_timeout(safe_schema) is True
    assert router._has_millisecond_timeout(ambiguous_schema) is False
    assert router._has_millisecond_timeout(no_timeout_schema) is None
    print(f"  {P} detects millisecond, ambiguous, and absent timeout schemas\n")


# ── T15: tool list records timeout semantics without schema pollution ────────
async def t15_tool_list_records_timeout_semantics():
    print("T15: tool list records timeout semantics without schema pollution")
    reset()
    old_ports = router._PORTS
    router._PORTS = range(9969, 9970)
    tool_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
    }
    result = {"tools": [{"name": "execute_run_configuration", "inputSchema": tool_schema}]}
    seq = [*init_seq(), make_json_resp(result)]
    mock, _ = make_mock(seq)
    router._http = mock

    try:
        tools = await router.handle_list_tools()
        assert router._timeout_is_ms == {"execute_run_configuration": True}
        assert tools[0].inputSchema == tool_schema
        assert list(tools[0].inputSchema["properties"]) == ["timeout"]
        print(f"  {P} records millisecond timeout and leaves IDE schema unchanged\n")
    finally:
        router._PORTS = old_ports
        reset()


# ── T16: existing tool timeout drives router read timeout ───────────────────
async def t16_tool_timeout_drives_router_timeout():
    print("T16: existing tool timeout drives router read timeout")
    reset()
    url = "http://127.0.0.1:9968/stream"
    router._session_ids[url] = "s1"
    router._timeout_is_ms["execute_run_configuration"] = True
    old_route = router._route
    calls = []

    async def fake_route(_project_path):
        return url

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._route = fake_route

    try:
        await router.handle_call_tool(
            "execute_run_configuration",
            {"projectPath": _fake_path("project_a"), "timeout": 120000},
        )
        sent_args = calls[0][1]["json"]["params"]["arguments"]
        assert sent_args["timeout"] == 120000
        assert_read_timeout(calls[0][1]["timeout"], 125.0)
        print(f"  {P} tool timeout forwarded and router read timeout includes grace\n")
    finally:
        router._route = old_route
        reset()


# ── T17: ambiguous timeout keeps default router timeout ──────────────────────
async def t17_ambiguous_timeout_uses_default():
    print("T17: ambiguous timeout keeps default router timeout")
    reset()
    url = "http://127.0.0.1:9967/stream"
    router._session_ids[url] = "s1"
    router._timeout_is_ms["future_tool"] = False
    old_route = router._route
    calls = []

    async def fake_route(_project_path):
        return url

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._route = fake_route

    try:
        await router.handle_call_tool(
            "future_tool",
            {"projectPath": _fake_path("project_a"), "timeout": 120000},
        )
        assert_read_timeout(calls[0][1]["timeout"], router._READ_TIMEOUT_SECONDS)
        print(f"  {P} ambiguous timeout did not override router default\n")
    finally:
        router._route = old_route
        reset()


# ── T18: zero tool timeout disables router read timeout ──────────────────────
async def t18_zero_tool_timeout():
    print("T18: zero tool timeout disables router read timeout")
    reset()
    url = "http://127.0.0.1:9966/stream"
    router._session_ids[url] = "s1"
    router._timeout_is_ms["execute_run_configuration"] = True
    old_route = router._route
    calls = []

    async def fake_route(_project_path):
        return url

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._route = fake_route

    try:
        await router.handle_call_tool(
            "execute_run_configuration",
            {"projectPath": _fake_path("project_a"), "timeout": 0},
        )
        sent_args = calls[0][1]["json"]["params"]["arguments"]
        assert sent_args["timeout"] == 0
        assert_read_timeout(calls[0][1]["timeout"], None)
        print(f"  {P} timeout=0 forwarded and router read timeout disabled\n")
    finally:
        router._route = old_route
        reset()


def t20_ports():
    print("T20: default range, overrides, validation and batching")
    with patch.dict(os.environ, {}, clear=True):
        assert router._configured_ports() == range(64342, 64562)
        os.environ.update(JBMCP_PORT_START="64479", JBMCP_PORT_COUNT="2")
        assert list(router._configured_ports()) == [64479, 64480]
        os.environ["JBMCP_PORT_START"] = "65535"
        assert list(router._configured_ports()) == [65535]
        os.environ["JBMCP_PORTS"] = "64480, 64479,64480"
        assert router._configured_ports() == (64480, 64479)
        for invalid in ("0", "65536", "abc", "64479,"):
            os.environ["JBMCP_PORTS"] = invalid
            try:
                router._configured_ports()
                assert False, f"accepted {invalid}"
            except ValueError as exc:
                assert "JBMCP_PORTS" in str(exc)
    with patch.object(router, "_PORTS", range(1000, 1441)):
        assert [len(batch) for batch in router._port_batches()] == [220, 220, 1]


async def t21_failed_handshake():
    print("T21: failed initialization never receives a project path")
    url = router._stream_url(64480)
    for response in (make_404(), make_json_resp({}), make_json_resp({"serverInfo": {"name": "other"}})):
        reset()
        router._http, _ = make_mock([response])
        assert await router._project_matches_at(url, _fake_path("private")) is router._Match.UNAVAILABLE
        router._http.post.assert_awaited_once()
        assert router._http.post.call_args.kwargs["json"]["method"] == "initialize"
        assert url not in router._session_ids


async def t22_multi_ide():
    print("T22: multiple IDEs, tool union and routing at the last default port")
    reset()
    seen = []

    async def respond(request):
        port = request.url.port
        method = json.loads(request.content)["method"]
        if method == "initialize":
            seen.append(port)
        if port not in (64342, 64479, 64480, 64561):
            raise httpx.ConnectError("refused", request=request)
        if method == "initialize":
            data = json.dumps({"jsonrpc": "2.0", "id": 1, "result": INIT_RESULT})
            return httpx.Response(200, text=f"data: {data}\n\n", headers={"content-type": "text/event-stream"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return make_json_resp({"tools": [{"name": "shared"}, {"name": f"ide_{port}"}]})
        return make_json_resp({"isError": port != 64561, "content": []})

    with patch.object(router, "_PORTS", range(64342, 64562)):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as router._http:
            tools = await router.handle_list_tools()
            assert sorted(seen) == list(router._PORTS)
            assert [t.name for t in tools] == ["shared", "ide_64342", "ide_64479", "ide_64480", "ide_64561"]
            assert await router._route(".") == router._stream_url(64561)
    reset()


def t23_storage_paths():
    print("T23: default storage directory, cache override and disabled logging")
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
        home = Path(tmp)
        os.environ.pop("JBMCP_CACHE", None)
        os.environ.pop("JBMCP_LOG_FILE", None)
        with patch.object(Path, "home", return_value=home):
            default = home / ".jetbrains-mcp-servers-router" / "cache.json"
            assert router._configured_cache_path() == default
            for cache in (default, home / "custom" / "routes.json"):
                if cache != default:
                    os.environ["JBMCP_CACHE"] = str(cache)
                assert router._configured_cache_path() == cache
                with patch.object(router, "_CACHE_PATH", cache):
                    router._save_cache("project", router._stream_url(router._PORTS[0]))
                    assert cache.is_file()
                    handlers = router._make_log_handlers()
                    try:
                        assert (cache.parent / "router.log").is_file()
                    finally:
                        for handler in handlers:
                            handler.close()
        assert not (home / ".jetbrains-mcp-router").exists()

        os.environ["JBMCP_LOG_FILE"] = ""
        handlers = router._make_log_handlers()
        try:
            assert len(handlers) == 1 and handlers[0].stream is sys.stderr
        finally:
            for handler in handlers:
                handler.close()


async def t24_tool_result():
    print("T24: preserve MCP errors, metadata, structured data and mixed content")
    reset()
    payload = {
        "isError": True,
        "_meta": {"trace": "test"},
        "structuredContent": {"code": 1},
        "content": [
            {"type": "text", "text": "Failed", "_meta": {"line": 2}},
            {"type": "image", "data": "YQ==", "mimeType": "image/png"},
            {"type": "resource", "resource": {"uri": "file:///test.txt", "text": "details"}},
        ],
    }
    # Exercise the SDK's registered handler, including its result normalization.
    request = router.types.CallToolRequest(
        params=router.types.CallToolRequestParams(name="example", arguments={})
    )
    handler = router.server.request_handlers[router.types.CallToolRequest]
    with (
        patch.object(router, "_route", AsyncMock(return_value="mock")),
        patch.object(router, "_post", AsyncMock(return_value=payload)),
        patch.object(router.server, "_get_cached_tool_definition", AsyncMock(return_value=None)),
    ):
        response = await handler(request)
        assert response.model_dump(mode="json", by_alias=True, exclude_none=True) == payload


async def t25_structured_only():
    print("T25: structured-only results retain a text fallback")
    payload = {"structuredContent": {"count": 2}}
    with (
        patch.object(router, "_route", AsyncMock(return_value="mock")),
        patch.object(router, "_post", AsyncMock(return_value=payload)),
    ):
        result = await router.handle_call_tool("example", {})
        assert result.structuredContent == {"count": 2}
        assert json.loads(result.content[0].text) == payload


async def t26_concurrent_stale_route():
    print("T26: concurrent calls replace a stale route only once")
    reset()
    project = router._norm(_fake_path("stale"))
    old, new = map(router._stream_url, (9981, 9982))
    router._route_cache[project] = old
    probes = []

    async def matches(url, path):
        probes.append(url)
        await asyncio.sleep(0)
        return router._Match.MATCH if url == new else router._Match.MISMATCH

    with (
        patch.object(router, "_PORTS", (9981, 9982)),
        patch.object(router, "_project_matches_at", matches),
        patch.object(router, "_save_cache") as save,
    ):
        results = await asyncio.gather(router._route(project), router._route(project))
        assert results == [new, new]
        assert router._route_cache[project] == new
        assert probes == [old, new]
        save.assert_called_once_with(project, new)
    reset()


async def t27_no_tool_replay():
    print("T27: never replay a potentially side-effecting call")
    url = router._stream_url(9994)
    for failure in (httpx.RemoteProtocolError("lost response"), make_404()):
        reset()
        router._session_ids[url] = "old"
        router._http, calls = make_mock([failure])
        try:
            await router._post(url, "tools/call", {"name": "execute_terminal_command", "arguments": {}})
        except ConnectionError as exc:
            assert "before retrying" in str(exc)
        else:
            raise AssertionError("Expected an uncertain tool outcome")
        assert calls[0] == 1 and url not in router._session_ids


async def t28_discovery_retry():
    print("T28: get_repositories can still retry once")
    url = router._stream_url(9994)
    for failure in (httpx.RemoteProtocolError("lost response"), make_404()):
        reset()
        router._session_ids[url] = "old"
        router._http, calls = make_mock([failure, *init_seq("new"), make_tool_resp()])
        assert await router._project_matches_at(url, _fake_path("project")) is router._Match.MATCH
        assert calls[0] == 4 and router._session_ids[url] == "new"
        requests = router._http.post.await_args_list
        assert [call.kwargs["json"]["method"] for call in requests] == [
            "tools/call", "initialize", "notifications/initialized", "tools/call",
        ]
        for call in requests:
            assert_read_timeout(call.kwargs["timeout"], router._PROBE_TIMEOUT_SECONDS)
    reset()


async def t29_identity():
    print("T29: IDE handshake uses the server name and version")
    reset()
    router._http, _ = make_mock(init_seq())
    with patch.object(router, "_VERSION", "9.8.7"):
        await router._initialize(router._stream_url(9994))
    info = router._http.post.await_args_list[0].kwargs["json"]["params"]["clientInfo"]
    assert info == {"name": router.server.name, "version": "9.8.7"}
    reset()


async def t30_match_states():
    print("T30: distinguish rejection from temporary or malformed responses")
    project = router._norm(_fake_path("target"))
    other = _fake_path("other")
    for result, expected in [
        ({"content": []}, router._Match.MATCH),
        ({"isError": True, "content": [{"text": "IDE busy"}]}, router._Match.UNAVAILABLE),
        ({"isError": True, "structuredContent": {"projects": [{"path": other}]}}, router._Match.MISMATCH),
        ({"isError": True, "structuredContent": {"projects": [{"path": project}]}}, router._Match.UNAVAILABLE),
        ({"isError": True, "structuredContent": {"projects": []}}, router._Match.MISMATCH),
        ({"isError": True, "content": [{"text": "doesn't correspond to any open project"}]},
         router._Match.MISMATCH),
        ({}, router._Match.UNAVAILABLE),
        ({"content": "malformed"}, router._Match.UNAVAILABLE),
    ]:
        with patch.object(router, "_post", AsyncMock(return_value=result)):
            assert await router._project_matches_at("mock", project) is expected


async def t31_busy_cache():
    print("T31: timeouts preserve cache and session without forwarding")
    reset()
    path = router._norm(".")
    url = router._stream_url(9981)
    router._route_cache[path] = url
    router._session_ids[url] = "session"
    with (
        patch.object(router, "_PORTS", (9981,)),
        patch.object(router, "_http", AsyncMock(), create=True) as http,
        patch.object(router, "_save_cache") as save,
    ):
        post = http.post
        post.side_effect = httpx.ReadTimeout("busy")
        try:
            await router.handle_call_tool("example", {"projectPath": path})
        except RuntimeError as exc:
            assert "busy or offline" in str(exc)
        else:
            raise AssertionError("Unverified route was used")
        assert router._route_cache[path] == url and router._session_ids[url] == "session"
        post.assert_awaited_once()
        assert post.await_args.kwargs["json"]["params"]["name"] == "get_repositories"
        assert_read_timeout(post.await_args.kwargs["timeout"], router._PROBE_TIMEOUT_SECONDS)
        save.assert_not_called()


async def t32_rejection():
    print("T32: an explicit mismatch evicts only the project mapping")
    reset()
    url = router._stream_url(9981)
    path = router._norm(".")
    router._route_cache[path] = url
    router._session_ids[url] = "session"
    with (
        patch.object(router, "_PORTS", (9981,)),
        patch.object(router, "_project_matches_at", return_value=router._Match.MISMATCH) as probe,
        patch.object(router, "_save_cache") as save,
    ):
        result, = await asyncio.gather(router._route(path), return_exceptions=True)
        assert isinstance(result, RuntimeError)
        assert path not in router._route_cache and router._session_ids[url] == "session"
        probe.assert_awaited_once_with(url, path)
        save.assert_called_once_with(path, None, expected_url=url)


async def t33_busy_takeover():
    print("T33: an available IDE replaces an unavailable route in one write")
    reset()
    old, new = map(router._stream_url, (9981, 9982))
    path = router._norm(".")
    router._route_cache[path] = old
    with (
        patch.object(router, "_PORTS", (9981, 9982)),
        patch.object(router, "_project_matches_at",
                     side_effect=[router._Match.UNAVAILABLE, router._Match.MATCH]) as probe,
        patch.object(router, "_save_cache") as save,
    ):
        assert await router._route(path) == new == router._route_cache[path]
        assert [c.args[0] for c in probe.await_args_list] == [old, new]
        save.assert_called_once_with(path, new)


async def t34_known_first():
    print("T34: known IDEs win in configured order, including sessionless IDEs")
    reset()
    a, b = map(router._stream_url, (9981, 9982))
    router._session_ids.update({b: "session", a: ""})
    with (
        patch.object(router, "_PORTS", (9980, 9981, 9982)),
        patch.object(router, "_project_matches_at", return_value=router._Match.MATCH) as probe,
        patch.object(router, "_save_cache") as save,
    ):
        assert await router._route(".") == a
        assert [c.args[0] for c in probe.await_args_list] == [a, b]
        save.assert_called_once_with(router._norm("."), a)


async def t35_fallback():
    print("T35: fall back to remaining ports without repeated probes")
    reset()
    a, b, c = map(router._stream_url, (9981, 9982, 9983))
    router._session_ids[b] = "session"
    async def probe(url, path):
        router._session_ids[c] = "concurrent handshake"
        return router._Match.MATCH if url == c else router._Match.MISMATCH

    with (
        patch.object(router, "_PORTS", (9981, 9982, 9983)),
        patch.object(router, "_PROBE_BATCH_SIZE", 1),
        patch.object(router, "_project_matches_at", side_effect=probe) as calls,
        patch.object(router, "_save_cache"),
    ):
        assert await router._route(".") == c
        assert [call.args[0] for call in calls.await_args_list] == [b, a, c]


async def t36_shared_success():
    print("T36: overlapping calls share validation but execute independently")
    reset()
    path = router._norm(".")
    router._route_cache[path] = router._stream_url(9981)
    with (
        patch.object(router, "_project_matches_at", return_value=router._Match.MATCH) as probe,
        patch.object(router, "_post", return_value={"content": []}) as post,
        patch.object(router, "_save_cache") as save,
    ):
        await asyncio.gather(*(router.handle_call_tool("example", {"projectPath": path, "i": i})
                               for i in range(6)))
        assert probe.await_count == 1
        assert sorted(c.args[2]["arguments"]["i"] for c in post.await_args_list) == list(range(6))
        await router._route(path)
        assert probe.await_count == 2
        save.assert_not_called()


async def t37_shared_failure():
    print("T37: shared failures clear immediately and allow the next attempt")
    reset()
    with (
        patch.object(router, "_PORTS", (9981, 9982)),
        patch.object(router, "_project_matches_at", return_value=router._Match.MISMATCH) as probe,
        patch.object(router, "_save_cache"),
    ):
        results = await asyncio.gather(*(router._route(".") for _ in range(6)), return_exceptions=True)
        assert all(isinstance(r, RuntimeError) for r in results)
        assert probe.await_count == 2 and not router._inflight_routes
        probe.return_value = router._Match.MATCH
        assert await router._route(".") == router._stream_url(9981)


async def t38_cancellation():
    print("T38: cancelling one waiter leaves the shared query running")
    entered, release = asyncio.Event(), asyncio.Event()
    async def resolve(path):
        entered.set()
        await release.wait()
        return "ok"

    with patch.object(router, "_resolve_route", side_effect=resolve) as lookup:
        first = asyncio.create_task(router._route("."))
        await entered.wait()
        second = asyncio.create_task(router._route("."))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        release.set()
        assert first.cancelled() and await second == "ok"
        assert lookup.await_count == 1 and not router._inflight_routes


async def t39_parallel_projects():
    print("T39: different paths resolve concurrently")
    both = asyncio.Event()
    seen = set()
    async def resolve(path):
        seen.add(path)
        if len(seen) == 2:
            both.set()
        await both.wait()
        return path

    with patch.object(router, "_resolve_route", resolve):
        paths = [_fake_path("one"), _fake_path("two")]
        results = await asyncio.wait_for(asyncio.gather(*(router._route(p) for p in paths)), 5)
        assert results == [router._norm(p) for p in paths]


def t40_atomic_failure():
    print("T40: failed replacement preserves the original file and removes the temp file")
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "cache.json"
        target.write_text("{}", encoding="utf-8")
        with (
            patch.object(router, "_CACHE_PATH", target),
            patch.object(router.os, "replace", side_effect=PermissionError) as replace,
            patch.object(router.log, "error") as error,
        ):
            router._save_cache("project", router._stream_url(router._PORTS[0]))
            error.assert_called_once()
            assert replace.call_args.args[0].parent == target.parent
        assert target.read_text() == "{}" and set(target.parent.iterdir()) == {target, target.with_suffix(".json.lock")}


async def t41_timings():
    print("T41: DEBUG timings separate routing and execution without tool data")
    reset()
    with (
        patch.object(router, "_PORTS", (9981,)),
        patch.object(router, "_project_matches_at", return_value=router._Match.MATCH),
        patch.object(router, "_post", return_value={"content": []}),
        patch.object(router, "_save_cache"),
        patch.object(router.log, "debug") as debug,
    ):
        await router.handle_call_tool("example", {"secret": "private-value"})
        lines = [c.args[0] % c.args[1:] for c in debug.call_args_list]
        assert any("source=discovery" in line and "checked=1 elapsed_ms=" in line for line in lines)
        assert any("tool=example" in line and "elapsed_ms=" in line for line in lines)
        assert "private-value" not in str(lines)
    reset()


def timeout_tool(unit="milliseconds", name="build"):
    return {"name": name, "inputSchema": {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": f"Timeout in {unit}"}},
    }}


async def refresh(*catalogs):
    ports = tuple(range(9901, 9901 + len(catalogs)))
    responses = {router._stream_url(p): tools for p, tools in zip(ports, catalogs)}

    async def post(url, method, params):
        assert method == "tools/list"
        tools = responses[url]
        if tools is None:
            raise ConnectionError("offline")
        return {"tools": tools}

    with patch.object(router, "_PORTS", ports), patch.object(router, "_post", post):
        return await router.handle_list_tools()


async def t42_timeout_refresh():
    print("T42: timeout ambiguity is order-independent and clears when the conflicting IDE leaves")
    reset()
    clear, unclear = timeout_tool(), timeout_tool("seconds")
    for first, second in [(clear, unclear), (unclear, clear)]:
        await refresh([first], [second])
        assert router._resolve_tool_read_timeout("build", {"timeout": 1000}) is router._TIMEOUT_UNSET
        await refresh([clear], None)
        assert router._resolve_tool_read_timeout("build", {"timeout": 1000}) == 1 + router._TIMEOUT_GRACE_SECONDS


async def t43_disappearing_timeouts():
    print("T43: a successful refresh drops removed tools and removed timeout arguments")
    reset()
    await refresh([timeout_tool(), timeout_tool("seconds", "removed")])
    assert router._timeout_is_ms == {"build": True, "removed": False}
    await refresh([{"name": "build"}])
    assert router._timeout_is_ms == {}


async def t44_failed_refresh():
    print("T44: offline, empty and malformed refreshes leave the last valid snapshot intact")
    reset()
    await refresh([timeout_tool()])
    for catalog in (None, [], [timeout_tool("seconds"), {}]):
        try:
            await refresh(catalog)
        except (KeyError, RuntimeError):
            pass
        else:
            raise AssertionError("Expected a failed refresh")
        assert router._timeout_is_ms == {"build": True}


async def t45_schema_diagnostics():
    print("T45: cross-batch schema differences log only tool and ports, first definition wins")
    reset()
    a = {"name": "read_file", "inputSchema": {"type": "object", "properties": {}}}
    b = {"name": "read_file", "inputSchema": {"type": "object", "description": "other schema"}}
    with (
        patch.object(router, "_PROBE_BATCH_SIZE", 1),
        patch.object(router.log, "debug") as debug,
        patch.object(router.log, "warning") as warning,
    ):
        tools = await refresh([a], [a], [b])
        assert len(tools) == 1 and tools[0].inputSchema == a["inputSchema"]
        debug.assert_called_once()
        fmt, *args = debug.call_args.args
        message = fmt % tuple(args)
        assert all(x in message for x in ("read_file", "9901", "9903"))
        assert "other schema" not in message
        warning.assert_not_called()
        assert (await refresh([b], [a]))[0].inputSchema == b["inputSchema"]


async def t46_subdirectory():
    print("T46: validate and forward the original subdirectory for CWD, env and explicit paths")
    reset()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        child = root / "src" / "nested"
        child.mkdir(parents=True)
        with (
            chdir(child),
            patch.dict(os.environ, {"JBMCP_DEFAULT_PROJECT": ""}),
            patch.object(router, "_PORTS", (9901,)),
            patch.object(router, "_save_cache"),
            patch.object(router, "_post", return_value={"content": []}) as post,
        ):
            for default, args, expected in [
                ("", {}, child),
                (str(root), {}, root),
                (str(root), {"projectPath": str(child)}, child),
            ]:
                os.environ["JBMCP_DEFAULT_PROJECT"] = default
                await router.handle_call_tool("read_file", args)
                probe, tool = [c.args[2] for c in post.await_args_list]
                assert probe == {"name": "get_repositories", "arguments": {"projectPath": router._norm(str(expected))}}
                assert tool == {"name": "read_file", "arguments": {"projectPath": str(expected)}}
                post.reset_mock()
    reset()


async def t47_rejected_subdirectory():
    print("T47: a rejection never triggers an implicit retry against a parent directory")
    reset()
    child = str(Path(_fake_path("project")) / "src")
    with (
        patch.object(router, "_PORTS", (9901,)),
        patch.object(router, "_post", return_value={"isError": True, "structuredContent": {
            "projects": [{"path": _fake_path("project")}],
        }}) as post,
    ):
        try:
            await router.handle_call_tool("read_file", {"projectPath": child})
        except RuntimeError as exc:
            assert "No JetBrains IDE found" in str(exc)
        else:
            raise AssertionError("Unexpected parent fallback")
        post.assert_awaited_once()
        assert post.await_args.args[2]["arguments"]["projectPath"] == router._norm(child)


def t48_probe_timeout_env():
    print("T48: routing probe timeout follows read timeout conventions")
    with patch.dict(os.environ, JBMCP_LOG_FILE=""):
        os.environ.pop("JBMCP_PROBE_TIMEOUT", None)
        for raw, expected in [(None, 10.0), ("", 10.0), ("2.5", 2.5), ("0", None),
                              ("OFF", None), ("none", None), ("-1", None)]:
            if raw is not None:
                os.environ["JBMCP_PROBE_TIMEOUT"] = raw
            assert runpy.run_path(router.__file__)["_PROBE_TIMEOUT_SECONDS"] == expected
        for raw in ("invalid", "nan", "inf", "-inf", "NaN", "INF"):
            os.environ["JBMCP_PROBE_TIMEOUT"] = raw
            try:
                runpy.run_path(router.__file__)
            except ValueError as exc:
                assert "JBMCP_PROBE_TIMEOUT" in str(exc)
            else:
                raise AssertionError(f"Invalid probe timeout accepted: {raw!r}")


async def t49_probe_timeout_scope():
    print("T49: only routing probes and their handshakes use the probe timeout")
    reset()
    mock, _ = make_mock([
        *init_seq(), make_404(), *init_seq(), make_tool_resp(), make_tool_resp(),
        *init_seq(), make_json_resp({"tools": [{"name": "example"}]}),
    ])
    with (
        patch.object(router, "_http", mock, create=True),
        patch.object(router, "_PORTS", (9981,)),
        patch.object(router, "_save_cache"),
        patch.object(router, "_PROBE_TIMEOUT_SECONDS", 2.5),
        patch.object(router, "_READ_TIMEOUT_SECONDS", 45.0),
    ):
        await router.handle_call_tool("get_repositories", {"projectPath": "."})
        router._session_ids.clear()
        await router.handle_list_tools()
        reads = [call.kwargs["timeout"].read for call in mock.post.await_args_list]
        assert reads == [2.5] * 6 + [45.0] * 4, reads
    reset()


# ── Main ─────────────────────────────────────────────────────────────────────
def _cache_writer(cache, barrier, worker):
    router._CACHE_PATH = cache
    router._LOCK_TIMEOUT = 5.0
    url = router._stream_url(router._PORTS[0])
    barrier.wait(timeout=30)
    for i in range(20):
        router._save_cache(f"{worker}/{i}", url)


def t50_concurrent_writers():
    print("T50: concurrent processes merge independent routes")
    ctx = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "cache.json"
        barrier = ctx.Barrier(4)
        workers = [ctx.Process(target=_cache_writer, args=(cache, barrier, i)) for i in range(4)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=60)
                assert worker.exitcode == 0
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join()
        url = router._stream_url(router._PORTS[0])
        assert json.loads(cache.read_text()) == {f"{w}/{i}": url for w in range(4) for i in range(20)}


def t51_windows_lock():
    print("T51: Windows locking retries, times out and releases only acquired locks")
    crt = Mock(LK_NBLCK=2, LK_UNLCK=0)
    lock, unlock = call(ANY, 2, 1), call(ANY, 0, 1)
    busy = PermissionError(errno.EACCES, "busy")
    url = router._stream_url(router._PORTS[0])
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(router, "_CACHE_PATH", Path(tmp) / "cache.json") as cache,
        patch.dict(sys.modules, msvcrt=crt),
        patch.object(sys, "platform", "win32"),
        patch.object(router, "sleep") as sleep,
        patch.object(router.log, "error") as error,
    ):
        cache.with_name(cache.name + ".lock").write_bytes(b"lock")
        outcomes = Mock(side_effect=[busy, None, None])

        def locking(fd, mode, nbytes):
            assert os.lseek(fd, 0, os.SEEK_CUR) == 0
            return outcomes()

        crt.locking.side_effect = locking
        router._save_cache("one", url)
        assert crt.locking.call_args_list == [lock, lock, unlock]
        sleep.assert_called_once()
        error.assert_not_called()

        crt.reset_mock()
        outcomes.side_effect = busy
        with patch.object(router, "_LOCK_TIMEOUT", 0):
            router._save_cache("timeout", url)
        assert crt.locking.call_args_list == [lock]
        error.assert_called_once()

        crt.reset_mock()
        outcomes.side_effect = OSError(errno.EIO, "lock failed")
        router._save_cache("failed", url)
        assert crt.locking.call_args_list == [lock]
        crt.reset_mock()
        outcomes.side_effect = [None, OSError("unlock failed")]
        router._save_cache("two", url)
        assert crt.locking.call_args_list == [lock, unlock]
        assert error.call_count == 3
        assert outcomes.call_count == 7
        assert json.loads(cache.read_text()) == {"one": url, "two": url}


async def t52_cache_failures():
    print("T52: read failures preserve existing data and routing survives cache failures")
    reset()
    url = router._stream_url(9981)
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(router, "_CACHE_PATH", Path(tmp) / "cache.json") as cache,
        patch.object(router, "_PORTS", (9981,)),
        patch.object(router, "_project_matches_at", return_value=router._Match.MATCH),
        patch.object(router.log, "error") as error,
    ):
        cache.write_text(json.dumps({"other": url}))
        with patch.object(Path, "read_text", side_effect=PermissionError):
            assert await router._route(".") == url
        error.assert_called_once()
        assert router._route_cache[router._norm(".")] == url
        assert json.loads(cache.read_text()) == {"other": url}
        cache.write_text("{broken")
        router._save_cache("new", url)
        assert json.loads(cache.read_text()) == {"new": url}
    reset()


def t53_conditional_eviction():
    print("T53: eviction only removes the rejected URL")
    old, new = map(router._stream_url, (9981, 9982))
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(router, "_CACHE_PATH", Path(tmp) / "cache.json") as cache,
        patch.object(router, "_PORTS", (9981, 9982)),
    ):
        cache.write_text(json.dumps({"project": old, "other": new}))
        router._save_cache("project", None, expected_url=old)
        assert json.loads(cache.read_text()) == {"other": new}

        with patch.object(router, "_replace_cache", wraps=router._replace_cache) as replace:
            router._save_cache("project", None, expected_url=old)
            replace.assert_not_called()
            cache.write_text(json.dumps({"project": new}))
            router._save_cache("project", None, expected_url=old)
            replace.assert_not_called()
            assert json.loads(cache.read_text()) == {"project": new}


async def t54_tool_metadata():
    print("T54: tool metadata comes from the first IDE while outputSchema requires agreement")
    reset()
    first = {
        **timeout_tool(),
        "description": "Build the project",
        "title": "Build",
        "annotations": {"readOnlyHint": False, "title": "Run build"},
        "outputSchema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        "_meta": {"origin": "first"},
    }
    second = {**timeout_tool("seconds"), "title": "Other build", "_meta": {"origin": "second"}}
    tool, = await refresh([first], [second])
    assert tool.outputSchema is None
    assert tool.model_dump(mode="json", by_alias=True, exclude_none=True) == {
        k: v for k, v in first.items() if k != "outputSchema"
    }
    assert tool.meta == first["_meta"]
    assert router._timeout_is_ms == {"build": False}


async def t55_optional_tool_metadata():
    print("T55: absent and null metadata are omitted and missing input schemas are normalized")
    reset()
    empty = {"annotations": None, "outputSchema": None, "title": None, "_meta": None}
    tools = await refresh([{"name": "bare"}, {"name": "nullable", **empty}])
    assert [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools] == [
        {"name": name, "description": "", "inputSchema": {"type": "object", "properties": {}}}
        for name in ("bare", "nullable")
    ]


async def t56_invalid_tool_metadata():
    print("T56: invalid metadata is isolated to the offending fields and tool")
    reset()
    invalid = {"name": "broken", "annotations": {"readOnlyHint": "bad"},
               "title": 42, "_meta": [], "outputSchema": []}
    partial = {"name": "partial", "title": "Keep", "_meta": {"origin": "second"}, "annotations": []}
    with patch.object(router.log, "warning") as warning:
        sibling, broken, kept = await refresh([{"name": "build", "title": "Build"}], [invalid, partial])
    assert (sibling.name, sibling.title) == ("build", "Build")
    assert broken.name == "broken"
    assert broken.annotations is broken.title is broken.meta is broken.outputSchema is None
    assert kept.annotations is None and kept.title == "Keep" and kept.meta == partial["_meta"]
    assert [call.args[0] % call.args[1:] for call in warning.call_args_list] == [
        "Tool broken on port 9902: dropping invalid metadata fields: _meta, annotations, outputSchema, title",
        "Tool partial on port 9902: dropping invalid metadata fields: annotations",
    ]


async def t57_invalid_tool_description():
    print("T57: invalid core fields fail refresh even alongside invalid metadata")
    reset()
    await refresh([timeout_tool()])
    with patch.object(router.log, "warning") as warning:
        try:
            await refresh([{"name": "broken", "description": [], "title": 42}])
        except ValidationError as exc:
            assert any(error["loc"] == ("description",) for error in exc.errors())
        else:
            raise AssertionError("Expected a failed refresh")
        warning.assert_not_called()
    assert router._timeout_is_ms == {"build": True}


async def t58_no_metadata_backfill():
    print("T58: later IDEs cannot fill in missing metadata on the first definition")
    reset()
    second = {
        "name": "build",
        "title": "Build",
        "_meta": {"origin": "second"},
        "outputSchema": {"type": "object"},
    }
    tool, = await refresh([{"name": "build"}], [second])
    assert tool.title is None and tool.meta is None and tool.outputSchema is None


async def t59_output_schema_agreement():
    print("T59: outputSchema is kept only when every definition of the tool agrees")
    reset()
    schema_a = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
    }
    schema_a_reordered = {
        "required": ["ok"],
        "properties": {"ok": {"type": "boolean"}},
        "type": "object",
    }
    schema_b = {
        "type": "object",
        "properties": {"result": {"type": "string"}},
    }
    schema_bool = {"type": "object", "properties": {"v": {"const": True}}}
    schema_int = {"type": "object", "properties": {"v": {"const": 1}}}

    # Matching schemas in both port orders keep outputSchema; other metadata keeps first-definition behavior.
    for first_schema, second_schema in [(schema_a, schema_a_reordered), (schema_a_reordered, schema_a)]:
        first = {"name": "build", "title": "First", "_meta": {"origin": "first"}, "outputSchema": first_schema}
        second = {"name": "build", "title": "Second", "_meta": {"origin": "second"}, "outputSchema": second_schema}
        tool, = await refresh([first], [second])
        assert tool.outputSchema == schema_a
        assert tool.title == "First" and tool.meta == {"origin": "first"}

    # Missing or explicit null outputSchema in either port order omits it without affecting single-IDE tools.
    for with_first in (True, False):
        for absent in ({}, {"outputSchema": None}):
            with_schema = {"name": "build", "outputSchema": schema_a}
            without_schema = {"name": "build", **absent}
            solo = {"name": "solo", "outputSchema": schema_a}
            if with_first:
                tools = {t.name: t for t in await refresh([with_schema, solo], [without_schema])}
            else:
                tools = {t.name: t for t in await refresh([without_schema], [with_schema, solo])}
            assert tools["build"].outputSchema is None
            assert "outputSchema" not in tools["build"].model_dump(mode="json", by_alias=True, exclude_none=True)
            assert tools["solo"].outputSchema == schema_a

    # Conflicting schemas (including bool vs int and non-dict values) in both port orders omit outputSchema
    # while keeping all other fields from the first definition intact.
    for left, right in [(schema_a, schema_b), (schema_b, schema_a),
                        (schema_bool, schema_int), (schema_int, schema_bool),
                        (schema_a, []), ([], schema_a)]:
        first = {
            "name": "build",
            "title": "First title",
            "description": "First desc",
            "inputSchema": {"type": "object", "properties": {"a": {"type": "string"}}},
            "annotations": {"title": "First ann", "readOnlyHint": True},
            "_meta": {"origin": "first"},
            "outputSchema": left,
        }
        second = {
            "name": "build",
            "title": "Second title",
            "description": "Second desc",
            "inputSchema": {"type": "object", "properties": {"b": {"type": "integer"}}},
            "annotations": {"title": "Second ann", "readOnlyHint": False},
            "_meta": {"origin": "second"},
            "outputSchema": right,
        }
        with patch.object(router.log, "warning") as warning:
            tool, = await refresh([first], [second])
        if left == []:
            warning.assert_called_once()
        else:
            warning.assert_not_called()
        assert tool.outputSchema is None
        assert "outputSchema" not in tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        assert tool.title == "First title"
        assert tool.description == "First desc"
        assert tool.inputSchema == first["inputSchema"]
        assert tool.annotations.title == "First ann" and tool.annotations.readOnlyHint is True
        assert tool.meta == {"origin": "first"}
        assert first["outputSchema"] == left and second["outputSchema"] == right

    # Three IDEs: once omitted, a third matching IDE does not restore outputSchema (X -> Y -> X, X -> None -> X).
    for middle in ({"outputSchema": schema_b}, {}, {"outputSchema": None}):
        tool, = await refresh(
            [{"name": "build", "outputSchema": schema_a}],
            [{"name": "build", **middle}],
            [{"name": "build", "outputSchema": schema_a}],
        )
        assert tool.outputSchema is None

    # A fresh refresh where all IDEs agree restores outputSchema.
    tool, = await refresh(
        [{"name": "build", "outputSchema": schema_a}],
        [{"name": "build", "outputSchema": schema_a}],
    )
    assert tool.outputSchema == schema_a


async def run():
    t1_extract_sse()
    t2_norm()
    t3_cache()
    t13_log_file_parent_created()
    t23_storage_paths()
    await t4_stale_retry()
    await t5_404_retry()
    await t6_no_infinite_retry()
    await t7_dead_port()
    t8_structured_content()
    t19_embedded_open_projects_text()
    await t9_cache_hit()
    await t10_cache_stale()
    await t11_late_start_ide()
    await t12_route_no_ide_found()
    t14_timeout_schema_classification()
    await t15_tool_list_records_timeout_semantics()
    await t16_tool_timeout_drives_router_timeout()
    await t17_ambiguous_timeout_uses_default()
    await t18_zero_tool_timeout()
    t20_ports()
    await t21_failed_handshake()
    await t22_multi_ide()
    await t24_tool_result()
    await t25_structured_only()
    await t26_concurrent_stale_route()
    await t27_no_tool_replay()
    await t28_discovery_retry()
    await t29_identity()
    await t30_match_states()
    await t31_busy_cache()
    await t32_rejection()
    await t33_busy_takeover()
    await t34_known_first()
    await t35_fallback()
    await t36_shared_success()
    await t37_shared_failure()
    await t38_cancellation()
    await t39_parallel_projects()
    t40_atomic_failure()
    await t41_timings()
    await t42_timeout_refresh()
    await t43_disappearing_timeouts()
    await t44_failed_refresh()
    await t45_schema_diagnostics()
    await t46_subdirectory()
    await t47_rejected_subdirectory()
    t48_probe_timeout_env()
    await t49_probe_timeout_scope()
    t50_concurrent_writers()
    t51_windows_lock()
    await t52_cache_failures()
    t53_conditional_eviction()
    await t54_tool_metadata()
    await t55_optional_tool_metadata()
    await t56_invalid_tool_metadata()
    await t57_invalid_tool_description()
    await t58_no_metadata_backfill()
    await t59_output_schema_agreement()
    print("=" * 55)
    print("All 59 tests PASSED \u2705")

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        router._CACHE_PATH = Path(tmp) / "cache.json"
        asyncio.run(run())
