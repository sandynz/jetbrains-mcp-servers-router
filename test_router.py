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
    "JBMCP_DEBUG": None,
    "JBMCP_LOG_FILE": None,
    "JBMCP_AUTO_DISCOVER_PORTS": None,
    "JBMCP_JETBRAINS_CONFIG_DIR": None,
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
        "_DEBUG": False,
        "_AUTO_DISCOVER_PORTS": False,
        "_JETBRAINS_CONFIG_DIR": "",
        "_PORT_RANGE_EXPLICIT": False,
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
        config = write_config(Path(tmp) / "config.json", {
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
            "logFile": str(log_file),
            "debug": True,
            "autoDiscoverPorts": True,
            "jetbrainsConfigDir": _fake_path("jetbrains-config"),
        })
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
            assert router._LOG_FILE == str(log_file)
            assert router._DEBUG is True
            assert router._AUTO_DISCOVER_PORTS is True
            assert router._JETBRAINS_CONFIG_DIR == _fake_path("jetbrains-config")
            print(f"  {P} all 14 config keys applied")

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
    options_dir.mkdir(parents=True)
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
        {"autoDiscoverPorts": True, "jetbrainsConfigDir": str(root)},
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
    t14_timeout_schema_classification()
    await t15_tool_list_records_timeout_semantics()
    await t16_tool_timeout_drives_router_timeout()
    await t17_ambiguous_timeout_uses_default()
    await t18_zero_tool_timeout()
    print("=" * 55)
    print("All 33 tests PASSED \u2705")

if __name__ == "__main__":
    asyncio.run(run())
