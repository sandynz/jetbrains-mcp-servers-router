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
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch
from xml.sax.saxutils import quoteattr

import httpx
from mcp import types

sys.path.insert(0, str(Path(__file__).parent))

# Tests that run on the default settings write whatever files those name. Point the
# files at a scratch directory, removed when the run ends: a fake route or tool list
# left in the real runtime directory would be served to a real router session. These
# only fill in variables that are unset, so setting them yourself still chooses the
# files. The router reads the variables as it is imported, which is why this is first.
_scratch = tempfile.TemporaryDirectory(prefix="jetbrains-mcp-router-tests-")
os.environ.setdefault("JBMCP_CACHE", str(Path(_scratch.name) / "cache.json"))
os.environ.setdefault("JBMCP_TOOLS_CACHE", str(Path(_scratch.name) / "tools.json"))
os.environ.setdefault("JBMCP_LOG_FILE", str(Path(_scratch.name) / "router.log"))

import router  # noqa: E402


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
    router._listed_tools = frozenset()
    router._stand_in_listed = False
    router._opening.clear()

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


# Cache-test helpers. Each coding-agent session runs its own router process, so the
# cache file is shared; these exercise that without needing several sessions.
def read_cache(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


@contextmanager
def cache_file_at(path, routes=None):
    """Point the router's cache file at ``path``, holding ``routes`` if given."""
    old = router._CACHE_PATH
    router._CACHE_PATH = Path(path)
    reset()
    if routes is not None:
        router._CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        router._CACHE_PATH.write_text(json.dumps(routes), encoding="utf-8")
    try:
        yield router._CACHE_PATH
    finally:
        router._CACHE_PATH = old
        reset()


# Runs in a child process: a second router that stores routes of its own.
_CHILD_SCRIPT = """
import pathlib, sys
sys.path.insert(0, {dir!r})
import router
router._CACHE_PATH = pathlib.Path({cache!r})
print("ready", flush=True)
for i in range({count}):
    router._store_route(
        "/child-{child}/project-%d" % i, "http://127.0.0.1:{child}/stream"
    )
print("done", flush=True)
"""


def start_child(cache, child, count=1):
    """Start another router process that will store ``count`` routes in ``cache``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("JBMCP_")}
    script = _CHILD_SCRIPT.format(
        dir=str(Path(__file__).parent), cache=str(cache), child=child, count=count
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


# ── T46: a route change is merged into the cache file, not written over it ────
def t46_route_change_is_merged_into_the_file():
    print("T46: a route change is merged into the cache file, not written over it")
    norm = router._norm
    with tempfile.TemporaryDirectory() as tmp:
        theirs = {norm(_fake_path("theirs_a")): "http://127.0.0.1:1/stream",
                  norm(_fake_path("theirs_b")): "http://127.0.0.1:2/stream"}
        with cache_file_at(Path(tmp) / "cache.json", theirs):
            # This process only knows about the route it is storing now.
            mine = "http://127.0.0.1:3/stream"
            router._store_route(norm(_fake_path("mine")), mine)
            stored = read_cache(router._CACHE_PATH)
            assert stored == theirs | {norm(_fake_path("mine")): mine}, stored
            print(f"  {P} the two routes another process stored are still there")

            router._store_route(norm(_fake_path("theirs_a")), None)
            stored = read_cache(router._CACHE_PATH)
            assert set(stored) == {norm(_fake_path("theirs_b")), norm(_fake_path("mine"))}, stored
            print(f"  {P} forgetting one route removes that route alone\n")


# ── T47: a route another process removed is not brought back ─────────────────
def t47_removed_route_is_not_resurrected():
    print("T47: a route another process removed is not brought back")
    norm = router._norm
    stale, kept = norm(_fake_path("closed_project")), norm(_fake_path("open_project"))
    routes = {stale: "http://127.0.0.1:1/stream", kept: "http://127.0.0.1:2/stream"}
    with tempfile.TemporaryDirectory() as tmp:
        with cache_file_at(Path(tmp) / "cache.json", routes):
            # This process loaded the cache while the project was still open ...
            router._load_cache()
            assert stale in router._route_cache
            # ... then another process, which found the project closed, forgot the route.
            router._CACHE_PATH.write_text(json.dumps({kept: routes[kept]}), encoding="utf-8")

            # Storing a new route must not write this process's outdated copy back.
            router._store_route(norm(_fake_path("new_project")), "http://127.0.0.1:3/stream")
            stored = read_cache(router._CACHE_PATH)
            assert stale not in stored, f"the removed route came back: {stored}"
            assert set(stored) == {kept, norm(_fake_path("new_project"))}, stored
            print(f"  {P} stale route stays removed after another route is stored")

            # For contrast: writing the whole in-memory copy does bring it back.
            router._save_cache()
            assert stale in read_cache(router._CACHE_PATH), "the contrast needs this"
            print(f"  {P} contrast: _save_cache() with the outdated in-memory copy does bring it back\n")


# ── T48: concurrent router processes do not lose each other's routes ──────────
def t48_processes_keep_each_others_routes():
    print("T48: concurrent router processes do not lose each other's routes")
    children, per_child = 8, 25
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "cache.json"
        running = [start_child(cache, child, per_child) for child in range(children)]
        try:
            for child in running:
                _, err = child.communicate(timeout=180)
                assert child.returncode == 0, err[-500:]
        finally:
            for child in running:
                if child.poll() is None:  # do not leave stragglers behind on failure
                    child.kill()

        stored = read_cache(cache)
        expected = {
            f"/child-{child}/project-{i}" for child in range(children) for i in range(per_child)
        }
        missing = expected - set(stored)
        assert not missing, f"{len(missing)} of {len(expected)} routes lost, e.g. {sorted(missing)[:3]}"
        leftovers = sorted(p.name for p in Path(tmp).iterdir())
        assert leftovers == ["cache.json", "cache.json.lock"], leftovers
        print(f"  {P} {children} processes x {per_child} routes: all {len(expected)} present")
        print(f"  {P} the file is intact JSON and no temporary file is left behind\n")


# ── T49: the cache file is replaced in one step, keeping its permissions ──────
def t49_cache_file_is_replaced_in_one_step():
    print("T49: the cache file is replaced in one step, keeping its permissions")
    with tempfile.TemporaryDirectory() as tmp:
        first = {"/p/old": "http://127.0.0.1:1/stream"}
        with cache_file_at(Path(tmp) / "cache.json", first) as cache:
            cache.chmod(0o644)
            seen = {}
            real_replace = os.replace

            def spying_replace(src, dst):
                seen["old_still_there"] = read_cache(cache)
                seen["new_is_complete"] = read_cache(src)
                seen["beside_cache"] = Path(src).parent == cache.parent
                return real_replace(src, dst)

            with patch.object(router.os, "replace", side_effect=spying_replace):
                router._store_route("/p/new", "http://127.0.0.1:2/stream")
            assert seen["old_still_there"] == first, seen
            assert seen["new_is_complete"] == first | {"/p/new": "http://127.0.0.1:2/stream"}, seen
            assert seen["beside_cache"], "the temporary file must sit next to the cache, to replace it"
            if os.name != "nt":  # POSIX permissions
                assert cache.stat().st_mode & 0o777 == 0o644, oct(cache.stat().st_mode)
            print(f"  {P} the old file stays readable until the complete new one takes its place")
            print(f"  {P} the file keeps the permissions it had\n")


# ── T50: a damaged cache file is started afresh ───────────────────────────────
def t50_damaged_cache_file_is_started_afresh():
    print("T50: a damaged cache file is started afresh")
    with tempfile.TemporaryDirectory() as tmp:
        for damaged in ("{not json", "[1, 2, 3]"):
            with cache_file_at(Path(tmp) / "cache.json"):
                router._CACHE_PATH.write_text(damaged, encoding="utf-8")
                router._load_cache()
                assert router._route_cache == {}, router._route_cache
                router._store_route("/p/one", "http://127.0.0.1:1/stream")
                assert read_cache(router._CACHE_PATH) == {"/p/one": "http://127.0.0.1:1/stream"}
                print(f"  {P} {damaged!r}: read as empty, then replaced with valid JSON")
        print()


# ── T51: a cache write failure is logged, not raised ──────────────────────────
def t51_cache_write_failure_is_logged_not_raised():
    print("T51: a cache write failure is logged, not raised")
    with tempfile.TemporaryDirectory() as tmp:
        blocker = Path(tmp) / "not-a-directory"
        blocker.write_text("", encoding="utf-8")
        with cache_file_at(blocker / "cache.json"), patch.object(router.log, "error") as error:
            router._store_route("/p/one", "http://127.0.0.1:1/stream")  # its directory cannot exist
            router._save_cache()
            # The in-memory route survives, so routing still works without the file.
            assert router._route_cache == {"/p/one": "http://127.0.0.1:1/stream"}
        assert [str(call.args[0]) for call in error.call_args_list] == ["Cache save failed: %s"] * 2
        print(f"  {P} routing goes on with the route in memory; the failure is logged\n")


# ── T52: the cache lock makes another process wait ────────────────────────────
async def t52_lock_makes_another_process_wait():
    print("T52: the cache lock makes another process wait")
    with tempfile.TemporaryDirectory() as tmp:
        with cache_file_at(Path(tmp) / "cache.json"):
            child = start_child(router._CACHE_PATH, child=7)
            try:
                # Hold the lock ourselves while the other router asks for it.
                with router._exclusive_lock(router._lock_path()):
                    assert child.stdout.readline().strip() == "ready", "child did not start"
                    time.sleep(0.5)
                    assert child.poll() is None, "the child wrote without waiting for the lock"
                    assert not router._CACHE_PATH.exists(), "the cache was written under the lock"
                out, err = child.communicate(timeout=120)
            finally:
                if child.poll() is None:
                    child.kill()
            assert child.returncode == 0, err[-500:]
            assert out.split()[-1] == "done", out
            assert read_cache(router._CACHE_PATH) == {"/child-7/project-0": "http://127.0.0.1:7/stream"}
            print(f"  {P} the other router waited, then stored its route once the lock was released")

    # The wait for the lock happens away from the event loop, so the router keeps
    # serving its other work while another process holds the lock.
    held = threading.Event()

    def hold_the_lock():
        with router._exclusive_lock(router._lock_path()):
            held.set()
            time.sleep(0.5)

    url = "http://127.0.0.1:9948/stream"
    old_start = router._PORT_START
    old_count = router._PORT_COUNT
    router._PORT_START = 9948
    router._PORT_COUNT = 1
    router._session_ids[url] = "s1"

    async def match(target_url, **kw):
        return make_json_resp({"isError": False}, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = match
    router._http = mock
    gaps = []  # time between two turns of a task that only sleeps

    async def heartbeat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    with tempfile.TemporaryDirectory() as tmp:
        with cache_file_at(Path(tmp) / "cache.json"):
            holder = threading.Thread(target=hold_the_lock)
            holder.start()
            beat = asyncio.ensure_future(heartbeat())
            try:
                await asyncio.to_thread(held.wait, 10)
                started = time.monotonic()
                assert await router._route(_fake_path("project_a")) == url
                waited = time.monotonic() - started
                stored = read_cache(router._CACHE_PATH)
            finally:
                beat.cancel()
                holder.join(timeout=10)
                router._PORT_START = old_start
                router._PORT_COUNT = old_count
    assert waited > 0.3, f"storing the route should have waited for the lock, took {waited:.2f}s"
    assert stored == {router._norm(_fake_path("project_a")): url}, stored
    assert len(gaps) > 20, f"the heartbeat barely ran: {len(gaps)} beats in {waited:.2f}s"
    assert max(gaps) < waited / 2, (
        f"the event loop stood still for {max(gaps):.2f}s while the lock was held"
    )
    print(f"  {P} the event loop kept running ({len(gaps)} beats) while the lock was held\n")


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


# Config-test helpers.
_NO_CONFIG = Path(__file__).with_name("__no_config_file__.json")  # never exists
NO_ENV = {  # unset every JBMCP_* variable, so defaults really are defaults
    "JBMCP_PORT_START": None,
    "JBMCP_PORT_COUNT": None,
    "JBMCP_HOST": None,
    "JBMCP_CACHE": None,
    "JBMCP_DEFAULT_PROJECT": None,
    "JBMCP_CONNECT_TIMEOUT": None,
    "JBMCP_READ_TIMEOUT": None,
    "JBMCP_WRITE_TIMEOUT": None,
    "JBMCP_POOL_TIMEOUT": None,
    "JBMCP_TIMEOUT_GRACE": None,
    "JBMCP_PROBE_TIMEOUT": None,
    "JBMCP_PROBE_BUDGET": None,
    "JBMCP_DEBUG": None,
    "JBMCP_LOG_FILE": None,
    "JBMCP_AUTO_DISCOVER_PORTS": None,
    "JBMCP_JETBRAINS_CONFIG_DIR": None,
    "JBMCP_DENY_TOOLS": None,
    "JBMCP_AUTO_OPEN": None,
    "JBMCP_OPEN_TIMEOUT": None,
    "JBMCP_OPEN_SETTLE_SECONDS": None,
    "JBMCP_TOOLS_CACHE": None,
}


@contextmanager
def env_overrides(**values):
    """Temporarily set environment variables; a value of None unsets the variable."""
    saved = {name: os.environ.get(name) for name in values}
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def settings_from(config_path, **env):
    """Load settings from ``config_path`` under temporary environment variables.

    Yields the reported problems. On exit the settings are reloaded without any config
    file, which restores the environment-only state the other tests expect.
    """
    try:
        with env_overrides(**env):
            yield router._load_settings(config_path)
    finally:
        router._load_settings(_NO_CONFIG)


def write_config(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


# ── T32: no config file is the environment-only behaviour ────────────────────
def t32_no_config_file_is_environment_only():
    print("T32: no config file -> environment-only defaults")
    defaults = {
        "_PORT_START": 64342,
        "_PORT_COUNT": 10,
        "_HOST": "127.0.0.1",
        "_CACHE_PATH": Path.home() / ".jetbrains-mcp-router" / "cache.json",
        "_DEFAULT_PROJECT": "",
        "_CONNECT_TIMEOUT_SECONDS": 1.5,
        "_READ_TIMEOUT_SECONDS": 60.0,
        "_WRITE_TIMEOUT_SECONDS": 10.0,
        "_POOL_TIMEOUT_SECONDS": 5.0,
        "_TIMEOUT_GRACE_SECONDS": 5.0,
        "_PROBE_TIMEOUT_SECONDS": 10.0,
        "_PROBE_BUDGET_SECONDS": 60.0,
        "_DEBUG": False,
        "_AUTO_DISCOVER_PORTS": False,
        "_JETBRAINS_CONFIG_DIR": "",
        "_PORT_RANGE_EXPLICIT": False,
        "_DENY_TOOLS": frozenset(),
        "_AUTO_OPEN": False,
        "_OPEN_COMMANDS": {},
        "_IDE_FOR_PROJECT": {},
        "_OPEN_TIMEOUT_SECONDS": 150.0,
        "_OPEN_SETTLE_SECONDS": 5.0,
        "_TOOLS_CACHE_PATH": Path.home() / ".jetbrains-mcp-router" / "tools.json",
    }
    with settings_from(_NO_CONFIG, **NO_ENV) as problems:
        assert problems == [], problems
        for attr, expected in defaults.items():
            actual = getattr(router, attr)
            assert actual == expected and type(actual) is type(expected), (
                f"{attr}: expected {expected!r}, got {actual!r}"
            )
        assert router._LOG_FILE == str(Path.home() / ".jetbrains-mcp-router" / "router.log")
        print(f"  {P} {len(defaults)} settings and the log file at their built-in defaults")

    env = {"JBMCP_PORT_START": "70000", "JBMCP_READ_TIMEOUT": "none"}
    with settings_from(_NO_CONFIG, **(NO_ENV | env)):
        assert router._PORT_START == 70000, "environment variables must still apply"
        assert router._READ_TIMEOUT_SECONDS is None
        print(f"  {P} environment variables still apply\n")


# ── T33: config file applies, environment variables take priority ────────────
def t33_config_file_and_env_priority():
    print("T33: config file applies; environment variables take priority over it")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "logs" / "r.log"
        settings = {
            "portStart": 64000,
            "portCount": 2,
            "host": "localhost",
            "cachePath": str(Path(tmp) / "routes.json"),
            "defaultProject": _fake_path("from_config"),
            "connectTimeout": 2.5,
            "readTimeout": None,  # null = no read timeout, like "none" in the environment
            "writeTimeout": 3,
            "poolTimeout": 4.5,
            "timeoutGrace": 0,  # off: never add grace seconds
            "probeTimeout": 25,
            "probeBudget": 5,
            "logFile": str(log_file),
            "debug": True,
            "autoDiscoverPorts": True,
            "jetbrainsConfigDir": _fake_path("jetbrains-config"),
            "denyTools": ["execute_tool", "run_configuration"],
            "autoOpen": True,
            "openCommands": {"GoLand": ["open", "/path/to/GoLand.app", "--args"]},
            "ideForProject": {_fake_path("svc"): "GoLand"},
            "openTimeout": 30,
            "openSettleSeconds": 0,  # off: do not wait once the IDE has the project
            "toolsCachePath": str(Path(tmp) / "tools.json"),
        }
        config = write_config(Path(tmp) / "config.json", settings)
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert router._PORT_START == 64000, router._PORT_START
            assert router._PORT_COUNT == 2, router._PORT_COUNT
            assert router._PORT_RANGE_EXPLICIT is True, "portStart/portCount are configured"
            assert router._HOST == "localhost", router._HOST
            assert router._CACHE_PATH == Path(tmp) / "routes.json", router._CACHE_PATH
            assert router._DEFAULT_PROJECT == _fake_path("from_config")
            assert router._CONNECT_TIMEOUT_SECONDS == 2.5
            assert router._READ_TIMEOUT_SECONDS is None
            assert router._WRITE_TIMEOUT_SECONDS == 3.0
            assert router._POOL_TIMEOUT_SECONDS == 4.5
            assert router._TIMEOUT_GRACE_SECONDS == 0.0
            assert router._PROBE_TIMEOUT_SECONDS == 25.0, router._PROBE_TIMEOUT_SECONDS
            assert router._PROBE_BUDGET_SECONDS == 5.0, router._PROBE_BUDGET_SECONDS
            assert router._LOG_FILE == str(log_file)
            assert router._DEBUG is True
            assert router._AUTO_DISCOVER_PORTS is True
            assert router._JETBRAINS_CONFIG_DIR == _fake_path("jetbrains-config")
            assert router._DENY_TOOLS == frozenset({"execute_tool", "run_configuration"})
            assert router._AUTO_OPEN is True
            assert router._OPEN_COMMANDS == {"GoLand": ("open", "/path/to/GoLand.app", "--args")}
            assert router._IDE_FOR_PROJECT == {_fake_path("svc"): "GoLand"}
            assert router._OPEN_TIMEOUT_SECONDS == 30.0
            assert router._OPEN_SETTLE_SECONDS is None
            assert router._TOOLS_CACHE_PATH == Path(tmp) / "tools.json"
            print(f"  {P} all {len(settings)} config keys applied")

        env = {"JBMCP_PORT_START": "70000", "JBMCP_READ_TIMEOUT": "30"}
        with settings_from(config, **(NO_ENV | env)):
            assert router._PORT_START == 70000, "environment must override the file"
            assert router._READ_TIMEOUT_SECONDS == 30.0, "environment must override the file"
            assert router._PORT_COUNT == 2, "untouched keys still come from the file"
            assert router._HOST == "localhost"
            print(f"  {P} JBMCP_PORT_START / JBMCP_READ_TIMEOUT win over the file")
            print(f"  {P} keys the environment leaves alone still come from the file\n")


# ── T34: config file problems are reported, not fatal ────────────────────────
def t34_config_file_problems_are_reported_not_fatal():
    print("T34: config file problems are reported, not fatal")
    with tempfile.TemporaryDirectory() as tmp:
        config = write_config(Path(tmp) / "config.json", {
            "portStart": "64342",  # a string, not an integer
            "portCount": 2.5,  # not an integer
            "readTimeout": "60",  # a string, not a number
            "writeTimeout": "none",  # "none" is the environment spelling; the file wants null
            "host": 127,  # not a string
            "debug": "yes",  # not a boolean
            "connectTimeout": 0,  # must be greater than 0
            "ports": 10,  # unknown key (typo of portStart)
            "poolTimeout": 4,  # valid, next to the invalid ones
        })
        with settings_from(config, **NO_ENV) as problems:
            text = "\n".join(problems)
            assert router._PORT_START == 64342, "an invalid value falls back to the default"
            assert router._PORT_COUNT == 10, router._PORT_COUNT
            assert router._READ_TIMEOUT_SECONDS == 60.0, router._READ_TIMEOUT_SECONDS
            assert router._WRITE_TIMEOUT_SECONDS == 10.0, router._WRITE_TIMEOUT_SECONDS
            assert router._HOST == "127.0.0.1" and router._DEBUG is False
            assert router._CONNECT_TIMEOUT_SECONDS == 1.5
            assert router._POOL_TIMEOUT_SECONDS == 4.0, "valid keys still apply"
            for key in ("portStart", "portCount", "readTimeout", "writeTimeout", "host",
                        "debug", "connectTimeout", "ports"):
                assert f"'{key}'" in text, f"no problem reported for {key}:\n{text}"
            assert "not recognised" in text, text
            print(f"  {P} {len(problems)} problems reported; invalid keys used their defaults")

        write_config(config, {"portCount": 0})  # nothing would ever be probed
        with settings_from(config, **NO_ENV) as problems:
            assert len(problems) == 1 and "at least 1" in problems[0], problems
            assert router._PORT_COUNT == 10, router._PORT_COUNT
            print(f"  {P} portCount below 1 is a problem, not an empty port range")

        config.write_text("{not json", encoding="utf-8")
        with settings_from(config, **NO_ENV) as problems:
            assert len(problems) == 1 and "not valid JSON" in problems[0], problems
            assert router._PORT_START == 64342 and router._POOL_TIMEOUT_SECONDS == 5.0
            print(f"  {P} malformed JSON: file ignored, one problem reported")

        write_config(config, [1, 2, 3])
        with settings_from(config, **NO_ENV) as problems:
            assert len(problems) == 1 and "JSON object" in problems[0], problems
            print(f"  {P} JSON that is not an object: file ignored, one problem reported")

    missing = Path(tempfile.gettempdir()) / "__no_such_dir__" / "config.json"
    with settings_from(missing, **NO_ENV) as problems:
        assert problems == [], problems
        print(f"  {P} a missing file is not a problem\n")


# ── T35: log settings can come from the config file ──────────────────────────
def t35_log_settings_from_config_file():
    print("T35: log file and debug level can come from the config file")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "from-config" / "router.log"
        config = write_config(Path(tmp) / "config.json", {
            "logFile": str(log_file),
            "debug": True,
        })
        with settings_from(config, **NO_ENV):
            handlers = router._make_log_handlers()
            try:
                assert log_file.exists(), "FileHandler should honour logFile from the file"
                assert handlers[0].level == logging.DEBUG, "debug: true lowers stderr to DEBUG"
                print(f"  {P} logFile from the file creates the log; debug lowers stderr to DEBUG")
            finally:
                for handler in handlers:
                    handler.close()

        # The default log file follows the cache file's directory.
        cache = Path(tmp) / "elsewhere" / "routes.json"
        write_config(config, {"cachePath": str(cache)})
        with settings_from(config, **NO_ENV):
            assert router._LOG_FILE == str(cache.parent / "router.log"), router._LOG_FILE
            print(f"  {P} default log file sits next to a relocated cache file")

        # The environment still has the last word, in both directions.
        env = NO_ENV | {"JBMCP_LOG_FILE": str(Path(tmp) / "from-env.log"), "JBMCP_DEBUG": "0"}
        with settings_from(config, **env):
            handlers = router._make_log_handlers()
            try:
                assert [type(h).__name__ for h in handlers] == ["StreamHandler", "FileHandler"]
                assert handlers[1].baseFilename == str(Path(tmp) / "from-env.log")
                assert handlers[0].level == logging.DEBUG, "JBMCP_DEBUG=0 is still 'on'"
                print(f"  {P} JBMCP_LOG_FILE overrides the file's logFile; JBMCP_DEBUG=0 still enables debug")
            finally:
                for handler in handlers:
                    handler.close()

        write_config(config, {"logFile": "", "debug": False})
        with settings_from(config, **NO_ENV):
            handlers = router._make_log_handlers()
            try:
                assert len(handlers) == 1, "logFile '' disables file logging"
                assert handlers[0].level == logging.WARNING
                print(f"  {P} logFile '' disables file logging; stderr stays at WARNING\n")
            finally:
                for handler in handlers:
                    handler.close()


# ── T36: an invalid environment variable still stops startup ─────────────────
def t36_bad_environment_variable_still_raises():
    print("T36: an invalid environment variable still stops startup")
    config = _NO_CONFIG
    for name, value in (
        ("JBMCP_PORT_START", "abc"),
        ("JBMCP_PORT_START", ""),
        ("JBMCP_PORT_COUNT", "2.5"),
        ("JBMCP_PORT_COUNT", "0"),
        ("JBMCP_PORT_COUNT", "-1"),
        ("JBMCP_READ_TIMEOUT", "xyz"),
        ("JBMCP_AUTO_DISCOVER_PORTS", "maybe"),
        ("JBMCP_CONNECT_TIMEOUT", "0"),
    ):
        env = dict(NO_ENV)
        env[name] = value
        try:
            with settings_from(config, **env):
                raise AssertionError(f"{name}={value!r} should have raised ValueError")
        except ValueError as e:
            assert name in str(e), f"{name}={value!r}: {e}"
            print(f"  {P} {name}={value!r} -> ValueError naming the variable")
    print()


# ── T37: JBMCP_CONFIG selects the config file ────────────────────────────────
def t37_config_path_from_env():
    print("T37: JBMCP_CONFIG selects the config file path")

    def config_path_in(env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("JBMCP_")}
        clean.update(env)
        out = subprocess.run(
            [sys.executable, "-c", "import router; print(router._CONFIG_PATH)"],
            cwd=Path(__file__).parent,
            env=clean,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, out.stderr[-500:]
        return Path(out.stdout.strip())

    assert config_path_in({"JBMCP_CONFIG": "/tmp/wherever/router.json"}) == Path(
        "/tmp/wherever/router.json"
    )
    assert config_path_in({}) == Path.home() / ".jetbrains-mcp-router" / "config.json"
    print(f"  {P} JBMCP_CONFIG honoured; default is ~/.jetbrains-mcp-router/config.json\n")


# ── T38: main() reads the config before logging starts, then reports problems ─
def t38_main_reports_config_problems():
    print("T38: main() reads the config before logging starts, then reports problems")
    with tempfile.TemporaryDirectory() as tmp:
        log_file = Path(tmp) / "router.log"
        config = write_config(Path(tmp) / "config.json", {
            "logFile": str(log_file),
            "portStart": "oops",
        })
        seen = {}

        def fake_basic_config(**kwargs):
            # By the time logging is set up, the file must already have been read.
            seen["log_file"] = router._LOG_FILE
            seen["handlers"] = [type(h).__name__ for h in kwargs["handlers"]]
            for handler in kwargs["handlers"]:
                handler.close()

        with (
            settings_from(config, **NO_ENV),
            patch.object(router, "_CONFIG_PATH", config),
            patch.object(router.asyncio, "run", side_effect=lambda coro: coro.close()),
            patch.object(router.logging, "basicConfig", side_effect=fake_basic_config),
            patch.object(router.log, "warning") as warn,
        ):
            router.main()

        assert seen["log_file"] == str(log_file), seen
        assert seen["handlers"] == ["StreamHandler", "FileHandler"], seen
        # main() logs each problem as log.warning("%s", problem): the text is the 2nd argument.
        reported = [call.args[1] for call in warn.call_args_list if call.args[0] == "%s"]
        assert len(reported) == 1 and "'portStart'" in reported[0], reported
        print(f"  {P} logging started with the file's logFile; its problem was logged")
        print(f"  {P} reported once, after logging was ready\n")


# Port auto-discovery helpers: a fake JetBrains configuration directory.
def ide_config(root, name, **options):
    """Create <root>/<name>/options/mcpServer.xml whose McpServerSettings holds ``options``."""
    options_dir = Path(root) / name / "options"
    options_dir.mkdir(parents=True, exist_ok=True)  # recent_config() may have made it
    lines = "".join(
        f'    <option name="{key}" value="{value}" />\n' for key, value in options.items()
    )
    (options_dir / "mcpServer.xml").write_text(
        "<application>\n"
        '  <component name="McpServerSettings">\n' + lines
        + "  </component>\n</application>\n",
        encoding="utf-8",
    )
    return options_dir.parent


def settings_with_discovery(root, **env):
    """Settings from a file that switches auto-discovery on for the fake ``root``."""
    config = write_config(
        Path(root) / "config.json",
        {
            "autoDiscoverPorts": True,
            "jetbrainsConfigDir": str(root),
            "toolsCachePath": str(Path(root) / "tools.json"),  # never written: no tool list to fall back on
        },
    )
    return settings_from(config, **(NO_ENV | env))


# ── T39: ports are discovered from the installed IDEs' configuration ─────────
def t39_discover_ports_from_ide_configs():
    print("T39: ports are discovered from the installed IDEs' configuration")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "IntelliJIdea2026.3", enableMcpServer="true")
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        ide_config(root, "WebStorm2026.3", enableMcpServer="true")
        ide_config(root, "DataGrip2026.3", consent="GRANTED")  # nothing switched off
        (root / "CLion2026.3").mkdir()  # an IDE directory without a settings file
        ide_config(root, "PhpStorm2026.3")
        # Entries that must not count, whatever they contain.
        for name in ("Toolbox", "Fleet", "Datagrip", "Idea"):
            (root / name).mkdir()
        ide_config(root, "IntelliJIdea2021.2-backup", enableMcpServer="false")
        ide_config(root, "Aqua2026.3", enableMcpServer="true")  # no port known for it
        (root / "GoLand2026.3.txt").write_text("not a directory", encoding="utf-8")

        expected = [64342, 64362, 64402, 64422, 64442, 64542]
        with settings_with_discovery(root) as problems:
            assert problems == [], problems
            assert router._discover_ports() == expected, router._discover_ports()
            assert router._candidate_ports() == expected, router._candidate_ports()
        print(f"  {P} IDEA, CLion, DataGrip, GoLand, PhpStorm and WebStorm ports, ascending")
        print(f"  {P} Toolbox, Fleet, suffixed copies, unknown IDEs and files are left out\n")


# ── T40: the newest version alone decides whether an IDE is switched off ─────
def t40_newest_version_decides_switched_off():
    print("T40: the newest version alone decides whether an IDE is switched off")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "GoLand2025.1", enableMcpServer="true")
        ide_config(root, "GoLand2026.3", enableMcpServer="false")  # off in the newest
        ide_config(root, "CLion2025.1", enableMcpServer="false")  # off only in an old one
        ide_config(root, "CLion2026.3", consent="GRANTED")
        # A file that only holds the legacy plugin's component says nothing about this server.
        legacy = root / "WebStorm2026.3" / "options"
        legacy.mkdir(parents=True)
        (legacy / "mcpServer.xml").write_text(
            "<application>\n"
            '  <component name="MyPluginSettings">\n'
            '    <option name="enableMcpServer" value="false" />\n'
            "  </component>\n"
            "</application>\n",
            encoding="utf-8",
        )
        with settings_with_discovery(root):
            ports = router._discover_ports()
        assert ports == [64362, 64542], ports
        print(f"  {P} GoLand dropped: switched off in 2026.3, even though 2025.1 has it on")
        print(f"  {P} CLion kept: switched off only in the old 2025.1")
        print(f"  {P} WebStorm kept: enableMcpServer under another component is not its setting\n")


# ── T41: ports recorded in any version's settings are included ───────────────
def t41_recorded_ports_are_included():
    print("T41: ports recorded in any version's settings are included")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "WebStorm2025.1", enableMcpServer="true")
        ide_config(root, "WebStorm2026.3", enableMcpServer="true", mcpServerPort="64543")
        ide_config(root, "IntelliJIdea2025.1", enableMcpServer="false", mcpServerPort="64399")
        ide_config(root, "IntelliJIdea2026.3", enableMcpServer="true")
        ide_config(root, "CLion2026.3", mcpServerPort="not-a-port")
        ide_config(root, "Rider2026.3", mcpServerPort="70000")
        ide_config(root, "RubyMine2026.3", mcpServerPort="0")
        with settings_with_discovery(root):
            ports = router._discover_ports()
        assert ports == [64342, 64362, 64399, 64482, 64502, 64542, 64543], ports
        print(f"  {P} WebStorm 64543 (moved off its default) and IDEA's old 64399 are in")
        print(f"  {P} 'not-a-port', 70000 and 0 are ignored; every default port is still there\n")


# ── T42: configuration versions are compared as numbers ──────────────────────
def t42_versions_compare_numerically():
    print("T42: configuration versions are compared as numbers")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "PyCharm1999.1", enableMcpServer="true")
        ide_config(root, "PyCharm2026.9", enableMcpServer="true")
        ide_config(root, "PyCharm2026.10", enableMcpServer="false")  # text sort: before 2026.9
        ide_config(root, "Rider2018.3.2", enableMcpServer="true")
        ide_config(root, "Rider2018.30", enableMcpServer="true")
        versions = {v: p.name for v, p in router._ide_config_dirs(root)["PyCharm"]}
        assert list(versions) == [(1999, 1), (2026, 9), (2026, 10)], versions
        rider = [v for v, _ in router._ide_config_dirs(root)["Rider"]]
        assert rider == [(2018, 3, 2), (2018, 30)], rider
        with settings_with_discovery(root):
            assert 64462 not in router._discover_ports(), "2026.10 is the newest version"
        print(f"  {P} 2026.10 is newer than 2026.9, so PyCharm counts as switched off")
        print(f"  {P} three-part versions compare by their numbers\n")


# ── T43: auto-discovery is off by default and yields to an explicit range ────
def t43_candidate_ports_switch_and_priority():
    print("T43: auto-discovery is off by default and yields to an explicit port range")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ide_config(root, "GoLand2026.3", enableMcpServer="true")

        with settings_from(_NO_CONFIG, **NO_ENV):
            assert router._candidate_ports() == list(range(64342, 64352))
            print(f"  {P} off by default: portStart onwards for portCount ports, as before")

        with settings_with_discovery(root):
            assert router._candidate_ports() == [64422]
            print(f"  {P} on: the discovered ports replace the range")

        # An explicit range wins, whether it comes from the config file ...
        write_config(
            root / "config.json",
            {"autoDiscoverPorts": True, "jetbrainsConfigDir": str(root), "portCount": 3},
        )
        with settings_from(root / "config.json", **NO_ENV):
            assert router._candidate_ports() == [64342, 64343, 64344]
            print(f"  {P} on, with portCount in the file: the explicit range is kept")

        # The environment can switch it on too, and name the directory.
        switched_on = NO_ENV | {
            "JBMCP_AUTO_DISCOVER_PORTS": "1",
            "JBMCP_JETBRAINS_CONFIG_DIR": str(root),
        }
        with settings_from(_NO_CONFIG, **switched_on):
            assert router._candidate_ports() == [64422], router._candidate_ports()
            print(f"  {P} on through JBMCP_AUTO_DISCOVER_PORTS=1, directory from the environment")

        # The other spellings work too, whatever the file says.
        config = write_config(
            root / "config.json",
            {"autoDiscoverPorts": True, "jetbrainsConfigDir": str(root)},
        )
        for off in ("0", "false", "NO", " Off "):
            with settings_from(config, **(NO_ENV | {"JBMCP_AUTO_DISCOVER_PORTS": off})):
                assert router._candidate_ports() == list(range(64342, 64352)), off
        print(f"  {P} 0, false, no and off turn it off, even where the file has it on")

        for on in ("true", "YES", "on"):
            switched_on = NO_ENV | {
                "JBMCP_AUTO_DISCOVER_PORTS": on,
                "JBMCP_JETBRAINS_CONFIG_DIR": str(root),
            }
            with settings_from(_NO_CONFIG, **switched_on):
                assert router._candidate_ports() == [64422], on
        print(f"  {P} true, yes and on turn it on, like 1")

        # A port range the file gets wrong is not an explicit range: the value was
        # rejected and the default is in force, so auto-discovery stays on.
        write_config(
            root / "config.json",
            {
                "autoDiscoverPorts": True,
                "jetbrainsConfigDir": str(root),
                "portStart": "bad",
            },
        )
        with settings_from(root / "config.json", **NO_ENV) as problems:
            assert router._candidate_ports() == [64422], router._candidate_ports()
            assert any("'portStart'" in problem for problem in problems), problems
        print(f"  {P} a rejected portStart is reported and does not count as an explicit range")

        # An explicit range always wins, from the file or from the environment.
        config = write_config(
            root / "config.json",
            {"autoDiscoverPorts": True, "jetbrainsConfigDir": str(root)},
        )
        with settings_from(config, **(NO_ENV | {"JBMCP_PORT_START": "70000"})):
            assert router._candidate_ports() == list(range(70000, 70010))
            print(f"  {P} on, with JBMCP_PORT_START set: the explicit range is kept\n")


# ── T44: auto-discovery finding nothing is reported clearly ──────────────────
async def t44_discovery_found_nothing_is_reported():
    print("T44: auto-discovery finding nothing is reported clearly")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)  # no IDE configuration at all
        (root / "Toolbox").mkdir()
        mock = AsyncMock()
        router._http = mock
        try:
            with settings_with_discovery(root):
                assert router._candidate_ports() == []
                try:
                    await router._route(_fake_path("project_a"))
                    raise AssertionError("should have raised RuntimeError")
                except RuntimeError as e:
                    routing_error = str(e)
                try:
                    await router.handle_list_tools()
                    raise AssertionError("should have raised RuntimeError")
                except RuntimeError as e:
                    listing_error = str(e)
            assert "No JetBrains IDE found" in routing_error, routing_error
            for message in (routing_error, listing_error):
                assert "auto-discovery found no IDE" in message and str(root) in message, message
            assert not mock.post.called, "with no port to probe, nothing is sent"
            print(f"  {P} nothing probed; routing and tool listing both say why\n")
        finally:
            reset()


# ── T45: the default configuration directory follows the platform ────────────
def t45_default_config_dir_per_platform():
    print("T45: the default configuration directory follows the platform")
    home = Path("/home/tester")
    cases = [
        ("darwin", {}, home / "Library" / "Application Support" / "JetBrains"),
        ("linux", {}, home / ".config" / "JetBrains"),
        ("linux", {"XDG_CONFIG_HOME": "/xdg"}, Path("/xdg/JetBrains")),
        (
            "win32",
            {"APPDATA": r"C:\Users\tester\AppData\Roaming"},
            Path(r"C:\Users\tester\AppData\Roaming") / "JetBrains",
        ),
        ("win32", {}, home / "AppData" / "Roaming" / "JetBrains"),
    ]
    for platform, env, expected in cases:
        overrides = dict.fromkeys(("XDG_CONFIG_HOME", "APPDATA"))
        overrides.update(env)
        with (
            patch.object(router.sys, "platform", platform),
            patch.object(router.Path, "home", return_value=home),
            env_overrides(**overrides),
        ):
            actual = router._default_jetbrains_config_dir()
        assert actual == expected, f"{platform} {env}: expected {expected}, got {actual}"
        print(f"  {P} {platform} {env or '(defaults)'} -> {expected}")
    print()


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
    old_route = router._resolve_route
    calls = []

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._resolve_route = fake_route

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
        router._resolve_route = old_route
        reset()


# ── T17: ambiguous timeout keeps default router timeout ──────────────────────
async def t17_ambiguous_timeout_uses_default():
    print("T17: ambiguous timeout keeps default router timeout")
    reset()
    url = "http://127.0.0.1:9967/stream"
    router._session_ids[url] = "s1"
    router._ambiguous_timeout_tools.add("future_tool")
    old_route = router._resolve_route
    calls = []

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._resolve_route = fake_route

    try:
        await router.handle_call_tool(
            "future_tool",
            {"projectPath": _fake_path("project_a"), "timeout": 120000},
        )
        assert_read_timeout(calls[0][1]["timeout"], router._READ_TIMEOUT_SECONDS)
        print(f"  {P} ambiguous timeout did not override router default\n")
    finally:
        router._resolve_route = old_route
        reset()


# ── T18: zero tool timeout disables router read timeout ──────────────────────
async def t18_zero_tool_timeout():
    print("T18: zero tool timeout disables router read timeout")
    reset()
    url = "http://127.0.0.1:9966/stream"
    router._session_ids[url] = "s1"
    router._millisecond_timeout_tools.add("execute_run_configuration")
    old_route = router._resolve_route
    calls = []

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        calls.append((target_url, kw))
        return make_tool_resp(url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._resolve_route = fake_route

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
        router._resolve_route = old_route
        reset()


# Call helper: route one call to a stubbed IDE that replies with ``ide_result``.
async def routed_call(ide_result, args=None):
    url = "http://127.0.0.1:9965/stream"
    router._session_ids[url] = "s1"
    old_route = router._resolve_route

    async def fake_route(_project_path):
        return url, None

    async def smart_post(target_url, **kw):
        return make_json_resp(ide_result, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    router._resolve_route = fake_route

    try:
        return await router.handle_call_tool(
            "some_tool", args or {"projectPath": _fake_path("project_a")}
        )
    finally:
        router._resolve_route = old_route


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


# Deny-tools helper. What one IDE offers; the middle and the last are real tool names.
IDE_TOOLS = [
    {"name": "get_file_text_by_path", "inputSchema": {"type": "object"}},
    {"name": "execute_tool", "inputSchema": {"type": "object"}},
    {"name": "get_repositories", "inputSchema": {"type": "object"}},
]


def cache_config(tmp, **settings):
    """A config file with ``settings`` on top of cache paths inside ``tmp``.

    The cache paths go into the config on purpose. NO_ENV unsets the variables that
    would point them at the scratch directory, and a test that routes or lists tools
    would otherwise write the real files.
    """
    return write_config(
        Path(tmp) / "config.json",
        {
            "cachePath": str(Path(tmp) / "cache.json"),
            "toolsCachePath": str(Path(tmp) / "tools.json"),
            **settings,
        },
    )


def deny_config(tmp, *names):
    """cache_config() denying ``names``."""
    return cache_config(tmp, denyTools=list(names))


@contextmanager
def stub_ide(tools):
    """A single IDE on port 9963 that offers ``tools`` and owns whatever project is asked.

    Yields the mocked HTTP client, which records every request the router sends. Enter
    it after ``settings_from``, which reloads the settings and with them the port range.
    """
    old_start, old_count = router._PORT_START, router._PORT_COUNT
    router._PORT_START, router._PORT_COUNT = 9963, 1
    reset()
    router._session_ids["http://127.0.0.1:9963/stream"] = "s1"  # no handshake needed

    async def smart_post(target_url, **kw):
        rpc = kw["json"]
        if rpc["method"] == "tools/list":
            return make_json_resp({"tools": tools}, url=target_url)
        if rpc["params"].get("name") == "get_repositories":
            return make_json_resp(
                {"isError": False, "structuredContent": {"roots": []}}, url=target_url
            )
        return make_json_resp({"content": [{"type": "text", "text": "ok"}]}, url=target_url)

    mock = AsyncMock()
    mock.post.side_effect = smart_post
    router._http = mock
    try:
        yield mock
    finally:
        router._PORT_START, router._PORT_COUNT = old_start, old_count
        reset()


# ── T53: denyTools is read from the config file or the environment ───────────
def t53_deny_tools_setting():
    print("T53: denyTools is read from the config file or JBMCP_DENY_TOOLS")
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config.json"

        with settings_from(_NO_CONFIG, **NO_ENV):
            assert router._DENY_TOOLS == frozenset(), router._DENY_TOOLS
            print(f"  {P} off by default: nothing is kept from the client")

        write_config(config, {"denyTools": ["execute_tool", "run_configuration", "execute_tool"]})
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert router._DENY_TOOLS == frozenset({"execute_tool", "run_configuration"})
            print(f"  {P} config file: a list of names; duplicates collapse")

        write_config(config, {"denyTools": []})
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [] and router._DENY_TOOLS == frozenset()
            print(f"  {P} an empty list keeps nothing back, like the default")

        write_config(config, {"denyTools": ["run_configuration"]})
        with settings_from(
            config, **(NO_ENV | {"JBMCP_DENY_TOOLS": "execute_tool, get_repositories ,"})
        ):
            assert router._DENY_TOOLS == frozenset({"execute_tool", "get_repositories"})
            print(f"  {P} JBMCP_DENY_TOOLS: comma-separated, and it overrides the file")

        for bad in ("execute_tool", {"name": "execute_tool"}, ["execute_tool", ""], ["x", 7]):
            write_config(config, {"denyTools": bad})
            with settings_from(config, **NO_ENV) as problems:
                assert router._DENY_TOOLS == frozenset(), (bad, router._DENY_TOOLS)
                assert len(problems) == 1 and "'denyTools'" in problems[0], (bad, problems)
                print(f"  {P} denyTools={bad!r}: reported and ignored, nothing kept back")
    print()


# ── T54: denied tools are left out of the tool list ──────────────────────────
async def t54_denied_tools_are_left_out_of_the_list():
    print("T54: denied tools are left out of the tool list")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "execute_tool")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS) as mock:
            names = [tool.name for tool in await router.handle_list_tools()]
            assert names == ["get_file_text_by_path", "get_repositories"], names
            probed = {call.args[0] for call in mock.post.call_args_list}
            assert probed == {"http://127.0.0.1:9963/stream"}, probed
            print(f"  {P} execute_tool is gone; the other two are still offered")

        with settings_from(cache_config(tmp), **NO_ENV), stub_ide(IDE_TOOLS):
            names = [tool.name for tool in await router.handle_list_tools()]
            assert names == [tool["name"] for tool in IDE_TOOLS], names
            print(f"  {P} without denyTools, the same IDE's list comes through complete\n")


# ── T55: a call to a denied tool is refused before any routing ───────────────
async def t55_denied_tool_call_is_refused_without_routing():
    print("T55: a call to a denied tool is refused before any routing")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "execute_tool")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS) as mock:
            result = await router.handle_call_tool(
                "execute_tool", {"projectPath": _fake_path("project_a"), "command": "make"}
            )
            assert isinstance(result, types.CallToolResult), type(result)
            assert result.isError is True, "the client must see the refusal as an error"
            assert "execute_tool" in result.content[0].text, result.content[0].text
            assert "denyTools" in result.content[0].text, result.content[0].text
            assert not mock.post.called, "a refused call must not reach an IDE or probe"
            assert not router._route_cache, "a refused call must not route or cache anything"
            print(f"  {P} isError=True naming the tool and the setting")
            print(f"  {P} no HTTP request sent: nothing probed, nothing routed\n")


# ── T56: routing still works when the probing tool itself is denied ───────────
async def t56_probes_survive_denying_the_probe_tool():
    print("T56: routing still works when the probing tool itself is denied")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "get_repositories")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS):
            project = _fake_path("project_a")
            # Discovery asks the IDE through get_repositories; that must keep working.
            url = await router._route(project)
            assert url == "http://127.0.0.1:9963/stream", url
            assert router._norm(project) in router._route_cache

            result = await router.handle_call_tool("get_file_text_by_path", {"projectPath": project})
            assert result.isError is False and result.content[0].text == "ok"

            refused = await router.handle_call_tool("get_repositories", {"projectPath": project})
            assert refused.isError is True, "the client still cannot call it"
            names = [tool.name for tool in await router.handle_list_tools()]
            assert "get_repositories" not in names, names
            print(f"  {P} the router's own probes are not subject to denyTools")
            print(f"  {P} other tools route as usual; the client cannot call the probe tool\n")


# ── T57: through the SDK, a denied tool is neither listed nor callable ────────
async def t57_sdk_handler_refuses_denied_tool():
    print("T57: through the SDK, a denied tool is neither listed nor callable")
    with tempfile.TemporaryDirectory() as tmp:
        config = deny_config(tmp, "execute_tool")
        with settings_from(config, **NO_ENV), stub_ide(IDE_TOOLS) as mock:
            list_handler = router.server.request_handlers[types.ListToolsRequest]
            call_handler = router.server.request_handlers[types.CallToolRequest]

            listed = await list_handler(types.ListToolsRequest(method="tools/list"))
            assert [tool.name for tool in listed.root.tools] == [
                "get_file_text_by_path",
                "get_repositories",
            ]

            response = await call_handler(
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(
                        name="execute_tool",
                        arguments={"projectPath": _fake_path("project_a")},
                    ),
                )
            )
            assert response.root.isError is True, "the client must see the refusal as an error"
            assert "execute_tool" in response.root.content[0].text

            forwarded = [
                call.kwargs["json"]["params"]["name"]
                for call in mock.post.call_args_list
                if call.kwargs["json"]["method"] == "tools/call"
            ]
            assert forwarded == [], f"tools/call requests reached the IDE: {forwarded}"
            print(f"  {P} tools/list leaves it out; tools/call answers isError=True")
            print(f"  {P} no tools/call for the denied tool reaches any IDE\n")


# Auto-open helpers: recent projects in a fake JetBrains configuration directory, and
# an IDE that is off until the router starts it.
OPEN_COMMAND = ["open", "-g", "-na", "/path/to/GoLand.app/Contents/MacOS/goland", "--args"]
REJECT_PROJECT = {  # what an IDE answers that does not have the project open
    "isError": True,
    "content": [{"type": "text", "text": "`projectPath` doesn't correspond to any open project."}],
}


def recent_config(root, name, projects=(), raw=""):
    """Create <root>/<name>/options/recentProjects.xml listing ``projects``.

    ``projects`` are ``(path, activation timestamp)`` pairs, the timestamp in
    milliseconds or None for an entry that records none. ``raw`` goes inside the list
    verbatim, for entries this does not spell out. Returns the IDE's configuration
    directory, as ide_config() does.
    """
    options_dir = Path(root) / name / "options"
    options_dir.mkdir(parents=True, exist_ok=True)
    entries = "".join(
        f"<entry key={quoteattr(str(path))}>\n<value>\n"
        '<RecentProjectMetaInfo frameTitle="x" opened="true">\n'
        + ("" if stamp is None else f'<option name="activationTimestamp" value="{stamp}" />\n')
        + "</RecentProjectMetaInfo>\n</value>\n</entry>\n"
        for path, stamp in projects
    )
    (options_dir / "recentProjects.xml").write_text(
        "<application>\n  <component name=\"RecentProjectsManager\">\n"
        '    <option name="additionalInfo">\n      <map>\n'
        + entries + raw
        + "      </map>\n    </option>\n  </component>\n</application>\n",
        encoding="utf-8",
    )
    return options_dir.parent


def open_settings(root, tmp, **changes):
    """Settings that let the router start IDEs, with every file it writes inside ``tmp``.

    ``root`` is the IDEs' configuration directory and ``tmp`` holds the config file,
    the caches and the project directories. ``changes`` replace the defaults given
    here: GoLand may be started, port discovery is on, and the project counts as
    ready as soon as the IDE has it open.
    """
    settings = {
        "autoOpen": True,
        "openCommands": {"GoLand": OPEN_COMMAND},
        "autoDiscoverPorts": True,
        "jetbrainsConfigDir": str(root),
        "openTimeout": 3,
        "openSettleSeconds": 0,
        **changes,
    }
    return settings_from(cache_config(tmp, **settings), **NO_ENV)


@contextmanager
def open_timing(**values):
    """Change the router's timing constants for the duration of the block."""
    saved = {name: getattr(router, name) for name in values}
    for name, value in values.items():
        setattr(router, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(router, name, value)


async def finish_background():
    """Let the tasks the router started in the background run to their end."""
    while router._background:
        await asyncio.gather(*list(router._background))


class StartableIde:
    """An IDE that is off until the router starts it, then owns ``project`` on ``port``.

    ``start`` is what the router gets in place of _launch_ide(): it notes what it was
    started with and switches the IDE on, after ``on_start`` has run. ``on_probe`` runs
    once, on the first probe of another port after the start, for an IDE that changes
    while loading. ``loading`` is what the IDE's first probes after the start come
    to, "timeout" or "reject". With ``opens`` off it never does open the project,
    and with ``"stall"`` it answers no probe at all, as a busy IDE does. ``reply`` is
    its answer to the tool the router forwards.
    """

    def __init__(
        self,
        port,
        project,
        tools=(),
        loading=(),
        opens=True,
        on_start=None,
        on_probe=None,
        reply=None,
    ):
        self.port = port
        self.project = project  # the project root, a resolved path
        self.tools = list(tools)
        self.loading = list(loading)
        self.opens = opens
        self.on_start = on_start
        self.on_probe = on_probe
        self.running = False
        self.launches = []  # (IDE, project root) it was started with
        self.requests = []  # (URL, JSON-RPC request) it was sent
        self.reply = reply if reply is not None else {"content": [{"type": "text", "text": "ok"}]}

    def start(self, product, project_root):
        self.launches.append((product, project_root))
        if self.on_start is not None:
            self.on_start()
        self.running = True

    async def post(self, target_url, **kw):
        rpc = kw["json"]
        self.requests.append((target_url, rpc))
        if not (self.running and target_url == f"http://127.0.0.1:{self.port}/stream"):
            if self.running and self.on_probe is not None and rpc["method"] == "tools/call":
                self.on_probe()
                self.on_probe = None
            raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))
        if rpc["method"] == "initialize":
            return make_json_resp({}, url=target_url)
        if rpc["method"] == "notifications/initialized":
            return make_notif_resp(url=target_url)
        if rpc["method"] == "tools/list":
            return make_json_resp({"tools": self.tools}, url=target_url)
        assert rpc["method"] == "tools/call", rpc
        if rpc["params"]["name"] == "get_repositories":
            if self.opens == "stall":
                raise httpx.ReadTimeout("frozen", request=httpx.Request("POST", target_url))
            if self.loading:
                if self.loading.pop(0) == "timeout":
                    raise httpx.ReadTimeout("still loading", request=httpx.Request("POST", target_url))
                return make_json_resp(REJECT_PROJECT, url=target_url)
            # Like a real IDE, the project and anything inside it are accepted.
            asked = Path(rpc["params"]["arguments"].get("projectPath", self.project))
            if not self.opens or not asked.is_relative_to(self.project):
                return make_json_resp(REJECT_PROJECT, url=target_url)
            return make_json_resp(MATCH_OK, url=target_url)
        return make_json_resp(self.reply, url=target_url)


@contextmanager
def started_ide(ide):
    """Send the router's requests to ``ide``, and give it ``ide.start`` for _launch_ide."""
    reset()
    mock = AsyncMock()
    mock.post.side_effect = ide.post
    router._http = mock
    with patch.object(router, "_launch_ide", ide.start):
        yield ide
    reset()


def service_project(tmp):
    """A project directory with a package inside it, under ``tmp``.

    The path is resolved, because the router resolves what it is given and what the
    IDEs recorded, and macOS keeps its temporary directories behind a symlink.
    """
    projects = Path(tmp).resolve() / "projects"
    (projects / "svc" / "pkg").mkdir(parents=True)
    return projects / "svc"


# ── T58: autoOpen settings are validated, and the environment still wins ──────
def t58_open_settings():
    print("T58: autoOpen settings are validated, and the environment still wins over the file")
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config.json"
        commands = {"GoLand": [*OPEN_COMMAND, "{project}"], "PyCharm": ["/path/to/pycharm.sh"]}
        projects = {_fake_path("svc"): "PyCharm", str(Path(tmp).resolve()): "GoLand"}
        write_config(config, {
            "autoOpen": True,
            "openCommands": commands,
            "ideForProject": projects,
            "openTimeout": 30,
            "openSettleSeconds": 0,  # off: no wait once the IDE has the project
            "toolsCachePath": str(Path(tmp) / "tools.json"),
        })
        with settings_from(config, **NO_ENV) as problems:
            assert problems == [], problems
            assert router._AUTO_OPEN is True
            assert router._OPEN_COMMANDS == {
                "GoLand": (*OPEN_COMMAND, "{project}"),
                "PyCharm": ("/path/to/pycharm.sh",),
            }
            assert router._IDE_FOR_PROJECT == projects
            assert router._OPEN_TIMEOUT_SECONDS == 30.0
            assert router._OPEN_SETTLE_SECONDS is None
            assert router._TOOLS_CACHE_PATH == Path(tmp) / "tools.json"
            print(f"  {P} the file gives the commands, the IDE per project, and the timings")

        env = NO_ENV | {
            "JBMCP_AUTO_OPEN": "on",
            "JBMCP_OPEN_TIMEOUT": "12.5",
            "JBMCP_OPEN_SETTLE_SECONDS": "none",
            "JBMCP_TOOLS_CACHE": str(Path(tmp) / "elsewhere.json"),
        }
        with settings_from(config, **env):
            assert router._AUTO_OPEN is True
            assert router._OPEN_TIMEOUT_SECONDS == 12.5
            assert router._OPEN_SETTLE_SECONDS is None
            assert router._TOOLS_CACHE_PATH == Path(tmp) / "elsewhere.json"
            assert router._OPEN_COMMANDS and router._IDE_FOR_PROJECT, "the file still gives these"
            print(f"  {P} JBMCP_AUTO_OPEN, JBMCP_OPEN_TIMEOUT, JBMCP_OPEN_SETTLE_SECONDS and")
            print(f"  {P}   JBMCP_TOOLS_CACHE win over the file")

        # It is a real switch: the false spellings turn it off where the file has it on.
        for off in ("0", "false", "NO", " Off "):
            with settings_from(config, **(NO_ENV | {"JBMCP_AUTO_OPEN": off})):
                assert router._AUTO_OPEN is False, off
                assert router._OPEN_COMMANDS, "the rest of the file still applies"
        print(f"  {P} JBMCP_AUTO_OPEN=0, false, no or off turns it off although the file has it on")

        # An invalid value is reported and ignored, and costs only its own setting.
        for bad, expected in (
            ({"openCommands": ["open"]}, "'openCommands' must be an object"),
            ({"openCommands": {"Goland": ["open"]}}, "unknown IDE 'Goland'"),
            ({"openCommands": {"GoLand": "open"}}, "'openCommands'['GoLand']"),
            ({"openCommands": {"GoLand": []}}, "'openCommands'['GoLand']"),
            ({"openCommands": {"GoLand": ["open", 7]}}, "'openCommands'['GoLand']"),
            ({"ideForProject": ["GoLand"]}, "'ideForProject' must be an object"),
            ({"ideForProject": {"": "GoLand"}}, "'ideForProject'['']"),
            ({"ideForProject": {_fake_path("svc"): "Goland"}}, "must name a known IDE"),
            ({"autoOpen": "yes"}, "'autoOpen'"),
            ({"openTimeout": 0}, "'openTimeout'"),
            ({"openSettleSeconds": "3"}, "'openSettleSeconds'"),
            ({"toolsCachePath": None}, "'toolsCachePath'"),
        ):
            write_config(config, bad)
            with settings_from(config, **NO_ENV) as problems:
                assert len(problems) == 1 and expected in problems[0], (bad, problems)
                assert router._OPEN_COMMANDS == {} and router._IDE_FOR_PROJECT == {}, bad
                assert router._AUTO_OPEN is False and router._OPEN_TIMEOUT_SECONDS == 150.0, bad
        print(f"  {P} an unknown IDE, or a malformed command or mapping, is reported, not fatal")

        # An invalid environment variable still stops the router.
        for name, value in (
            ("JBMCP_OPEN_TIMEOUT", "soon"),
            ("JBMCP_OPEN_SETTLE_SECONDS", "later"),
            ("JBMCP_AUTO_OPEN", "maybe"),
        ):
            try:
                with settings_from(_NO_CONFIG, **(NO_ENV | {name: value})):
                    raise AssertionError(f"{name}={value!r} must stop the router")
            except ValueError as exc:
                assert name in str(exc), exc
        print(f"  {P} JBMCP_OPEN_TIMEOUT=soon, JBMCP_OPEN_SETTLE_SECONDS=later and")
        print(f"  {P}   JBMCP_AUTO_OPEN=maybe still raise\n")


# ── T59: recent projects are read from the IDEs' configuration ───────────────
def t59_recent_projects_are_read_from_the_ide_configs():
    print("T59: recent projects are read from the IDEs' configuration")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        projects = Path(tmp).resolve() / "projects"
        one = home / "work" / "one"
        unstamped = home / "work" / "unstamped"
        two = projects / "two"
        for directory in (one, unstamped, two):
            directory.mkdir(parents=True)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [
            ("$USER_HOME$/work/one", 500),
            (two, 700),  # outside the home directory: recorded as the plain path it is
            (projects / "gone", 900),  # no longer on disk
            ("$USER_HOME$/work/unstamped", None),
        ], raw=(
            # The IDE's own entry, and a project hidden from its welcome screen.
            '<entry key="$APPLICATION_CONFIG_DIR$/light-edit"><value>'
            '<RecentProjectMetaInfo><option name="activationTimestamp" value="950" />'
            "</RecentProjectMetaInfo></value></entry>"
            f"<entry key={quoteattr(str(one))}><value>"
            '<RecentProjectMetaInfo hidden="true">'
            '<option name="activationTimestamp" value="990" />'
            "</RecentProjectMetaInfo></value></entry>"
        ))
        recent_config(root, "GoLand2025.1", [("$USER_HOME$/work/one", 800)])
        recent_config(root, "WebStorm2026.3", [("$USER_HOME$/work/one", 100)])
        ide_config(root, "IntelliJIdea2026.3", enableMcpServer="true")  # no recent projects at all
        (root / "Rider2026.3" / "options").mkdir(parents=True)
        (root / "Rider2026.3" / "options" / "recentProjects.xml").write_text(
            "<application>", encoding="utf-8"
        )  # damaged

        with settings_with_discovery(root), patch.object(router.Path, "home", return_value=home):
            found = sorted((r.product, r.path, r.activated) for r in router._recent_projects())
            # The rule for a key, on its own: a key that is no project gives None, not a
            # path that happens to be missing.
            expand = router._expand_recent_project_path
            assert expand("$USER_HOME$/work/one") == home / "work" / "one"
            assert expand(str(projects)) == projects
            assert expand("$APPLICATION_CONFIG_DIR$/light-edit") is None
            assert expand("$PROJECT_DIR$/modules/core") is None
            # A key can be written with backslashes: they separate, but none of them leads.
            windows_key = r"$USER_HOME$\work\one"
            expected = (home / "work" / "one") if sys.platform == "win32" else home / "work\\one"
            assert expand(windows_key) == expected, expand(windows_key)
        assert found == sorted([
            ("GoLand", one.resolve(), 800),  # the newer stamp of its two versions
            ("GoLand", two.resolve(), 700),
            ("GoLand", unstamped.resolve(), 0),
            ("WebStorm", one.resolve(), 100),
        ]), found
        print(f"  {P} $USER_HOME$ is expanded; other macros, hidden entries and vanished")
        print(f"  {P}   projects are left out; a damaged file costs only its own entries")
        print(f"  {P} every version of every IDE counts, as do a project outside the home")
        print(f"  {P}   directory and one without a timestamp\n")


# ── T60: a path inside a project is taken to the project ─────────────────────
def t60_project_root_is_found_for_a_path_inside_it():
    print("T60: a path inside a project is taken to the project, by its deepest recorded root")
    with tempfile.TemporaryDirectory() as tmp:
        projects = Path(tmp).resolve() / "projects"
        svc = projects / "svc"
        inner = svc / "pkg" / "inner"
        inner.mkdir(parents=True)
        (projects / "other").mkdir()
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        recent_config(root, "IntelliJIdea2026.3", [(svc, 20), (projects, 30)])  # the folder above too
        recent_config(root, "WebStorm2026.3", [(projects / "other", 40)])

        with settings_with_discovery(root):
            for path in (svc, svc / "pkg", inner):
                found = router._recent_projects_for(path)
                assert [(r.product, r.path) for r in found] == [
                    ("GoLand", svc), ("IntelliJIdea", svc)
                ], (path, found)
            print(f"  {P} the project and every path inside it give its root and the IDEs that")
            print(f"  {P}   opened it; a root above it that also contains it does not")

            found = router._recent_projects_for(projects)  # a project other projects sit in
            assert [(r.product, r.path) for r in found] == [("IntelliJIdea", projects)], found
            assert router._recent_projects_for(Path(tmp).resolve()) == []  # above every root
            found = router._recent_projects_for(projects / "other" / "pkg" / "x")  # not on disk
            assert [(r.product, r.path) for r in found] == [("WebStorm", projects / "other")], found
            print(f"  {P} whichever recorded root contains the path and lies deepest is the project")

            assert router._recent_projects_for(Path(tmp).resolve() / "elsewhere") == []
            print(f"  {P} a path in no recorded project is nobody's\n")


# ── T61: the IDE to open a project with is chosen ────────────────────────────
async def t61_ide_to_open_with_is_chosen():
    print("T61: the IDE to open a project with: configured, else running, else most recently used")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / "config"
        svc = Path(tmp).resolve() / "svc"
        svc.mkdir()
        goland = router._RecentProject(svc, "GoLand", 100)
        webstorm = router._RecentProject(svc, "WebStorm", 200)

        def answering(*products):
            """A stand-in for _ide_reachable on which exactly ``products`` answer."""
            async def reachable(product):
                return product in products
            return AsyncMock(side_effect=reachable)

        config = cache_config(tmp, jetbrainsConfigDir=str(root))
        with settings_from(config, **NO_ENV):
            with patch.object(router, "_ide_reachable", answering()) as probe:
                assert await router._choose_ide([webstorm], svc) == "WebStorm"
                assert not probe.called, "one candidate: nothing is asked"
                assert await router._choose_ide([goland, webstorm], svc) == "WebStorm"
                print(f"  {P} neither running: the IDE that used the project most recently")
            with patch.object(router, "_ide_reachable", answering("GoLand")):
                assert await router._choose_ide([goland, webstorm], svc) == "GoLand"
                print(f"  {P} one running: it is chosen over the IDE that used the project later")
            with patch.object(router, "_ide_reachable", answering("GoLand", "WebStorm")):
                assert await router._choose_ide([goland, webstorm], svc) == "WebStorm"
                print(f"  {P} both running: the IDE that used the project most recently")

            # For real: an IDE is running when its MCP server answers a handshake.
            ide_config(root, "GoLand2026.3", enableMcpServer="true")
            with started_ide(StartableIde(64422, svc)) as ide:
                assert await router._ide_reachable("GoLand") is False
                ide.running = True
                assert await router._ide_reachable("GoLand") is True
            print(f"  {P} running means: the IDE's MCP server answers on one of its ports")

        config = cache_config(tmp, jetbrainsConfigDir=str(root), ideForProject={str(svc): "PyCharm"})
        with settings_from(config, **NO_ENV), patch.object(router, "_ide_reachable", answering()) as probe:
            assert await router._choose_ide([goland, webstorm], svc) == "PyCharm"
            assert not probe.called, "ideForProject decides without asking any IDE"
            print(f"  {P} ideForProject names the IDE for the project\n")


# ── T62: a closed project is opened by starting the IDE that opened it before ─
async def t62_closed_project_is_opened_by_starting_its_ide():
    print("T62: a project an IDE opened before is opened again by starting that IDE")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        url = "http://127.0.0.1:64422/stream"  # GoLand's port; the only one discovery finds to probe
        ide = StartableIde(64422, svc, tools=IDE_TOOLS, reply={
            "content": [{"type": "text", "text": '{"ok":true}'}],  # JSON, as many IDE tools answer
            "structuredContent": {"roots": []},
        })
        inside = svc / "pkg"

        with open_settings(root, tmp) as problems, started_ide(ide):
            assert problems == [], problems
            result = await router.handle_call_tool("get_file_text_by_path", {"projectPath": str(inside)})
            await finish_background()

            assert ide.launches == [("GoLand", svc)], ide.launches
            print(f"  {P} GoLand was started once, with the project root and not the directory asked for")
            assert isinstance(result, types.CallToolResult)
            assert result.isError is False and len(result.content) == 2, result
            assert result.content[0].text == '{"ok":true}' and result.structuredContent == {"roots": []}
            assert "GoLand" in result.content[1].text and "indexing" in result.content[1].text, result
            print(f"  {P} the IDE's blocks and structuredContent came through as they were")
            print(f"  {P}   with a note of its own appended: just opened, may still be indexing")
            forwarded = [
                rpc["params"]["arguments"] for _, rpc in ide.requests
                if rpc["method"] == "tools/call" and rpc["params"]["name"] == "get_file_text_by_path"
            ]
            assert [args["projectPath"] for args in forwarded] == [str(inside)], forwarded
            assert {target for target, _ in ide.requests} == {url}, "only the IDE's own port was asked"
            assert router._route_cache[router._norm(str(inside))] == url
            assert read_cache(Path(tmp) / "cache.json") == {router._norm(str(inside)): url}
            print(f"  {P} the call went on to the IDE with the path asked for; the route is kept")

            # The next call finds the route; nothing is started again and nothing is noted.
            result = await router.handle_call_tool("get_file_text_by_path", {"projectPath": str(inside)})
            assert result.isError is False and len(result.content) == 1, result
            assert ide.launches == [("GoLand", svc)]
            assert router._opening == {}, "the opening is forgotten once it is over"
            print(f"  {P} the next call is routed by the cache, with no second start and no note")

        # The default port range does not reach GoLand. A project GoLand has open is
        # still routed to, and that is no reason to start it.
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp, autoDiscoverPorts=False), started_ide(ide):
            ide.running = True
            result = await router.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)})
            assert ide.launches == [] and len(result.content) == 1, (ide.launches, result)
            assert router._route_cache[router._norm(str(svc))] == url
            asked = {target for target, _ in ide.requests}
            assert "http://127.0.0.1:64342/stream" in asked, "the default range was scanned first"
            print(f"  {P} an IDE that has the project open on a port the range misses: routed, not started\n")


# ── T63: the wait is not ended by a still-loading IDE ────────────────────────
async def t63_opening_waits_out_a_still_loading_ide():
    print("T63: the wait for a started IDE is not ended by its timeouts or its rejections")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        # While it loads, the IDE first stalls, then says it has not got the project.
        loading = ["timeout", "reject", "timeout", "reject"]
        ide = StartableIde(64422, svc, tools=IDE_TOOLS, loading=loading)
        with open_settings(root, tmp, openSettleSeconds=0.2), started_ide(ide), open_timing(
            _OPEN_POLL_SECONDS=0.01
        ):
            started = time.monotonic()
            assert await router._resolve_route(str(svc)) == ("http://127.0.0.1:64422/stream", "GoLand")
            assert ide.launches == [("GoLand", svc)], "one start, however many probes went badly"
            assert time.monotonic() - started >= 0.2, "the settle time comes before the route is given"
            print(f"  {P} two timeouts and two rejections later the project is routed; one start")
            print(f"  {P}   and openSettleSeconds were waited after the IDE had the project\n")


# ── T64: a started IDE that lands on another port is still found ─────────────
async def t64_opening_follows_the_ide_to_a_moved_port():
    print("T64: a started IDE that lands on another port is still found")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])

        def moves_away():
            # Finding its default port taken, the IDE took another and wrote it down.
            ide_config(root, "GoLand2026.3", enableMcpServer="true", mcpServerPort="64500")

        ide = StartableIde(64500, svc, tools=IDE_TOOLS, on_probe=moves_away)
        with open_settings(root, tmp), started_ide(ide), open_timing(
            _OPEN_POLL_SECONDS=0.01, _OPEN_PORT_REREAD_SECONDS=0.01
        ):
            assert router._ports_of_ide("GoLand") == [64422]
            assert await router._resolve_route(str(svc)) == ("http://127.0.0.1:64500/stream", "GoLand")
            assert ide.launches == [("GoLand", svc)]
            assert router._ports_of_ide("GoLand") == [64422, 64500]
            print(f"  {P} the IDE's settings are read again while waiting: it was found on 64500\n")


# ── T65: an IDE that does not open the project is reported, and started once ─
async def t65_opening_that_does_not_happen_is_reported_once():
    print("T65: an IDE that does not open the project is reported, and started only once")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS, opens=False)
        with open_settings(root, tmp, openTimeout=0.3), started_ide(ide), open_timing(
            _OPEN_POLL_SECONDS=0.01
        ):
            results = await asyncio.gather(
                router.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)}),
                router.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc / "pkg")}),
                return_exceptions=True,
            )
            await asyncio.sleep(0)
            assert all(isinstance(result, router.IdeOpenError) for result in results), results
            for error in results:
                message = str(error)
                assert "GoLand" in message and str(svc) in message, message
                assert "0.3s" in message and "dialog" in message, message
            print(f"  {P} both callers get the error: which IDE, which project, how long, what to look at")
            assert ide.launches == [("GoLand", svc)], "concurrent callers share one opening"
            assert router._opening == {} and not router._route_cache
            print(f"  {P} started once for two concurrent calls; nothing is routed or kept")

            # Once the IDE that was started has the project, a retry is routed to it.
            ide.opens = True
            result = await router.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)})
            assert result.isError is False and len(result.content) == 1, result
            assert ide.launches == [("GoLand", svc)], "the IDE that is running is used, not started again"
            assert router._route_cache[router._norm(str(svc))] == "http://127.0.0.1:64422/stream"
            print(f"  {P} once that IDE has the project, a retry is routed to it, with no second start\n")


# ── T66: with autoOpen off nothing is started, and the error names the IDE ────
async def t66_closed_project_is_not_opened_unless_asked():
    print("T66: with autoOpen off nothing is started, and the error says which IDE opened it")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        recent_config(root, "WebStorm2026.3", [(svc, 20)])
        with open_settings(root, tmp, autoOpen=False), started_ide(StartableIde(64422, svc)) as ide:
            try:
                await router._route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "No JetBrains IDE found" in message, message
            assert "last opened in WebStorm" in message, message
            assert ide.launches == []
            print(f"  {P} the usual error, plus the IDE that used the project most recently")
            print(f"  {P} nothing was started")

        # An IDE that is merely busy is not taken for a closed project either.
        stalled = StartableIde(64422, svc, opens="stall")
        with open_settings(root, tmp, probeBudget=0.2), started_ide(stalled):
            stalled.running = True
            try:
                await router._route(str(svc))
                raise AssertionError("should have raised IdeBusyError")
            except router.IdeBusyError as error:
                message = str(error)
            assert "kept timing out or failing" in message, message
            assert stalled.launches == []
            print(f"  {P} an IDE that keeps timing out is not taken for a closed project:")
            print(f"  {P}   the busy error as before, and nothing was started")

        # The same when discovery never came near the busy IDE. With the default port
        # range its port is not among the candidates, so only the check made before
        # starting an IDE can tell that it is busy; WebStorm used the project last.
        stalled = StartableIde(64542, svc, opens="stall")
        commands = {"GoLand": OPEN_COMMAND, "WebStorm": OPEN_COMMAND}
        with open_settings(
            root, tmp, autoDiscoverPorts=False, probeBudget=0.2, openCommands=commands
        ), started_ide(stalled):
            stalled.running = True
            try:
                await router._route(str(svc))
                raise AssertionError("should have raised IdeBusyError")
            except router.IdeBusyError as error:
                message = str(error)
            assert "WebStorm was not started" in message, message
            assert ":64542/stream" in message, message
            assert stalled.launches == [], "a busy IDE may have the project open"
            assert not router._route_cache, "nothing was routed"
            print(f"  {P} a busy IDE on a port outside the scanned range is not started either")

        # An overloaded IDE goes from stalling to dropping connections, or drops them
        # from the first probe on. It is the same busy IDE, and one that may well have
        # the project open: taken for a closed one, it would be started again by every
        # call made to it.
        def stalls_then_drops(ide, stalls, then):
            """``ide``'s post: each probe of its own port stalled ``stalls`` times, then ``then``."""
            left = [stalls]
            real_post = ide.post
            own_url = f"http://127.0.0.1:{ide.port}/stream"

            async def post(target_url, **kw):
                rpc = kw["json"]
                if (
                    target_url == own_url
                    and rpc["method"] == "tools/call"
                    and rpc["params"].get("name") == "get_repositories"
                ):
                    request = httpx.Request("POST", target_url)
                    if left[0] > 0:
                        left[0] -= 1
                        raise httpx.ReadTimeout("frozen", request=request)
                    if then == "cut":  # accepted, then closed without a word
                        raise httpx.RemoteProtocolError("cut", request=request)
                    raise httpx.ConnectError("refused", request=request)
                return await real_post(target_url, **kw)

            return post

        ways = (  # (stalls first, how it goes on, how to say it)
            (2, "refused", "stalls and then drops connections"),
            (0, "cut", "cuts connections from the first probe on"),
        )

        def probes_made():
            calls = router._http.post.call_args_list
            return [
                c for c in calls
                if c.kwargs["json"].get("params", {}).get("name") == "get_repositories"
            ]

        overloaded = StartableIde(64422, svc)
        with (
            open_settings(root, tmp, probeBudget=0.3),
            started_ide(overloaded),
            open_timing(_PROBE_RETRY_SECONDS=0.01),  # the timeouts come at once: fit many in
        ):
            overloaded.running = True  # it has the project open all along
            for stalls, then, what in ways:
                router._http.post.side_effect = stalls_then_drops(overloaded, stalls, then)
                try:
                    await router._route(str(svc))
                    raise AssertionError("should have raised IdeBusyError")
                except router.IdeBusyError as error:
                    message = str(error)
                assert ":64422/stream" in message, (what, message)
                assert "kept timing out or failing" in message, (what, message)
                assert overloaded.launches == [], (what, "an overloaded IDE has the project open")
                assert not router._route_cache, (what, "nothing was routed")
                print(f"  {P} an IDE that {what}: not started either ({len(probes_made())} probes)")
            # Probing went on past the first dropped connection, not back to the first.
            assert len(probes_made()) >= 4, f"probing stopped at the dropped connections: {len(probes_made())}"

        # The same when only the check made before starting an IDE can tell.
        overloaded = StartableIde(64542, svc)
        commands = {"GoLand": OPEN_COMMAND, "WebStorm": OPEN_COMMAND}
        with (
            open_settings(root, tmp, autoDiscoverPorts=False, probeBudget=0.3, openCommands=commands),
            started_ide(overloaded),
        ):
            overloaded.running = True
            for stalls, then, what in ways:
                router._http.post.side_effect = stalls_then_drops(overloaded, stalls, then)
                try:
                    await router._route(str(svc))
                    raise AssertionError("should have raised IdeBusyError")
                except router.IdeBusyError as error:
                    message = str(error)
                assert "WebStorm was not started" in message, (what, message)
                assert ":64542/stream" in message, (what, message)
                assert overloaded.launches == [], what
                print(f"  {P} an IDE that {what}: the same on a port outside the scanned range")
        print()


# ── T67: a project no IDE has opened is not opened ───────────────────────────
async def t67_project_no_ide_knows_is_not_opened():
    print("T67: a project no IDE has opened gets the plain error, and nothing is started")
    with tempfile.TemporaryDirectory() as tmp:
        fresh = service_project(tmp).parent / "fresh"
        fresh.mkdir()
        lapsed = fresh.parent / "lapsed"  # opened before, but hidden from the welcome screen
        lapsed.mkdir()
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [], raw=(
            f"<entry key={quoteattr(str(lapsed))}><value>"
            '<RecentProjectMetaInfo hidden="true">'
            '<option name="activationTimestamp" value="10" />'
            "</RecentProjectMetaInfo></value></entry>"
        ))
        with open_settings(root, tmp), started_ide(StartableIde(64422, fresh)) as ide:
            for path in (fresh, lapsed, fresh / "nope"):
                try:
                    await router._route(str(path))
                    raise AssertionError(f"should have raised RuntimeError for {path}")
                except RuntimeError as error:
                    message = str(error)
                assert "No JetBrains IDE found" in message, message
                assert "recent project lists" not in message, message
            assert ide.launches == []
            print(f"  {P} a never-opened project, a hidden entry and a path that does not exist:")
            print(f"  {P}   the error as it has always been, and nothing was started\n")


# ── T68: when the IDE is not started, the error says why ─────────────────────
async def t68_why_nothing_was_started_is_spelled_out():
    print("T68: when the IDE is not started, the error says why")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc)

        with open_settings(root, tmp, openCommands={}), started_ide(ide):
            try:
                await router._route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "GoLand" in message and "openCommands has no command for it" in message, message
            assert "ideForProject" in message, message
            assert ide.launches == []
            print(f"  {P} no command for the IDE: said so, with the two ways to give it one")

        ide_config(root, "GoLand2026.3", enableMcpServer="false")
        with open_settings(root, tmp), started_ide(ide):
            try:
                await router._route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "GoLand" in message and "MCP server is switched off" in message, message
            assert ide.launches == []
            print(f"  {P} the IDE's MCP server switched off: said so, and it was not started for nothing")

        # ideForProject sends the project to another IDE, which needs its own command.
        pycharm = StartableIde(64462, svc, tools=IDE_TOOLS)
        ide_config(root, "GoLand2026.3", enableMcpServer="true")
        with open_settings(root, tmp, ideForProject={str(svc): "PyCharm"}), started_ide(pycharm):
            try:
                await router._resolve_route(str(svc))
                raise AssertionError("should have raised RuntimeError")
            except RuntimeError as error:
                message = str(error)
            assert "PyCharm" in message and "openCommands has no command for it" in message, message
            assert pycharm.launches == []
            print(f"  {P} an IDE named by ideForProject is held to the same rule")

        commands = {"GoLand": OPEN_COMMAND, "PyCharm": ["/path/to/pycharm.sh", "{project}", "--flag"]}
        with open_settings(root, tmp, ideForProject={str(svc): "PyCharm"}, openCommands=commands):
            with started_ide(pycharm):
                assert await router._resolve_route(str(svc)) == (
                    "http://127.0.0.1:64462/stream", "PyCharm"
                )
                assert pycharm.launches == [("PyCharm", svc)]
                print(f"  {P} with a command, that IDE is the one started\n")


# ── T69: with no IDE running, the last tool list stands in ───────────────────
async def t69_tool_list_survives_no_ide_running():
    print("T69: with no IDE running, the last tool list stands in")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        timed = {  # its timeout is in milliseconds, which the router is to remember
            "name": "execute_run_configuration",
            "inputSchema": {
                "type": "object",
                "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
            },
        }
        listed = [*IDE_TOOLS, timed]
        expected = ["get_file_text_by_path", "get_repositories", "execute_run_configuration"]
        config = cache_config(tmp, denyTools=["execute_tool"])

        async def refused(target_url, **kw):
            raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

        def nothing_answers():
            mock = AsyncMock()
            mock.post.side_effect = refused
            router._http = mock

        async def listing():
            return [tool.name for tool in await router.handle_list_tools()]

        with settings_from(config, **NO_ENV):
            with stub_ide(listed):
                assert await listing() == expected
            kept = json.loads(tools_file.read_text(encoding="utf-8"))["tools"]
            assert [tool["name"] for tool in kept] == [tool["name"] for tool in listed], kept
            print(f"  {P} a listing keeps the complete union, not only what denyTools lets through")

            # Keeping the list waits for the file's lock away from the event loop.
            held = threading.Event()

            def hold_the_lock():
                with router._exclusive_lock(router._lock_path_for(tools_file)):
                    held.set()
                    time.sleep(0.5)

            gaps = []  # time between two turns of a task that only sleeps

            async def heartbeat():
                last = time.monotonic()
                while True:
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now

            with stub_ide(listed):
                holder = threading.Thread(target=hold_the_lock)
                holder.start()
                beat = asyncio.ensure_future(heartbeat())
                try:
                    await asyncio.to_thread(held.wait, 10)
                    started = time.monotonic()
                    assert await listing() == expected
                    waited = time.monotonic() - started
                finally:
                    beat.cancel()
                    holder.join(timeout=10)
            assert waited > 0.3, f"keeping the list should have waited for the lock, took {waited:.2f}s"
            assert len(gaps) > 20, f"the heartbeat barely ran: {len(gaps)} beats in {waited:.2f}s"
            assert max(gaps) < waited / 2, (
                f"the event loop stood still for {max(gaps):.2f}s while the lock was held"
            )
            print(f"  {P} while another process holds the lock, the router keeps serving ({len(gaps)} beats)")

            # No IDE answers: none is running yet, or one is being started.
            nothing_answers()
            reset()  # as a router that has just started knows no tool's timeout semantics
            assert await listing() == expected
            read_timeout = router._resolve_tool_read_timeout("execute_run_configuration", {"timeout": 1000})
            assert read_timeout == 6.0, read_timeout  # the second, plus the grace
            assert tools_file.exists(), "a listing with nothing to go on does not throw the list away"
            print(f"  {P} the kept list is returned, less execute_tool; timeouts are taken from it")

        # A tool denied since the list was kept is left out the same way.
        write_config(config, {
            "cachePath": str(Path(tmp) / "cache.json"),
            "toolsCachePath": str(tools_file),
            "denyTools": ["execute_tool", "get_repositories", "execute_run_configuration"],
        })
        with settings_from(config, **NO_ENV):
            nothing_answers()
            assert await listing() == ["get_file_text_by_path"]
            print(f"  {P} a tool denied after the list was kept is left out as well")

        # Nothing usable to fall back on: the error there has always been.
        with settings_from(config, **NO_ENV):
            nothing_answers()
            tools_file.unlink()
            for gone in (
                None,
                "{not json",
                '[{"name": "fine", "inputSchema": {"type": "object"}}]',  # no object around it
                '{"tools": "none"}',
                '{"tools": []}',
            ):
                if gone is not None:
                    tools_file.write_text(gone, encoding="utf-8")
                try:
                    await listing()
                    raise AssertionError(f"should have raised RuntimeError for {gone!r}")
                except RuntimeError as error:
                    message = str(error)
                assert message.startswith("No JetBrains IDE found."), message
                assert "Start an IDE with MCP server enabled." in message, message
            print(f"  {P} with no kept list, or a damaged or empty one: the usual error")

            # A tool needs a name and a schema; each of the other entries lacks one or is no tool at all.
            tools_file.write_text(
                '{"tools": [7, {"name": "ok"}, {"name": ["x"]}, '
                '{"name": "fine", "inputSchema": {"type": "object"}}]}',
                encoding="utf-8",
            )
            assert await listing() == ["fine"]
            print(f"  {P} an entry that does not read as a tool costs only itself\n")


# ── T70: the client is told when a started IDE changes the tool list ─────────
class _Session:
    """What the router needs of an MCP session: a record of what it is told."""

    def __init__(self):
        self.told = []

    async def send_tool_list_changed(self):
        self.told.append("tools/list_changed")


@contextmanager
def in_request(session):
    """Make server.request_context answer as it does during a request, with ``session``."""
    with patch.object(
        type(router.server),
        "request_context",
        new_callable=PropertyMock,
        return_value=SimpleNamespace(session=session),
    ):
        yield


async def t70_client_is_told_when_the_tool_list_changes():
    print("T70: the client is told to fetch the tools again when a started IDE changes the list")
    assert router._initialization_options().capabilities.tools.listChanged is True, (
        "the client must be told it may get such notices"
    )
    print(f"  {P} the server declares tools.listChanged when it initialises")
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            with in_request(session):
                result = await router.handle_call_tool("get_file_text_by_path", {"projectPath": str(svc)})
                assert result.isError is False, result
                assert session.told == [], "the result does not wait for the announcement"
                await finish_background()
                assert session.told == ["tools/list_changed"], session.told
                assert router._listed_tools == {tool["name"] for tool in IDE_TOOLS}
                print(f"  {P} after the IDE was started: one tools/list_changed, sent in the background")

                # The client has that list now: there is nothing to tell it.
                await router._announce_tools_if_changed(session)
                assert session.told == ["tools/list_changed"], session.told
                print(f"  {P} a list the client already has is not announced again")

                # The session handed in is the one told, whatever request is current.
                ide.tools = [*IDE_TOOLS, {"name": "get_run_context", "inputSchema": {"type": "object"}}]
                other = _Session()
                with in_request(other):
                    await router._announce_tools_if_changed(session)
                assert session.told == ["tools/list_changed"] * 2, session.told
                assert other.told == [], "the session of another request was told instead"
                print(f"  {P} the session handed in is told, not whichever one the context holds")

            # Outside a request there is no session to tell, so no notice goes out. The
            # list is taken afresh all the same: _open_project_tool() answers by what the
            # router offers now, and a list left as it was would have it answer wrong.
            ide.tools = [*ide.tools, {"name": "get_file_problems", "inputSchema": {"type": "object"}}]
            await router._announce_tools_if_changed(None)
            assert session.told == ["tools/list_changed"] * 2, session.told
            assert router._listed_tools == {tool["name"] for tool in ide.tools}, router._listed_tools
            print(f"  {P} without a session nothing is announced, but the list is taken afresh all the same\n")


# ── T71: the IDE is started by its command, with the project as one argument ─
async def t71_ide_is_started_by_its_command():
    print("T71: the IDE is started by its configured command, with the project as one argument")
    with tempfile.TemporaryDirectory() as tmp:
        svc = Path(tmp).resolve() / "svc"
        svc.mkdir()
        commands = {
            "GoLand": OPEN_COMMAND,
            "PyCharm": ["/path/to/pycharm.sh", "{project}", "--flag"],
        }
        with settings_from(cache_config(tmp, openCommands=commands), **NO_ENV):
            # The project replaces {project} where that stands, and otherwise goes last.
            assert router._launch_command("GoLand", svc) == [*OPEN_COMMAND, str(svc)]
            assert router._launch_command("PyCharm", svc) == ["/path/to/pycharm.sh", str(svc), "--flag"]
            print(f"  {P} the project goes last, or in place of the argument {{project}}")

        # For real, with a Python standing in for the IDE: it exits 0 only if the
        # argument it was given is the project root.
        check = f"import sys; raise SystemExit(0 if sys.argv[1] == {str(svc)!r} else 3)"
        for command in ([sys.executable, "-c", check], [sys.executable, "-c", check, "{project}", "--flag"]):
            with settings_from(cache_config(tmp, openCommands={"GoLand": command}), **NO_ENV):
                router._launch_ide("GoLand", svc)  # exits 0: the argument was the project root
        print(f"  {P} for real: the project root is one argument, last or in place of {{project}}")

        failing = {"GoLand": [sys.executable, "-c", "raise SystemExit(3)"]}
        with settings_from(cache_config(tmp, openCommands=failing), **NO_ENV):
            try:
                router._launch_ide("GoLand", svc)
                raise AssertionError("a launcher that fails must be reported")
            except router.IdeOpenError as error:
                message = str(error)
            assert "GoLand" in message and "status 3" in message, message
            print(f"  {P} a launcher that exits with an error is reported, with its status")

        # A launcher that stays in front of the IDE is not waited for any longer.
        staying = {"GoLand": [sys.executable, "-c", "import time; time.sleep(1)"]}
        with settings_from(cache_config(tmp, openCommands=staying), **NO_ENV), open_timing(
            _LAUNCH_EXIT_SECONDS=0.2
        ):
            started = time.monotonic()
            router._launch_ide("GoLand", svc)
            assert time.monotonic() - started < 0.8, "the wait for the launcher outlived its use"
            print(f"  {P} one that keeps running is left to it after a moment")

        # One that cannot be run at all is an opening error, before any waiting starts.
        missing = {"GoLand": ["/no/such/launcher-{project}"]}
        with settings_from(cache_config(tmp, openCommands=missing), **NO_ENV):
            with patch.object(router, "_wait_for_project", AsyncMock()) as wait:
                try:
                    await router._start_and_wait("GoLand", svc)
                    raise AssertionError("a launcher that cannot run must be reported")
                except router.IdeOpenError as error:
                    message = str(error)
                assert "Starting GoLand" in message and str(svc) in message, message
                wait.assert_not_called()
            print(f"  {P} one that cannot be run: reported at once, with nothing waited for\n")


# ── T72: an IDE that gives no list does not cost the tools of its own ─────────
async def t72_silent_ide_keeps_its_tools():
    print("T72: a list taken without one IDE is not written over the tools that IDE holds")
    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        first = [  # what the IDE on 9961 gives
            {
                "name": "get_repositories",
                "description": "from the first",
                "inputSchema": {"type": "object"},
            },
            *IDE_TOOLS[0:1],
        ]
        own = {
            "name": "convert_java_to_kotlin",
            "description": "its own",
            "inputSchema": {"type": "object"},
            # What a client tells a tool by. Kept with the tool, from the file as from an IDE.
            "title": "Convert Java to Kotlin",
            "annotations": {"readOnlyHint": True, "idempotentHint": True},
            "outputSchema": {"type": "object", "properties": {"converted": {"type": "string"}}},
            # Under the name it has on the wire, which is not that of the field behind it.
            "_meta": {"origin": "test"},
        }
        timed = {  # a timeout in milliseconds, which the router is to remember
            "name": "execute_run_configuration",
            "inputSchema": {
                "type": "object",
                "properties": {"timeout": {"type": "integer", "description": "Timeout in milliseconds"}},
            },
        }
        both = [*first, own, timed]  # what the IDE on 9962 adds to it, so the complete union
        later = [{**first[0], "description": "from the first, later"}, *first[1:]]  # a new definition

        def names(tools):
            return [tool["name"] for tool in tools]

        def kept():
            """The file's list, as name → the tool as it is kept."""
            data = json.loads(tools_file.read_text(encoding="utf-8"))["tools"]
            return {tool["name"]: tool for tool in data}

        def as_sent(tool):
            """What a tool becomes on the wire, fields that are unset left out."""
            return tool.model_dump(mode="json", by_alias=True, exclude_none=True)

        old_start, old_count = router._PORT_START, router._PORT_COUNT
        second = ["answers"]  # what the IDE on 9962 does
        first_gives = ["tools"]  # "tools", "nothing" or "later"

        async def answer(target_url, **kw):
            request = httpx.Request("POST", target_url)
            if target_url.endswith(":9961/stream"):
                tools = {"nothing": [], "later": later}.get(first_gives[0], first)
                return make_json_resp({"tools": tools}, url=target_url)
            if second[0] == "answers":
                return make_json_resp({"tools": both}, url=target_url)
            if second[0] == "timeout":
                raise httpx.ReadTimeout("frozen", request=request)
            if second[0] in ("refused", "gone"):
                raise httpx.ConnectError("refused", request=request)
            if second[0] == "cut":  # it accepted the connection, then closed it without a word
                raise httpx.RemoteProtocolError("cut", request=request)
            if second[0] == "no JSON":  # something else is listening there
                return httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"}, request=request)
            return make_json_resp({}, status=int(second[0]), url=target_url)

        async def listing():
            return [tool.name for tool in await router.handle_list_tools()]

        try:
            with settings_from(cache_config(tmp), **NO_ENV):

                def ask(second_ide):
                    reset()  # as a router that has just started knows no tool's timeout semantics
                    router._PORT_START, router._PORT_COUNT = 9961, 2
                    for port in (9961, 9962):
                        router._session_ids[f"http://127.0.0.1:{port}/stream"] = "s1"
                    second[0] = second_ide
                    mock = AsyncMock()
                    mock.post.side_effect = answer
                    router._http = mock

                # Both answer: together they make up the list, and that is what is kept.
                ask("answers")
                assert await listing() == names(both)
                assert list(kept()) == names(both), kept()
                print(f"  {P} with every IDE answering, the complete union replaces the file")

                # The second is there but gives nothing: it is busy (to the point of
                # cutting the connection), it fails, or something else answers. The
                # first IDE's list has none of its own tools, so writing it over the
                # file would lose them. Meanwhile the first has changed one of its
                # definitions.
                first_gives[0] = "later"
                for how in ("timeout", "cut", "500", "503", "no JSON"):
                    ask(how)
                    tools = await router.handle_list_tools()
                    assert [tool.name for tool in tools] == names(both), how
                    assert tools[0].description == "from the first, later", (how, tools[0])
                    # What was kept from the file counts as much as what an IDE gave:
                    # its definition as a whole, and for the router's read timeout.
                    kept_tool = next(tool for tool in tools if tool.name == "convert_java_to_kotlin")
                    assert as_sent(kept_tool) == own, (how, as_sent(kept_tool))
                    read_timeout = router._resolve_tool_read_timeout("execute_run_configuration", {"timeout": 1000})
                    assert read_timeout == 6.0, (how, read_timeout)  # the second, plus the grace
                    file = kept()
                    assert list(file) == names(both), (how, file)
                    assert file["convert_java_to_kotlin"] == own, (how, file)
                    assert file["get_repositories"]["description"] == "from the first, later", (how, file)
                first_gives[0] = "tools"
                print(f"  {P} an IDE that is there but gives no list: its tools stay, from the file")
                print(f"  {P} whole, annotations and outputSchema included")
                print(f"  {P} the tools an IDE did give are kept as that IDE gave them now")

                # Nothing at all was collected: the file is left alone, as before.
                first_gives[0] = "nothing"
                ask("timeout")
                assert await listing() == names(both)
                assert list(kept()) == names(both), kept()
                first_gives[0] = "tools"
                print(f"  {P} with no tool collected, the file is not touched")

                # Nothing on the port any more, or another IDE's restricted endpoint:
                # the list is not short of anything then, and replaces the file.
                for how in ("refused", "401"):
                    ask(how)
                    assert await listing() == names(first), how
                    assert list(kept()) == names(first), (how, kept())
                print(f"  {P} with no IDE missing, the file is replaced again")

                # Another router process keeps a list while this one waits for the
                # lock: what it kept is read under the lock, and merged with.
                held = threading.Event()

                def other_process():
                    with router._exclusive_lock(router._lock_path_for(tools_file)):
                        held.set()
                        time.sleep(0.3)
                        data = json.loads(tools_file.read_text(encoding="utf-8"))
                        data["tools"].append({"name": "get_run_context", "inputSchema": {"type": "object"}})
                        router._write_json_atomically(tools_file, data)

                ask("timeout")
                holder = threading.Thread(target=other_process)
                holder.start()
                try:
                    await asyncio.to_thread(held.wait, 10)
                    assert await listing() == [*names(first), "get_run_context"], "merged under the lock"
                finally:
                    holder.join(timeout=10)
                assert list(kept()) == [*names(first), "get_run_context"], kept()
                print(f"  {P} what another process kept meanwhile is merged with, under the lock\n")
        finally:
            router._PORT_START, router._PORT_COUNT = old_start, old_count
            reset()


# ── T73: with no list to offer and Auto-Open on, open_project stands in ────────
async def t73_open_project_stands_in():
    print("T73: with no list to offer and Auto-Open on, open_project is the one tool")

    def names(tools):
        return [tool["name"] for tool in tools]

    async def listing():
        return [tool.name for tool in await router.handle_list_tools()]

    def nothing_answers():
        async def refused(target_url, **kw):
            raise httpx.ConnectError("refused", request=httpx.Request("POST", target_url))

        mock = AsyncMock()
        mock.post.side_effect = refused
        router._http = mock

    with tempfile.TemporaryDirectory() as tmp:
        tools_file = Path(tmp) / "tools.json"
        # With Auto-Open off there is no call that could start an IDE, and the error
        # stays the one there has always been (T69). With it on there is such a call,
        # and for a client to make it, it needs a tool: the router offers its own.
        opening = cache_config(tmp, autoOpen=True, openCommands={"GoLand": OPEN_COMMAND})
        with settings_from(opening, **NO_ENV):
            nothing_answers()
            offered = await router.handle_list_tools()
            assert [tool.name for tool in offered] == ["open_project"]
            stand_in = offered[0]
            assert "No IDE is running" in stand_in.description, stand_in.description
            assert set(stand_in.inputSchema["properties"]) == {"projectPath"}
            # It starts an IDE, which is no read, undoes nothing, and is repeatable.
            assert stand_in.annotations.readOnlyHint is False, stand_in.annotations
            assert stand_in.annotations.destructiveHint is False, stand_in.annotations
            assert stand_in.annotations.idempotentHint is True, stand_in.annotations
            response = await router.server.request_handlers[types.ListToolsRequest](
                types.ListToolsRequest(method="tools/list")
            )
            assert [tool.name for tool in response.root.tools] == ["open_project"]
            print(f"  {P} no list kept and no IDE answering: open_project alone, as the SDK gives it out")

            # Once there is a list, kept in the file or given by an IDE, the stand-in
            # is not in it.
            tools_file.write_text(json.dumps({"tools": IDE_TOOLS}), encoding="utf-8")
            assert await listing() == names(IDE_TOOLS)
            assert router._stand_in_listed is False
            tools_file.unlink()
            with stub_ide(IDE_TOOLS):
                assert await listing() == names(IDE_TOOLS)
            print(f"  {P} a kept list, or an IDE that answers, takes its place")

        # denyTools is applied at the one exit every list goes through.
        tools_file.unlink()  # the IDE above kept its list again
        denying = cache_config(
            tmp, autoOpen=True, openCommands={"GoLand": OPEN_COMMAND}, denyTools=["open_project"]
        )
        with settings_from(denying, **NO_ENV):
            nothing_answers()
            assert await listing() == []
            print(f"  {P} denied by name, the stand-in is left out like any other tool")

    # A cold start from nothing: no IDE, no kept list.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            assert await listing() == ["open_project"]
            assert router._stand_in_listed is True, "the stand-in alone is offered, and it is the router's own"
            assert not (Path(tmp) / "tools.json").exists()

            # A project no IDE has opened before gets nothing started, as always.
            with in_request(session):
                try:
                    await router.handle_call_tool("open_project", {"projectPath": str(svc.parent / "nowhere")})
                    raise AssertionError("a project no IDE knows must not be opened")
                except RuntimeError as error:
                    message = str(error)
            assert message.startswith("No JetBrains IDE found for project:"), message
            assert ide.launches == [] and session.told == [], (ide.launches, session.told)
            print(f"  {P} called for a project no IDE opened before: the usual error, nothing started")

            # One call is the whole cold start. The project root is what gets opened,
            # the IDE's tools take the stand-in's place, and the client is told so
            # before the answer returns: the call has no point until it is.
            with in_request(session):
                result = await router.handle_call_tool("open_project", {"projectPath": str(svc / "pkg")})
            assert result.isError is False, result
            text = result.content[0].text
            assert f"The router just had GoLand open {svc}." in text, text
            assert "the client has been told to fetch the list again" in text, text
            assert "may still be indexing" in text, text
            assert ide.launches == [("GoLand", svc)], ide.launches
            assert session.told == ["tools/list_changed"], session.told
            assert router._listed_tools == set(names(IDE_TOOLS)) and router._stand_in_listed is False
            kept = json.loads((Path(tmp) / "tools.json").read_text(encoding="utf-8"))["tools"]
            assert names(kept) == names(IDE_TOOLS), kept
            assert await listing() == names(IDE_TOOLS)
            print(f"  {P} one call starts the IDE with the project root, keeps its tools and tells the client")

            # The tools are back, and with them the name belongs to the IDEs again.
            result = await router.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.isError is False and result.content[0].text == "ok", result
            assert ide.requests[-1][1]["params"]["name"] == "open_project"
            print(f"  {P} once the IDE's tools are in place, the name is the IDE's own again")

            # The more so for a tool of the IDE's own that carries that name, which is
            # where the two meet: the stand-in was listed, the IDE was started for it,
            # and the IDE brings a tool called the same. What was offered tells them
            # apart, not the name, so the name is the IDE's now, and the call with it.
            same_name = {"name": "open_project", "inputSchema": {"type": "object"}}
            ide.tools = [*IDE_TOOLS, same_name]
            offered = await listing()
            assert offered == [*names(IDE_TOOLS), "open_project"], offered
            assert router._stand_in_listed is False, "an IDE's tool of that name is not the stand-in"
            result = await router.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.isError is False and result.content[0].text == "ok", result
            assert ide.requests[-1][1]["params"]["name"] == "open_project"
            assert ide.launches == [("GoLand", svc)], "the IDE that is running is called, not started again"
            print(f"  {P} an IDE started for the stand-in has a tool of that name:")
            print(f"  {P}   the name is the IDE's, and the call goes to it")

    # An IDE that is running from the start can have a tool of the stand-in's name too.
    # It is no stand-in then: a call by that name is kept back only while the router's
    # own tool is what the client was offered, and here it is the IDE that is asked.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        same_name = {"name": "open_project", "inputSchema": {"type": "object"}}
        ide = StartableIde(64422, svc, tools=[*IDE_TOOLS, same_name])
        with open_settings(root, tmp), started_ide(ide):
            ide.running = True
            offered = await listing()
            assert offered == [*names(IDE_TOOLS), "open_project"], offered
            assert router._stand_in_listed is False, "an IDE's tool of that name is not the stand-in"
            result = await router.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.isError is False and result.content[0].text == "ok", result
            assert ide.requests[-1][1]["params"]["name"] == "open_project"
            assert ide.launches == [], "an IDE that is running is called, not started"
            print(f"  {P} an IDE with a tool of that name: the name is the IDE's, and the call goes to it")

    # Through the SDK, which takes the tool from the list to check the call against.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide), in_request(session):
            router.server._tool_cache.clear()  # what a router that has just started has
            response = await router.server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(
                        name="open_project", arguments={"projectPath": str(svc / "pkg")}
                    ),
                )
            )
            assert response.root.isError is False, response.root
            assert ide.launches == [("GoLand", svc)], ide.launches
            assert session.told == ["tools/list_changed"], session.told
            assert router._listed_tools == set(names(IDE_TOOLS)), router._listed_tools
            kept = json.loads((Path(tmp) / "tools.json").read_text(encoding="utf-8"))["tools"]
            assert names(kept) == names(IDE_TOOLS), kept
            print(f"  {P} through the SDK's handler: listed, checked against its schema, and answered")

    # The call need not come while a request is being answered: outside one there is no
    # session, so no client can be told. The list is taken afresh all the same, because
    # the answer goes by what the router offers now: left as it was, the answer would
    # say the IDE had not given its tools yet, and the IDE has.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        with open_settings(root, tmp), started_ide(ide):
            offered = await listing()
            assert offered == ["open_project"], offered  # a cold start: the stand-in alone

            # Not in a request, so the router has no session to tell.
            result = await router.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.isError is False, result
            text = result.content[0].text
            assert f"The router just had GoLand open {svc}." in text, text
            assert "Its tools have taken the place of this one" in text, text
            assert "has not answered the router's request for its tools yet" not in text, text
            assert "the client has been told" not in text, text
            assert router._listed_tools == set(names(IDE_TOOLS)), router._listed_tools
            assert router._stand_in_listed is False, "the stand-in is no longer what is offered"
            print(f"  {P} called outside a request: no client to tell, but the list is taken afresh all the same")

    # The IDE started, but gives no tool list yet: there is nothing to put in the
    # stand-in's place, so it stays and the client is told nothing.
    with tempfile.TemporaryDirectory() as tmp:
        svc = service_project(tmp)
        root = Path(tmp) / "config"
        recent_config(root, "GoLand2026.3", [(svc, 10)])
        ide = StartableIde(64422, svc, tools=IDE_TOOLS)
        session = _Session()
        with open_settings(root, tmp), started_ide(ide):
            assert await listing() == ["open_project"]
            real_post = ide.post

            async def no_tool_list(target_url, **kw):
                if kw["json"]["method"] == "tools/list":
                    raise httpx.ReadTimeout("frozen", request=httpx.Request("POST", target_url))
                return await real_post(target_url, **kw)

            router._http.post.side_effect = no_tool_list
            with in_request(session):
                result = await router.handle_call_tool("open_project", {"projectPath": str(svc)})
            assert result.isError is False, result
            text = result.content[0].text
            assert f"{svc} was just opened in GoLand" in text, text
            assert "has not answered the router's request for its tools yet" in text, text
            assert "call this tool again in a moment" in text, text
            assert ide.launches == [("GoLand", svc)], ide.launches
            assert session.told == [] and router._stand_in_listed is True
            assert await listing() == ["open_project"]
            assert not (Path(tmp) / "tools.json").exists()
            print(f"  {P} an IDE that started but gives no list yet: the stand-in stays\n")

# ── Main ─────────────────────────────────────────────────────────────────────
async def run():
    t1_extract_sse()
    t2_norm()
    t3_cache()
    t46_route_change_is_merged_into_the_file()
    t47_removed_route_is_not_resurrected()
    t48_processes_keep_each_others_routes()
    t49_cache_file_is_replaced_in_one_step()
    t50_damaged_cache_file_is_started_afresh()
    t51_cache_write_failure_is_logged_not_raised()
    await t52_lock_makes_another_process_wait()
    t13_log_file_parent_created()
    t32_no_config_file_is_environment_only()
    t33_config_file_and_env_priority()
    t34_config_file_problems_are_reported_not_fatal()
    t35_log_settings_from_config_file()
    t36_bad_environment_variable_still_raises()
    t37_config_path_from_env()
    t38_main_reports_config_problems()
    t39_discover_ports_from_ide_configs()
    t40_newest_version_decides_switched_off()
    t41_recorded_ports_are_included()
    t42_versions_compare_numerically()
    t43_candidate_ports_switch_and_priority()
    await t44_discovery_found_nothing_is_reported()
    t45_default_config_dir_per_platform()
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
    await t20_iserror_passthrough()
    await t21_structured_content_passthrough()
    await t22_embedded_resource_block()
    await t23_unknown_block_falls_back_to_json()
    await t24_sdk_handler_reports_iserror()
    t53_deny_tools_setting()
    await t54_denied_tools_are_left_out_of_the_list()
    await t55_denied_tool_call_is_refused_without_routing()
    await t56_probes_survive_denying_the_probe_tool()
    await t57_sdk_handler_refuses_denied_tool()
    t58_open_settings()
    t59_recent_projects_are_read_from_the_ide_configs()
    t60_project_root_is_found_for_a_path_inside_it()
    await t61_ide_to_open_with_is_chosen()
    await t62_closed_project_is_opened_by_starting_its_ide()
    await t63_opening_waits_out_a_still_loading_ide()
    await t64_opening_follows_the_ide_to_a_moved_port()
    await t65_opening_that_does_not_happen_is_reported_once()
    await t66_closed_project_is_not_opened_unless_asked()
    await t67_project_no_ide_knows_is_not_opened()
    await t68_why_nothing_was_started_is_spelled_out()
    await t69_tool_list_survives_no_ide_running()
    await t70_client_is_told_when_the_tool_list_changes()
    await t71_ide_is_started_by_its_command()
    await t72_silent_ide_keeps_its_tools()
    await t73_open_project_stands_in()
    print("=" * 55)
    print("All 73 tests PASSED \u2705")

if __name__ == "__main__":
    asyncio.run(run())
