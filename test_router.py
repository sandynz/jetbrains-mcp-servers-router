#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "mcp>=1.0,<2"]
# ///
"""Unit tests for jetbrains-mcp-servers-router router.py internal logic."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from mcp import types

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
    router._millisecond_timeout_tools.clear()
    router._ambiguous_timeout_tools.clear()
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
def init_seq(session_id="s1"):
    return [make_json_resp({}, session_id=session_id), make_notif_resp()]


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
            router._route_cache[key] = "http://127.0.0.1:64342/stream"
            router._save_cache()
            router._route_cache.clear()
            router._load_cache()
            assert router._route_cache.get(key) == "http://127.0.0.1:64342/stream"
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


# ── T7: dead port (ConnectError) is skipped in _project_paths_at ─────────────
async def t7_dead_port():
    print("T7: dead port -> _project_paths_at returns []")
    reset()
    url = "http://127.0.0.1:9991/stream"
    # _initialize ConnectError -> NOT added to _session_ids; actual call also ConnectError -> ConnectionError
    seq = [
        httpx.ConnectError("refused", request=req(9991)),   # _initialize fails
        httpx.ConnectError("refused", request=req(9991)),   # actual call -> ConnectionError
    ]
    mock, _ = make_mock(seq)
    router._http = mock

    paths = await router._project_paths_at(url)
    assert paths == [], f"expected [], got {paths}"
    assert url not in router._session_ids, "dead port should NOT be in _session_ids (allows re-init later)"
    print(f"  {P} ConnectError -> empty list, no exception raised")
    print(f"  {P} dead port NOT added to _session_ids (re-init allowed on next call)\n")


# ── T11: previously-dead port starts up -> re-init succeeds on next call ──────
async def t11_late_start_ide():
    print("T11: IDE starts after router -> re-init on next _project_paths_at call")
    reset()
    url = "http://127.0.0.1:9980/stream"
    project = _fake_path("project_a")

    # First call: _initialize fails (IDE not yet running), actual request also fails
    call_count = [0]
    ide_result = {"structuredContent": {"projects": [{"path": project}]}}

    async def smart_post(target_url, **kw):
        call_count[0] += 1
        n = call_count[0]
        r = httpx.Request("POST", target_url)
        if n <= 2:
            # Calls 1-2: both fail (IDE dead at startup)
            raise httpx.ConnectError("not yet", request=r)
        elif n == 3:
            # Call 3: _initialize (IDE now alive)
            return make_json_resp({}, session_id="late-s", url=target_url)
        elif n == 4:
            # Call 4: notifications/initialized
            return make_notif_resp(url=target_url)
        else:
            # Call 5: get_repositories
            return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock

    # First call: IDE dead -> returns []
    paths1 = await router._project_paths_at(url)
    assert paths1 == [], f"expected [], got {paths1}"
    assert url not in router._session_ids, "should not be in _session_ids after failed init"
    print(f"  {P} first call (IDE dead): returned []")

    # Second call: IDE now alive -> init succeeds, returns project
    paths2 = await router._project_paths_at(url)
    norm = router._norm(project)
    assert norm in paths2, f"{norm} not in {paths2}"
    assert router._session_ids.get(url) == "late-s"
    print(f"  {P} second call (IDE alive): re-init succeeded, project found")
    print(f"  {P} session ID 'late-s' correctly stored\n")


# ── T8: _project_paths_at parses structuredContent.projects ──────────────────
async def t8_structured_content():
    print("T8: _project_paths_at parses structuredContent.projects (isError=true case)")
    reset()
    url = "http://127.0.0.1:9990/stream"
    ide_result = {
        "isError": True,
        "content": [{"type": "text", "text": "Unable to determine..."}],
        "structuredContent": {"projects": [
            {"path": _fake_path("project_a")},
            {"path": _fake_path("project_b")},
        ]},
    }
    seq = [*init_seq(), make_json_resp(ide_result)]
    mock, _ = make_mock(seq)
    router._http = mock

    paths = await router._project_paths_at(url)
    assert router._norm(_fake_path("project_a")) in paths
    assert router._norm(_fake_path("project_b")) in paths
    print(f"  {P} extracted {len(paths)} paths, both present\n")


# ── T19: _project_paths_at parses embedded Currently open projects JSON ──────
async def t19_embedded_open_projects_text():
    print("T19: _project_paths_at parses embedded Currently open projects JSON")
    reset()
    url = "http://127.0.0.1:9979/stream"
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
    seq = [*init_seq(), make_json_resp(ide_result)]
    mock, _ = make_mock(seq)
    router._http = mock

    paths = await router._project_paths_at(url)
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

    # _discover_ide probes _PORT_COUNT ports; we override them to use only 2 ports for speed
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9987
    router._PORT_COUNT = 2

    # Port 9987: correct IDE accepts the projectPath; port 9988 rejects it.
    call_counts = {"9987": 0, "9988": 0}
    async def smart_post(target_url, **kw):
        port = target_url.split(":")[2].split("/")[0]
        call_counts[port] = call_counts.get(port, 0) + 1
        if port == "9987":
            # _initialize + notif + get_repositories
            if call_counts["9987"] == 1:
                return make_json_resp({}, session_id="new-s")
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
            # Validation and discovery calls both reject the target projectPath.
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
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
        reset()


# ── T12: _route raises RuntimeError when no IDE owns the project ──────────────
async def t12_route_no_ide_found():
    print("T12: _route raises RuntimeError when no IDE found")
    reset()
    project = _fake_path("orphan_project")

    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9970
    router._PORT_COUNT = 2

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
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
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
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9969
    router._PORT_COUNT = 1
    tool_schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
    }
    plain_schema = {"type": "object", "properties": {"projectPath": {"type": "string"}}}

    async def listed(*tools):
        """The list the router makes of an IDE's ``tools/list`` that holds ``tools``."""
        reset()
        mock, _ = make_mock([*init_seq(), make_json_resp({"tools": list(tools)})])
        router._http = mock
        return await router.handle_list_tools()

    def as_sent(tool):
        """What a tool becomes on the wire, fields that are unset left out."""
        return tool.model_dump(mode="json", by_alias=True, exclude_none=True)

    try:
        tools = await listed({"name": "execute_run_configuration", "inputSchema": tool_schema})
        assert "execute_run_configuration" in router._millisecond_timeout_tools
        assert "execute_run_configuration" not in router._ambiguous_timeout_tools
        assert tools[0].inputSchema == tool_schema
        assert list(tools[0].inputSchema["properties"]) == ["timeout"]
        print(f"  {P} records millisecond timeout and leaves IDE schema unchanged")

        # A definition reaches the client as the IDE gave it, not cut down to three
        # fields: without annotations a client cannot tell which tools it may run in
        # parallel.
        definition = {
            "name": "get_symbol_info",
            "description": "Symbol info at a position",
            "inputSchema": plain_schema,
            "title": "Symbol Info",
            "annotations": {
                "title": "Look up a symbol",
                "readOnlyHint": True,
                "idempotentHint": True,
            },
            "outputSchema": {
                "type": "object",
                "properties": {"symbol": {"type": "string"}},
                "required": ["symbol"],
            },
            "_meta": {"origin": "test"},
        }
        tools = await listed(definition, {**definition, "name": "search_symbol"})
        assert [tool.name for tool in tools] == ["get_symbol_info", "search_symbol"]
        assert as_sent(tools[0]) == definition, as_sent(tools[0])
        print(f"  {P} passes a tool's definition on with annotations and outputSchema")

        # The same through the SDK's handler, which is what answers the client. It
        # asks the router for the list afresh, so the IDE is asked again.
        reset()
        mock, _ = make_mock([*init_seq(), make_json_resp({"tools": [definition]})])
        router._http = mock
        response = await router.server.request_handlers[types.ListToolsRequest](
            types.ListToolsRequest(method="tools/list")
        )
        assert [as_sent(tool) for tool in response.root.tools] == [definition]
        print(f"  {P} the list the SDK returns keeps those fields too")

        # What upstream has always done for a tool that comes without a schema.
        tools = await listed({"name": "bare_tool"})
        assert as_sent(tools[0]) == {
            "name": "bare_tool",
            "description": "",
            "inputSchema": {"type": "object", "properties": {}},
        }, as_sent(tools[0])
        print(f"  {P} a tool without an inputSchema still gets an empty one")

        # A field the router cannot read must not cost the whole tool, whichever
        # field it is: the tool goes on with name, description and inputSchema.
        untoward = "Its annotations are not the hints the protocol defines"
        for broken, description in (
            (
                {
                    "name": "odd_tool",
                    "description": untoward,
                    "inputSchema": plain_schema,
                    "annotations": "read-only",
                    "outputSchema": "not a schema",
                },
                untoward,
            ),
            ({"name": "odd_tool", "description": 7, "inputSchema": plain_schema}, ""),
        ):
            with patch.object(router.log, "warning") as warned:
                tools = await listed(broken)
            assert as_sent(tools[0]) == {
                "name": "odd_tool",
                "description": description,
                "inputSchema": plain_schema,
            }, as_sent(tools[0])
            assert warned.call_count == 1 and "odd_tool" in warned.call_args.args[1], (
                warned.call_args_list
            )
        print(f"  {P} a definition that does not read as a tool is cut down to three fields")
    finally:
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
        reset()
    print()


# ── T16: existing tool timeout drives router read timeout ───────────────────
async def t16_tool_timeout_drives_router_timeout():
    print("T16: existing tool timeout drives router read timeout")
    reset()
    url = "http://127.0.0.1:9968/stream"
    router._session_ids[url] = "s1"
    router._millisecond_timeout_tools.add("execute_run_configuration")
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
    router._ambiguous_timeout_tools.add("future_tool")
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
    router._millisecond_timeout_tools.add("execute_run_configuration")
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


# Call helper: route one call to a stubbed IDE that replies with ``ide_result``.
async def routed_call(ide_result, args=None):
    url = "http://127.0.0.1:9965/stream"
    router._session_ids[url] = "s1"
    old_route = router._route

    async def fake_route(_project_path):
        return url

    async def smart_post(target_url, **kw):
        return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._route = fake_route

    try:
        return await router.handle_call_tool(
            "some_tool", args or {"projectPath": _fake_path("project_a")}
        )
    finally:
        router._route = old_route


# ── T20: IDE isError=true reaches the client as isError=true ──────────────────
async def t20_iserror_passthrough():
    print("T20: IDE isError=true reaches the client as isError=true")
    reset()
    error_text = "Tool `no_such_tool` not found"
    result = await routed_call({"isError": True, "content": [{"type": "text", "text": error_text}]})
    assert isinstance(result, types.CallToolResult), type(result)
    assert result.isError is True, "IDE error must not be reported as success"
    assert result.content[0].text == error_text
    print(f"  {P} isError=True forwarded together with the IDE's error text")

    result = await routed_call({"content": [{"type": "text", "text": "ok"}]})
    assert result.isError is False
    assert result.structuredContent is None
    print(f"  {P} result without isError / structuredContent stays a plain success\n")


# ── T21: structuredContent passed through unchanged ───────────────────────────
async def t21_structured_content_passthrough():
    print("T21: structuredContent passed through unchanged")
    reset()
    structured = {"projects": [{"path": _fake_path("project_a")}]}
    result = await routed_call({
        "content": [{"type": "text", "text": json.dumps(structured)}],
        "structuredContent": structured,
    })
    assert result.structuredContent == structured
    assert json.loads(result.content[0].text) == structured
    print(f"  {P} structuredContent returned as-is next to the untouched text block\n")


# ── T22: resource content blocks become EmbeddedResource ─────────────────────
async def t22_embedded_resource_block():
    print("T22: resource content blocks become EmbeddedResource")
    reset()
    blob = {"uri": "file:///path/to/report.txt", "mimeType": "text/plain", "text": "hello"}
    result = await routed_call({
        "content": [
            {"type": "text", "text": "see attached"},
            {"type": "resource", "resource": blob},
        ],
    })
    assert result.content == [
        types.TextContent(type="text", text="see attached"),
        types.EmbeddedResource(type="resource", resource=blob),
    ]
    assert isinstance(result.content[1], types.EmbeddedResource)
    print(f"  {P} text + resource blocks both kept as typed content, in order\n")


# ── T23: unrecognised content blocks keep the raw-JSON fallback ──────────────
async def t23_unknown_block_falls_back_to_json():
    print("T23: unrecognised content blocks keep the raw-JSON fallback")
    reset()
    ide_result = {"content": [{"type": "audio", "data": "AAAA", "mimeType": "audio/wav"}]}
    result = await routed_call(ide_result)
    assert len(result.content) == 1 and result.content[0].type == "text"
    assert json.loads(result.content[0].text) == ide_result
    print(f"  {P} unknown block type wrapped as JSON text instead of dropped\n")


# ── T24: SDK-wrapped handler delivers isError and structuredContent ───────────
async def t24_sdk_handler_reports_iserror():
    print("T24: SDK-wrapped handler delivers isError and structuredContent")
    reset()
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9964
    router._PORT_COUNT = 1
    tool_schema = {"type": "object", "properties": {"projectPath": {"type": "string"}}}
    ide_result = {
        "isError": True,
        "content": [{"type": "text", "text": "Tool `missing_tool` not found"}],
    }

    async def smart_post(target_url, **kw):
        rpc = kw["json"]
        if rpc["method"] == "tools/list":
            return make_json_resp(
                {"tools": [{"name": "missing_tool", "inputSchema": tool_schema}]},
                url=target_url,
            )
        if rpc["method"] == "tools/call" and rpc["params"]["name"] == "get_repositories":
            return make_json_resp(
                {"isError": False, "structuredContent": {"roots": []}}, url=target_url
            )
        # initialize / notifications/initialized / the forwarded tool call
        return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock

    try:
        handler = router.server.request_handlers[types.CallToolRequest]
        response = await handler(
            types.CallToolRequest(
                method="tools/call",
                params=types.CallToolRequestParams(
                    name="missing_tool",
                    arguments={"projectPath": _fake_path("project_a")},
                ),
            )
        )
        assert response.root.isError is True, "client must see the IDE failure"
        assert response.root.content[0].text == "Tool `missing_tool` not found"
        print(f"  {P} CallToolRequest answered with isError=True and the IDE's text\n")
    finally:
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
        reset()


# ── Main ─────────────────────────────────────────────────────────────────────
async def run():
    t1_extract_sse()
    t2_norm()
    t3_cache()
    t13_log_file_parent_created()
    await t4_stale_retry()
    await t5_404_retry()
    await t6_no_infinite_retry()
    await t7_dead_port()
    await t8_structured_content()
    await t19_embedded_open_projects_text()
    await t9_cache_hit()
    await t10_cache_stale()
    await t11_late_start_ide()
    await t12_route_no_ide_found()
    t14_timeout_schema_classification()
    await t15_tool_list_records_timeout_semantics()
    await t16_tool_timeout_drives_router_timeout()
    await t17_ambiguous_timeout_uses_default()
    await t18_zero_tool_timeout()
    await t20_iserror_passthrough()
    await t21_structured_content_passthrough()
    await t22_embedded_resource_block()
    await t23_unknown_block_falls_back_to_json()
    await t24_sdk_handler_reports_iserror()
    print("=" * 55)
    print("All 24 tests PASSED \u2705")

if __name__ == "__main__":
    asyncio.run(run())
