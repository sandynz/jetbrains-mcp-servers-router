#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "mcp>=1.0,<2"]
# ///
"""Unit tests for jetbrains-mcp-servers-router router.py internal logic."""

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import router


def _fake_path(name: str) -> str:
    """Return a platform-appropriate fake project path for test fixtures."""
    if sys.platform == "win32":
        return rf"C:\path\to\{name}"
    return f"/path/to/{name}"

P = "\u2705"
F = "\u274c"

MATCH_OK = {"isError": False, "structuredContent": {"roots": [{"pathRelativeToProject": ""}]}}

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


# Probe-test helper: shrink the probe timing so budget-related tests finish quickly.
@contextmanager
def probe_timing(budget, timeout, retry=0.01):
    saved = (
        router._PROBE_BUDGET_SECONDS,
        router._PROBE_TIMEOUT_SECONDS,
        router._PROBE_RETRY_SECONDS,
    )
    router._PROBE_BUDGET_SECONDS = budget
    router._PROBE_TIMEOUT_SECONDS = timeout
    router._PROBE_RETRY_SECONDS = retry
    try:
        yield
    finally:
        (
            router._PROBE_BUDGET_SECONDS,
            router._PROBE_TIMEOUT_SECONDS,
            router._PROBE_RETRY_SECONDS,
        ) = saved


@contextmanager
def warnings_logged():
    """Collect what the router logs at WARNING or above, as (level, message).

    A message logged at a level chosen at run time goes through log.log(), not through
    log.warning(), so watching the latter alone misses it: watching only that once let
    a message that was meant to be quiet pass for one.
    """
    logged = []

    def note(level, *message):
        if isinstance(level, int) and level >= logging.WARNING:
            logged.append((level, message[0] % message[1:] if len(message) > 1 else message[0]))

    with (
        patch.object(router.log, "log", side_effect=note),
        patch.object(router.log, "warning", side_effect=lambda *message: note(logging.WARNING, *message)),
    ):
        yield logged


# ── T25: _project_matches_at returns a three-state result ─────────────────────
async def t25_probe_states():
    print("T25: _project_matches_at returns a three-state result")
    reset()
    url = "http://127.0.0.1:9956/stream"
    router._session_ids[url] = "s1"  # no handshake: exactly one request per probe
    norm = router._norm(_fake_path("project_a"))
    State = router.ProbeResult
    refused = httpx.ConnectError("refused", request=req(9956))
    stalled = httpx.ReadTimeout("stalled", request=req(9956))
    not_found = make_json_resp({}, status=404, url=url)
    cases = [  # (label, canned replies in order, expected state)
        ("connection refused", [refused], State.NOT_MATCHED),
        (
            "IDE rejects projectPath",
            [make_json_resp({"isError": True}, url=url)],
            State.NOT_MATCHED,
        ),
        (
            "restricted endpoint 401",
            [make_json_resp({}, status=401, url=url)],
            State.NOT_MATCHED,
        ),
        # 404 means "session expired": the router re-handshakes once and retries.
        (
            "HTTP 404 after session retry",
            [
                not_found,
                make_json_resp({}, session_id="s2", url=url),
                make_notif_resp(url=url),
                not_found,
            ],
            State.NOT_MATCHED,
        ),
        ("IDE accepts projectPath", [make_json_resp(MATCH_OK, url=url)], State.MATCHED),
        ("read timeout", [stalled], State.INDETERMINATE),
        ("HTTP 500", [make_json_resp({}, status=500, url=url)], State.INDETERMINATE),
        ("HTTP 503", [make_json_resp({}, status=503, url=url)], State.INDETERMINATE),
        ("HTTP 429", [make_json_resp({}, status=429, url=url)], State.INDETERMINATE),
    ]
    for label, replies, expected in cases:
        mock, box = make_mock(replies)
        router._http = mock
        state = await router._project_matches_at(url, norm)
        assert state is expected, f"{label}: expected {expected}, got {state}"
        assert box[0] == len(replies), f"{label}: expected {len(replies)} request(s), got {box[0]}"
        print(f"  {P} {label} -> {expected.name}")

    # An overloaded IDE goes from stalling to refusing connections or to not
    # accepting them in time. Once an attempt was inconclusive, that is still the
    # same overloaded IDE and not a port that turned out to be empty. The IDE's own
    # definite answer still ends the matter.
    connect_timeout = httpx.ConnectTimeout("no answer", request=req(9956))
    after_a_stall = [  # (label, canned replies in order, expected state)
        ("connection refused after a stall", [refused], State.INDETERMINATE),
        ("connect timeout after a stall", [connect_timeout], State.INDETERMINATE),
        (
            "IDE rejects projectPath after a stall",
            [make_json_resp({"isError": True}, url=url)],
            State.NOT_MATCHED,
        ),
        (
            "restricted endpoint 401 after a stall",
            [make_json_resp({}, status=401, url=url)],
            State.NOT_MATCHED,
        ),
    ]
    for label, replies, expected in after_a_stall:
        mock, box = make_mock(replies)
        router._http = mock
        state = await router._project_matches_at(url, norm, inconclusive_before=True)
        assert state is expected, f"{label}: expected {expected}, got {state}"
        assert box[0] == len(replies), f"{label}: expected {len(replies)} request(s), got {box[0]}"
        print(f"  {P} {label} -> {expected.name}")

    # Without an earlier stall, a connection that is not made means an empty port,
    # with one exception: one that times out rather than being refused, on a port
    # the router holds a session with (as with this one, set above). Nothing on a
    # port refuses the connection at once everywhere but on Windows, where such a
    # port times out and so the timeout says nothing. An IDE that has quit leaves
    # a port that refuses, which is what lets a closed IDE be told from a busy one.
    for platform, expected in (
        ("darwin", State.INDETERMINATE),
        ("linux", State.INDETERMINATE),
        ("win32", State.NOT_MATCHED),
    ):
        mock, box = make_mock([connect_timeout])
        router._http = mock
        with patch.object(router.sys, "platform", platform):
            state = await router._project_matches_at(url, norm)
        assert state is expected, f"connect timeout on {platform}: expected {expected}, got {state}"
        assert box[0] == 1, f"one request expected, got {box[0]}"
        print(f"  {P} connect timeout on a port with a session ({platform}) -> {expected.name}")
    mock, box = make_mock([refused])
    router._http = mock
    state = await router._project_matches_at(url, norm)
    assert state is State.NOT_MATCHED, f"a port that refuses is empty, got {state}"
    print(f"  {P} connection refused on a port with a session -> {State.NOT_MATCHED.name}")

    # The IDE accepts the connection and cuts it without answering: something is on
    # the port, and busy. No empty port does that, so this needs no earlier attempt
    # and no platform to go by. _post() retries a cut connection once, handshake
    # included, and a probe that goes on retrying is to warn of it once at the end
    # rather than on every attempt.
    cut = httpx.RemoteProtocolError(
        "Server disconnected without sending a response.", request=req(9956)
    )
    mock, box = make_mock([cut, cut, cut])
    router._http = mock
    with warnings_logged() as loud:
        state = await router._project_matches_at(url, norm)
    assert state is State.INDETERMINATE, state
    # The request, then the handshake and the request of the retry.
    assert box[0] == 3, f"one cut connection is one request and one retry, got {box[0]}"
    assert not loud, f"one attempt is no warning of its own: {loud}"
    print(f"  {P} IDE cuts the connection it accepted -> {State.INDETERMINATE.name}, quietly")
    print()


# ── T26: restricted endpoint (401) is logged at DEBUG, not WARNING ────────────
async def t26_restricted_endpoint_is_quiet():
    print("T26: restricted endpoint (401) is logged at DEBUG, not WARNING")
    reset()
    url = "http://127.0.0.1:9955/stream"
    norm = router._norm(_fake_path("project_a"))
    # No cached session: the handshake and the probe both get a 401.
    mock, box = make_mock([make_json_resp({}, status=401, url=url) for _ in range(2)])
    router._http = mock

    with patch.object(router.log, "warning") as warn:
        state = await router._project_matches_at(url, norm)
    assert state is router.ProbeResult.NOT_MATCHED
    assert box[0] == 2, f"expected handshake + probe, got {box[0]} request(s)"
    assert not warn.called, f"unexpected warnings: {warn.call_args_list}"
    print(f"  {P} 401 on handshake and on probe produced no WARNING\n")


# ── T27: cached route survives a short IDE stall (retry within budget) ────────
async def t27_cached_route_survives_short_stall():
    print("T27: cached route survives a short IDE stall (retry within budget)")
    reset()
    url = "http://127.0.0.1:9954/stream"
    project = _fake_path("project_a")
    norm = router._norm(project)
    router._route_cache[norm] = url
    router._session_ids[url] = "s1"

    # The stall takes the shape it takes on an overloaded IDE: it stops answering,
    # then refuses connections and stops accepting them in time, then answers.
    attempts = [
        httpx.ReadTimeout("stalled", request=req(9954)),
        httpx.ReadTimeout("stalled", request=req(9954)),
        httpx.ConnectError("refused", request=req(9954)),
        httpx.ConnectTimeout("no answer", request=req(9954)),
    ]
    mock, box = make_mock([*attempts, make_json_resp(MATCH_OK, url=url)])
    router._http = mock

    # Every failed attempt is followed by exactly one pause; the success is not.
    sleeping = AsyncMock(side_effect=asyncio.sleep)
    with (
        probe_timing(budget=5.0, timeout=0.05),
        patch.object(router.asyncio, "sleep", sleeping),
        patch.object(router.log, "warning") as warn,
    ):
        result_url = await router._route(project)
    assert result_url == url, f"expected {url}, got {result_url}"
    assert box[0] == 5, f"expected 4 failed probes + 1 success, got {box[0]}"
    assert sleeping.call_count == 4, f"one pause per failed attempt, got {sleeping.call_count}"
    assert router._route_cache[norm] == url, "cached route must be kept"
    assert all(c.args[0] == url for c in mock.post.call_args_list), "probed other ports"
    assert not warn.called, f"recovered stall is not worth a warning: {warn.call_args_list}"
    print(f"  {P} 2 timeouts, a refused and an unanswered connection, then success:")
    print(f"  {P} routed to the cached IDE, no other port probed")
    print(f"  {P} one retry pause after each failure, none after the success")
    print(f"  {P} nothing logged at WARNING\n")


# ── T28: cached route survives an IDE that stays busy past the budget ─────────
async def t28_cached_route_survives_long_stall():
    print("T28: cached route survives an IDE that stays busy past the budget")
    reset()
    url = "http://127.0.0.1:9953/stream"
    project = _fake_path("project_a")
    norm = router._norm(project)
    router._route_cache[norm] = url
    router._session_ids[url] = "s1"

    async def stalled(target_url, **kw):
        raise httpx.ReadTimeout("stalled", request=req(9953))

    mock = AsyncMock()
    mock.post.side_effect = stalled
    router._http = mock

    with probe_timing(budget=0.3, timeout=0.05), patch.object(router.log, "warning") as warn:
        started = time.monotonic()
        try:
            await router._route(project)
            raise AssertionError("should have raised IdeBusyError")
        except router.IdeBusyError as e:
            elapsed = time.monotonic() - started
            message = str(e)
    assert "cached route was kept" in message.lower(), message
    assert "busy" in message.lower(), message
    assert elapsed < 2.0, f"the budget should cap the wait, took {elapsed:.2f}s"
    assert mock.post.call_count >= 3, f"expected retries, got {mock.post.call_count}"
    assert all(c.args[0] == url for c in mock.post.call_args_list), "probed other ports"
    assert router._route_cache[norm] == url, "a busy IDE must not evict the cached route"
    assert warn.call_count == 1, f"one summary warning expected: {warn.call_args_list}"
    print(f"  {P} IdeBusyError after {mock.post.call_count} stalled probes ({elapsed:.2f}s)")
    print(f"  {P} only the cached port was probed, cache entry kept")
    print(f"  {P} a single WARNING summarises the retries, none per attempt")

    # An attempt that uses up the rest of the budget is the last one: nothing is
    # left to wait for, so no pause follows it.
    real_sleep = asyncio.sleep
    sleeping = AsyncMock(side_effect=real_sleep)

    async def stalled_past_the_deadline(target_url, **kw):
        await real_sleep(0.08)  # longer than the whole budget below
        raise httpx.ReadTimeout("stalled", request=req(9953))

    mock = AsyncMock()
    mock.post.side_effect = stalled_past_the_deadline
    router._http = mock

    with (
        probe_timing(budget=0.06, timeout=0.06, retry=1.0),
        patch.object(router.asyncio, "sleep", sleeping),
        patch.object(router.log, "warning") as warn,
    ):
        started = time.monotonic()
        try:
            await router._route(project)
            raise AssertionError("should have raised IdeBusyError")
        except router.IdeBusyError:
            elapsed = time.monotonic() - started
    assert mock.post.call_count == 1, f"expected a single attempt, got {mock.post.call_count}"
    assert not sleeping.called, f"paused after the budget ran out: {sleeping.call_args_list}"
    assert elapsed < 0.5, f"took {elapsed:.2f}s, the attempt alone takes about 0.08s"
    assert warn.call_count == 1, f"one summary warning expected: {warn.call_args_list}"
    print(f"  {P} an attempt that outlasts the budget is not followed by a retry pause")

    # An overloaded IDE stops answering and then refuses connections altogether, or
    # cuts them as soon as they are made, or cuts them from the first attempt on.
    # None of that is a port turning out to be empty: the cached route stays and no
    # other port is probed, which is what keeps a discovery, and whatever follows
    # from one, from starting.
    def overloading(stalls, then):
        """A post for ``_http``: ``stalls`` timeouts, then ``then`` ("cut"/"refused")."""
        left = [stalls]

        async def post(target_url, **kw):
            request = req(9953)
            if left[0] > 0:
                left[0] -= 1
                raise httpx.ReadTimeout("stalled", request=request)
            if then == "cut":
                raise httpx.RemoteProtocolError("cut", request=request)
            raise httpx.ConnectError("refused", request=request)

        return post

    for stalls, then, what in (
        (2, "refused", "stalls, then refused connections"),
        (2, "cut", "stalls, then cut connections"),
        (0, "cut", "cut connections from the first attempt on"),
    ):
        router._route_cache[norm] = url
        mock = AsyncMock()
        mock.post.side_effect = overloading(stalls, then)
        router._http = mock

        with probe_timing(budget=0.3, timeout=0.05), warnings_logged() as loud:
            try:
                await router._route(project)
                raise AssertionError("should have raised IdeBusyError")
            except router.IdeBusyError as e:
                message = str(e)
        assert "cached route was kept" in message.lower(), (what, message)
        # Retries went on past the first refused or cut connection.
        assert mock.post.call_count >= 4, (what, mock.post.call_count)
        assert all(c.args[0] == url for c in mock.post.call_args_list), (what, "probed other ports")
        assert router._route_cache[norm] == url, (what, "an overloaded IDE must not evict the cached route")
        # One warning to sum it up, whichever way the IDE failed.
        assert len(loud) == 1 and "kept timing out or failing" in loud[0][1], (what, loud)
        print(f"  {P} {what}: still busy, the cached route kept, no other port probed")
    print(f"  {P} one warning sums it up, whichever way the IDE failed\n")


# ── T29: discovery stops at the first match instead of waiting out the budget ─
async def t29_discovery_stops_at_first_match():
    print("T29: discovery stops at the first match instead of waiting out the budget")
    reset()
    project = _fake_path("project_a")
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9951  # 9951 keeps stalling, 9952 has the project
    router._PORT_COUNT = 2
    match_url = "http://127.0.0.1:9952/stream"
    router._session_ids[match_url] = "s1"

    async def smart_post(target_url, **kw):
        if target_url.endswith(":9951/stream"):
            raise httpx.ReadTimeout("stalled", request=req(9951))
        return make_json_resp(MATCH_OK, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock

    with tempfile.TemporaryDirectory() as tmp:
        old_cache_path = router._CACHE_PATH
        router._CACHE_PATH = Path(tmp) / "cache.json"
        try:
            with probe_timing(budget=5.0, timeout=0.05):
                started = time.monotonic()
                result_url = await router._route(project)
                elapsed = time.monotonic() - started
            assert result_url == match_url, f"expected {match_url}, got {result_url}"
            assert elapsed < 2.0, f"first match should end discovery early, took {elapsed:.2f}s"
            print(f"  {P} routed to the matching IDE after {elapsed * 1000:.0f}ms (budget 5s)\n")
        finally:
            router._CACHE_PATH = old_cache_path
            router._PORT_START = old_start
            router._PORT_COUNT = old_count
            reset()


# ── T30: discovery with only inconclusive probes raises IdeBusyError ──────────
async def t30_discovery_inconclusive_raises_busy():
    print("T30: discovery with only inconclusive probes raises IdeBusyError")
    reset()
    project = _fake_path("project_a")
    norm = router._norm(project)
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9949  # 9949 is closed, 9950 keeps stalling
    router._PORT_COUNT = 2

    async def smart_post(target_url, **kw):
        if target_url.endswith(":9950/stream"):
            raise httpx.ReadTimeout("stalled", request=req(9950))
        raise httpx.ConnectError("refused", request=req(9949))

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock

    try:
        with probe_timing(budget=0.3, timeout=0.05):
            try:
                await router._route(project)
                raise AssertionError("should have raised IdeBusyError")
            except router.IdeBusyError as e:
                message = str(e)
        assert "No JetBrains IDE found" not in message, message
        assert ":9950/stream" in message, message
        assert ":9949/stream" not in message, "refused port is conclusive, not stalled"
        assert norm not in router._route_cache
        print(f"  {P} IdeBusyError, not 'No IDE found'; only the stalled endpoint is named")

        # The same when the overloaded IDE goes on to refuse connections, or to cut
        # them, from the first attempt on included. Every port concluding that the
        # project is closed is what lets a caller act on it, so that must not be
        # concluded from an IDE that merely stopped answering.
        def overloading(stalls, then):
            """A post for ``_http``: 9950 stalls ``stalls`` times, then "cut"/"refused"."""
            left = [stalls]

            async def post(target_url, **kw):
                request = httpx.Request("POST", target_url)
                if target_url.endswith(":9950/stream"):
                    if left[0] > 0:
                        left[0] -= 1
                        raise httpx.ReadTimeout("stalled", request=request)
                    if then == "cut":
                        raise httpx.RemoteProtocolError("cut", request=request)
                raise httpx.ConnectError("refused", request=request)

            return post

        for stalls, then, what in (
            (2, "refused", "stalls, then refused connections"),
            (2, "cut", "stalls, then cut connections"),
            (0, "cut", "cut connections from the first attempt on"),
        ):
            mock = AsyncMock()
            mock.post.side_effect = overloading(stalls, then)
            router._http = mock

            with probe_timing(budget=0.3, timeout=0.05):
                try:
                    await router._route(project)
                    raise AssertionError("should have raised IdeBusyError")
                except router.IdeBusyError as e:
                    message = str(e)
            assert "No JetBrains IDE found" not in message, (what, message)
            assert ":9950/stream" in message, (what, message)
            assert norm not in router._route_cache, what
            print(f"  {P} {what}: IdeBusyError, not 'No IDE found'")
        print()
    finally:
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
        reset()


# ── T31: probes use their own timeout, handshake included ────────────────────
async def t31_probe_uses_probe_timeout():
    print("T31: probes use their own timeout, handshake included")
    reset()
    url = "http://127.0.0.1:9948/stream"
    norm = router._norm(_fake_path("project_a"))
    # No cached session: initialize + initialized + get_repositories
    mock, box = make_mock([
        make_json_resp({}, session_id="s9", url=url),
        make_notif_resp(url=url),
        make_json_resp(MATCH_OK, url=url),
    ])
    router._http = mock

    with probe_timing(budget=5.0, timeout=3.0):
        state = await router._probe_project(url, norm)
    assert state is router.ProbeResult.MATCHED
    assert box[0] == 3, f"expected handshake (2 requests) + probe, got {box[0]}"
    for call in mock.post.call_args_list:
        assert_read_timeout(call.kwargs["timeout"], 3.0)
    print(f"  {P} all 3 requests used the probe timeout, not the global read timeout")

    # A handshake that times out ends the attempt: the request after it would only
    # time out the same way, after waiting just as long again.
    reset()  # forget the session established above, so that the handshake runs again
    mock, box = make_mock([httpx.ReadTimeout("stalled", request=req(9948))])
    router._http = mock
    with patch.object(router.log, "warning") as warn:
        state = await router._project_matches_at(url, norm)
    assert state is router.ProbeResult.INDETERMINATE
    assert box[0] == 1, f"a stalled handshake must not be followed by a request, got {box[0]}"
    assert not warn.called, f"the retrying probe reports the spent budget once: {warn.call_args_list}"
    print(f"  {P} a handshake timeout is one request and leaves the probe inconclusive")

    # A connection that never opens on a port the router has not reached is a dead
    # port, not a busy IDE, whatever asks: one request, the usual answer, and no
    # warning. (A port it holds a session with is the other case, see T25.)
    router._session_ids.clear()
    mock, box = make_mock([
        httpx.ConnectTimeout("no answer", request=req(9948)),
        httpx.ConnectTimeout("no answer", request=req(9948)),
    ])
    router._http = mock
    with patch.object(router.log, "warning") as warn:
        state = await router._project_matches_at(url, norm)
        assert state is router.ProbeResult.NOT_MATCHED
        assert box[0] == 1, f"a connect timeout must not be followed by a request, got {box[0]}"
        router._session_ids.clear()
        with patch.object(router.log, "log") as logged:
            try:
                await router._post(url, "tools/list", {})  # not a probe: warnings are not held back
                raise AssertionError("should have raised TimeoutError")
            except TimeoutError as exc:
                assert isinstance(exc.__cause__, httpx.ConnectTimeout), exc.__cause__
    assert box[0] == 2, f"one request per call, got {box[0]}"
    assert not warn.called, f"a dead port is not worth a warning: {warn.call_args_list}"
    loud = [call for call in logged.call_args_list if call.args[0] >= logging.WARNING]
    assert not loud, f"a dead port is not worth a warning, logged: {loud}"
    print(f"  {P} a connect timeout is one request, counts as a dead port, and is not a warning")

    # tools/list goes to every candidate port, dead or alive: it waits no longer
    # than a probe.
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9948
    router._PORT_COUNT = 1
    router._session_ids[url] = "s1"
    tool = {"name": "get_repositories", "inputSchema": {"type": "object"}}
    mock, box = make_mock([make_json_resp({"tools": [tool]}, url=url)])
    router._http = mock
    try:
        with probe_timing(budget=5.0, timeout=3.0):
            tools = await router.handle_list_tools()
        assert [t.name for t in tools] == ["get_repositories"]
        assert box[0] == 1, f"expected one tools/list request, got {box[0]}"
        assert_read_timeout(mock.post.call_args.kwargs["timeout"], 3.0)

        # With the probe timeout disabled, tools/list goes by the global read timeout.
        mock, box = make_mock([make_json_resp({"tools": [tool]}, url=url)])
        router._http = mock
        with probe_timing(budget=5.0, timeout=None):
            await router.handle_list_tools()
        assert_read_timeout(mock.post.call_args.kwargs["timeout"], router._READ_TIMEOUT_SECONDS)
    finally:
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
        reset()
    print(f"  {P} tools/list waits no longer than a probe, by the global read timeout if that is off\n")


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
    result = {"tools": [{"name": "execute_run_configuration", "inputSchema": tool_schema}]}
    seq = [*init_seq(), make_json_resp(result)]
    mock, _ = make_mock(seq)
    router._http = mock

    try:
        tools = await router.handle_list_tools()
        assert "execute_run_configuration" in router._millisecond_timeout_tools
        assert "execute_run_configuration" not in router._ambiguous_timeout_tools
        assert tools[0].inputSchema == tool_schema
        assert list(tools[0].inputSchema["properties"]) == ["timeout"]
        print(f"  {P} records millisecond timeout and leaves IDE schema unchanged\n")
    finally:
        router._PORT_START = old_start
        router._PORT_COUNT = old_count
        reset()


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
    await t25_probe_states()
    await t26_restricted_endpoint_is_quiet()
    await t27_cached_route_survives_short_stall()
    await t28_cached_route_survives_long_stall()
    await t29_discovery_stops_at_first_match()
    await t30_discovery_inconclusive_raises_busy()
    await t31_probe_uses_probe_timeout()
    t14_timeout_schema_classification()
    await t15_tool_list_records_timeout_semantics()
    await t16_tool_timeout_drives_router_timeout()
    await t17_ambiguous_timeout_uses_default()
    await t18_zero_tool_timeout()
    print("=" * 55)
    print("All 26 tests PASSED \u2705")

if __name__ == "__main__":
    asyncio.run(run())
