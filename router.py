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
JBMCP_PORT_COUNT       Number of ports, at least 1  (default: 10)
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
JBMCP_CONFIG           Config file path    (default: ~/.jetbrains-mcp-router/config.json)
JBMCP_DENY_TOOLS       Tool names to keep from the client, comma-separated (default: none)
JBMCP_AUTO_DISCOVER_PORTS  1/true/yes/on: read the ports to probe from the installed IDEs'
                            configuration instead of scanning the port range (default: off)
JBMCP_JETBRAINS_CONFIG_DIR  Directory that holds the IDEs' configuration, for port
                            auto-discovery (default: the platform's JetBrains directory)

Config file
-----------
Every setting above can also be given in the JSON config file, under a different name
(see _apply_settings). A set environment variable always wins over the file, and a setting
that is in neither falls back to the built-in default, so without a file the router
behaves exactly as if only environment variables existed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import Enum, auto
from pathlib import Path
from typing import Any

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

if os.name == "nt":  # each of the two exists on one platform family only
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)

# ── Configuration ─────────────────────────────────────────────────────────────
#
# Each setting is resolved as: environment variable, else config file, else default.
# Importing this module applies only the first and the last of those, which is the
# environment-only behaviour; main() then layers the config file underneath them.

_TIMEOUT_UNSET = object()
_RUNTIME_DIR = Path.home() / ".jetbrains-mcp-router"
_CONFIG_PATH = Path(os.environ.get("JBMCP_CONFIG") or _RUNTIME_DIR / "config.json")


# Validators for the values a setting may take, as Python values. The config file is
# JSON, so its values are validated as they are: a string is never accepted as a number.
# They raise ValueError naming the offending source.

_OFF_KEYWORDS = {"0", "none", "null", "off", "disabled"}  # environment spellings of "off"


def _to_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    return value


def _to_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if value < 1:
        raise ValueError(f"{name} must be at least 1, got {value!r}")
    return value


def _to_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0, got {value!r}")
    return float(value)


def _to_optional_float(value: Any, name: str) -> float | None:
    """Validate a number that can also be off: ``null`` in the file, ``none`` in the env."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number or null, got {value!r}")
    if value <= 0:
        return None
    return float(value)


def _to_timeout_grace(value: Any, name: str) -> float:
    return _to_optional_float(value, name) or 0.0


def _to_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string, got {value!r}")
    return value


def _to_path(value: Any, name: str) -> Path:
    return Path(_to_str(value, name))


def _to_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false, got {value!r}")
    return value


def _to_tool_names(value: Any, name: str) -> frozenset[str]:
    """Validate a list of tool names, the form ``denyTools`` takes in the config file."""
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ValueError(f"{name} must be a list of non-empty tool names, got {value!r}")
    return frozenset(value)


# Environment variables are plain text, so they are turned into a value first.


def _int_from_text(raw: str, name: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _float_from_text(raw: str, name: str) -> float:
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _optional_float_from_text(raw: str, name: str) -> float | None:
    if raw.lower() in _OFF_KEYWORDS:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number or 'none', got {raw!r}") from exc


def _tool_names_from_text(raw: str, name: str) -> list[str]:
    """Read a comma-separated list of tool names from an environment variable."""
    return [item.strip() for item in raw.split(",") if item.strip()]


_TRUE_KEYWORDS = {"1", "true", "yes", "on"}
_FALSE_KEYWORDS = {"0", "false", "no", "off"}


def _bool_from_text(raw: str, name: str) -> bool:
    keyword = raw.strip().lower()
    if keyword in _TRUE_KEYWORDS:
        return True
    if keyword in _FALSE_KEYWORDS:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


# How to read each validator's value from an environment variable. A validator that is
# not listed takes the text as it is.
_TEXT_PARSERS: dict[Callable[[Any, str], Any], Callable[[str, str], Any]] = {
    _to_int: _int_from_text,
    _to_positive_int: _int_from_text,
    _to_positive_float: _float_from_text,
    _to_optional_float: _optional_float_from_text,
    _to_timeout_grace: _optional_float_from_text,
    _to_bool: _bool_from_text,
    _to_tool_names: _tool_names_from_text,
}


def _setting(
    env: str,
    key: str,
    default: Any,
    convert: Callable[[Any, str], Any],
    file_settings: dict[str, Any],
    problems: list[str],
    *,
    empty_means_unset: bool = True,
    truthy_env: bool = False,
) -> Any:
    """Resolve one setting: environment variable, else config file, else ``default``.

    An invalid environment variable raises, as it always has. An invalid config file
    value is reported through ``problems`` and falls back to ``default``. An empty
    environment variable counts as unset unless ``empty_means_unset`` is off.

    ``truthy_env`` is for ``JBMCP_DEBUG`` alone: upstream has always turned it on by any
    non-empty value, ``0`` and ``false`` included, and that is kept. A switch added
    later must not use it, so that ``0`` and ``false`` can turn the switch off.
    """
    raw = os.environ.get(env)
    if raw is not None and (raw != "" or not empty_means_unset):
        if truthy_env:
            return True
        parse_text = _TEXT_PARSERS.get(convert)
        return convert(raw if parse_text is None else parse_text(raw, env), env)

    if key in file_settings:
        source = f"Config key {key!r}"
        try:
            return convert(file_settings[key], source)
        except ValueError as exc:
            problems.append(f"{exc}; using the default ({default!r})")
    # The default goes through the same converter, so a setting has one type whichever
    # of the three places it came from.
    return convert(default, f"default for {key}")


def _apply_settings(file_settings: dict[str, Any], problems: list[str]) -> set[str]:
    """Resolve every setting and store it in its module attribute.

    Returns the config keys that were looked up, so that unknown ones can be reported.
    """
    global _PORT_START, _PORT_COUNT, _HOST, _CACHE_PATH, _DEFAULT_PROJECT, _DEBUG
    global _CONNECT_TIMEOUT_SECONDS, _READ_TIMEOUT_SECONDS, _WRITE_TIMEOUT_SECONDS
    global _POOL_TIMEOUT_SECONDS, _TIMEOUT_GRACE_SECONDS, _LOG_FILE, _DENY_TOOLS
    global _PROBE_TIMEOUT_SECONDS, _PROBE_BUDGET_SECONDS
    global _AUTO_DISCOVER_PORTS, _JETBRAINS_CONFIG_DIR, _PORT_RANGE_EXPLICIT

    looked_up: set[str] = set()
    rejected: set[str] = set()  # config keys whose file value was not usable

    def take(env, key, default, convert=_to_str, **flags):
        looked_up.add(key)
        before = len(problems)
        value = _setting(env, key, default, convert, file_settings, problems, **flags)
        if len(problems) > before:
            rejected.add(key)
        return value

    # Ports and host: here an empty environment variable is a value, as it always was.
    _PORT_START = take(
        "JBMCP_PORT_START", "portStart", 64342, _to_int, empty_means_unset=False
    )
    _PORT_COUNT = take(
        "JBMCP_PORT_COUNT", "portCount", 10, _to_positive_int, empty_means_unset=False
    )
    # Whether the port range was configured rather than defaulted; an explicit range
    # means the user wants exactly those ports, so auto-discovery steps aside. A value
    # the file got wrong does not count: it was rejected, and the default is in force.
    _PORT_RANGE_EXPLICIT = bool(
        os.environ.get("JBMCP_PORT_START")
        or os.environ.get("JBMCP_PORT_COUNT")
        or {"portStart", "portCount"} & (file_settings.keys() - rejected)
    )
    _HOST = take("JBMCP_HOST", "host", "127.0.0.1", empty_means_unset=False)
    _CACHE_PATH = take(
        "JBMCP_CACHE",
        "cachePath",
        str(_RUNTIME_DIR / "cache.json"),
        _to_path,
        empty_means_unset=False,
    )
    _DEFAULT_PROJECT = take("JBMCP_DEFAULT_PROJECT", "defaultProject", "")

    # Timeouts in seconds; the optional ones may also be off (none in the env, null in
    # the file).
    _CONNECT_TIMEOUT_SECONDS = take(
        "JBMCP_CONNECT_TIMEOUT", "connectTimeout", 1.5, _to_positive_float
    )
    _READ_TIMEOUT_SECONDS = take(
        "JBMCP_READ_TIMEOUT", "readTimeout", 60.0, _to_optional_float
    )
    _WRITE_TIMEOUT_SECONDS = take(
        "JBMCP_WRITE_TIMEOUT", "writeTimeout", 10.0, _to_positive_float
    )
    _POOL_TIMEOUT_SECONDS = take(
        "JBMCP_POOL_TIMEOUT", "poolTimeout", 5.0, _to_positive_float
    )
    _TIMEOUT_GRACE_SECONDS = take(
        "JBMCP_TIMEOUT_GRACE", "timeoutGrace", 5.0, _to_timeout_grace
    )
    _PROBE_TIMEOUT_SECONDS = take(
        "JBMCP_PROBE_TIMEOUT", "probeTimeout", 10.0, _to_optional_float
    )
    _PROBE_BUDGET_SECONDS = take(
        "JBMCP_PROBE_BUDGET", "probeBudget", 60.0, _to_optional_float
    )

    # Logging. An empty log file means "no file logging", so empty is a real value. The
    # default sits next to the cache file, which is why this comes after _CACHE_PATH.
    _LOG_FILE = take(
        "JBMCP_LOG_FILE",
        "logFile",
        str(_CACHE_PATH.parent / "router.log"),
        empty_means_unset=False,
    )
    _DEBUG = take("JBMCP_DEBUG", "debug", False, _to_bool, truthy_env=True)

    # Port auto-discovery, see _candidate_ports(). Unlike JBMCP_DEBUG it is a real
    # switch: 0, false, no and off turn it off, also where the file has it on.
    _AUTO_DISCOVER_PORTS = take(
        "JBMCP_AUTO_DISCOVER_PORTS", "autoDiscoverPorts", False, _to_bool
    )
    _JETBRAINS_CONFIG_DIR = take("JBMCP_JETBRAINS_CONFIG_DIR", "jetbrainsConfigDir", "")

    # Tools kept from the client; nothing is kept back unless this is set.
    _DENY_TOOLS = take("JBMCP_DENY_TOOLS", "denyTools", [], _to_tool_names)
    return looked_up


def _read_config_file(path: Path, problems: list[str]) -> dict[str, Any]:
    """Return the JSON object in the config file, or ``{}`` when there is no usable one."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"Config file {path} could not be read ({exc}); ignoring it")
        return {}

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        problems.append(f"Config file {path} is not valid JSON ({exc}); ignoring it")
        return {}
    if not isinstance(data, dict):
        kind = type(data).__name__
        problems.append(
            f"Config file {path} must contain a JSON object, not {kind}; ignoring it"
        )
        return {}
    return data


def _load_settings(config_path: Path | None = None) -> list[str]:
    """Apply the config file underneath the environment variables.

    The file only fills in what the environment leaves unset, so having no file is the
    environment-only behaviour. Returns the problems found in the file, for the caller
    to report once logging is ready.
    """
    problems: list[str] = []
    file_settings = _read_config_file(
        _CONFIG_PATH if config_path is None else config_path, problems
    )
    looked_up = _apply_settings(file_settings, problems)
    for key in sorted(set(file_settings) - looked_up):
        problems.append(f"Config key {key!r} is not recognised and was ignored")
    return problems


_apply_settings({}, [])

_PROBE_RETRY_SECONDS = 1.0  # pause between retries of an inconclusive probe
_TRANSIENT_HTTP_STATUSES = frozenset({408, 429})  # besides 5xx


# ── Port auto-discovery ───────────────────────────────────────────────────────

_MCP_BASE_PORT = 64342  # BASE_MCP_PORT in the IDE's McpServerSettings
_MCP_PORT_STEP = 20  # PORT_STEP there
# Start of the configuration directory name of each IDE, and the multiple of the port
# step its built-in MCP server uses by default. Mirrors getPortOffset() there.
_IDE_PORT_STEPS = {
    "IntelliJIdea": 0,
    "CLion": 1,
    "DataGrip": 3,
    "GoLand": 4,
    "PhpStorm": 5,
    "PyCharm": 6,
    "Rider": 7,
    "RubyMine": 8,
    "RustRover": 9,
    "WebStorm": 10,
}
# "<IDE><version>", for example IntelliJIdea2026.3. A suffix such as "-backup" or a
# product the router has no port for means the directory is not one to go by.
_IDE_CONFIG_DIR = re.compile(r"^(?P<product>[A-Za-z]+)(?P<version>\d{4}\.\d+(?:\.\d+)*)$")


def _default_jetbrains_config_dir() -> Path:
    """The directory the IDEs keep their per-version configuration in on this platform."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "JetBrains"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "JetBrains"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "JetBrains"


def _ide_config_dirs(root: Path) -> dict[str, list[tuple[tuple[int, ...], Path]]]:
    """Group the IDE configuration directories under ``root``: IDE → [(version, path)].

    Only directories named after a known IDE followed by a version are returned, which
    leaves out unrelated entries such as Toolbox or Fleet, and suffixed old copies.
    Each IDE's list is sorted by version, newest last.
    """
    found: dict[str, list[tuple[tuple[int, ...], Path]]] = {}
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return found
    for entry in entries:
        match = _IDE_CONFIG_DIR.match(entry.name)
        if not entry.is_dir() or match is None or match["product"] not in _IDE_PORT_STEPS:
            continue
        version = tuple(int(part) for part in match["version"].split("."))
        found.setdefault(match["product"], []).append((version, entry))
    for installed in found.values():
        installed.sort()
    return found


def _read_mcp_server_options(config_dir: Path) -> dict[str, str] | None:
    """The options of the ``McpServerSettings`` component in an IDE's ``mcpServer.xml``.

    ``None`` when there is no file or no such component: a file that only holds other
    components, such as the legacy plugin's settings, says nothing about this server.
    """
    try:
        root = ET.parse(config_dir / "options" / "mcpServer.xml").getroot()
    except (OSError, ET.ParseError):
        return None
    for component in root.iter("component"):
        if component.get("name") == "McpServerSettings":
            return {opt.get("name"): opt.get("value") for opt in component.iter("option")}
    return None


def _port_number(raw: str | None) -> int | None:
    if raw is not None and raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    return None


def _discover_ports() -> list[int]:
    """The ports the installed IDEs' MCP servers may listen on, in ascending order.

    For each IDE, the newest configuration version decides whether its server has been
    switched off explicitly, in which case the IDE contributes nothing. Otherwise the
    IDE's default port is taken, together with the port recorded in the settings of any
    of its versions: an IDE that finds its default port taken moves to another one and
    writes the new port there.
    """
    root = Path(_JETBRAINS_CONFIG_DIR or _default_jetbrains_config_dir())
    dirs = _ide_config_dirs(root)
    ports: set[int] = set()
    for product, steps in _IDE_PORT_STEPS.items():
        installed = dirs.get(product)
        if not installed:
            continue
        newest = _read_mcp_server_options(installed[-1][1])
        if newest is not None and newest.get("enableMcpServer") == "false":
            continue
        ports.add(_MCP_BASE_PORT + _MCP_PORT_STEP * steps)
        for index, (_, config_dir) in enumerate(installed):
            if index == len(installed) - 1:
                options = newest
            else:
                options = _read_mcp_server_options(config_dir)
            port = _port_number(options.get("mcpServerPort") if options else None)
            if port is not None:
                ports.add(port)
    return sorted(ports)


def _candidate_ports() -> list[int]:
    """The ports to probe, in ascending order.

    By default ``portStart`` and the ``portCount - 1`` ports after it. With
    ``autoDiscoverPorts`` switched on, the ports come from the installed IDEs'
    configuration instead, and are read afresh on every call, so that an IDE which has
    moved to another port is found without restarting the router. A port range that was
    configured explicitly is honoured as it is and switches auto-discovery off.
    """
    if _AUTO_DISCOVER_PORTS and not _PORT_RANGE_EXPLICIT:
        return _discover_ports()
    return list(range(_PORT_START, _PORT_START + _PORT_COUNT))


def _scanned_ports_description(ports: list[int] | None = None) -> str:
    """Say which ports were probed, for "no IDE found" errors."""
    if ports is None:
        ports = _candidate_ports()
    if ports:
        listed = ", ".join(str(port) for port in ports)
        return f"Scanned {len(ports)} port(s): {listed}."
    root = _JETBRAINS_CONFIG_DIR or _default_jetbrains_config_dir()
    return f"No port was scanned: port auto-discovery found no IDE under {root}."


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
_LOCK_RETRY_SECONDS = 0.05  # Windows' lock call does not wait, so it is retried


def _lock_path() -> Path:
    return _CACHE_PATH.with_name(_CACHE_PATH.name + ".lock")


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    """Hold a lock on ``path`` that excludes other processes, for the duration of the block.

    Every coding-agent session runs its own router process and all of them share the
    cache file, so this is what keeps one process's write from clobbering another's.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        if os.name == "nt":
            # msvcrt.locking() locks from the current position and only tries once, so
            # seek to the start and retry until the lock is ours. Locking a byte past
            # the end of the empty lock file is allowed.
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(_LOCK_RETRY_SECONDS)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _read_cache_file() -> dict[str, str]:
    """The routes held by the cache file, or ``{}`` when there are none to use.

    A damaged file counts as empty: routes are only a shortcut, and anything missing is
    discovered again when it is next needed.
    """
    try:
        data = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning("Cache file %s is unreadable (%s); starting it afresh", _CACHE_PATH, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _write_cache_file(routes: dict[str, str]) -> None:
    """Replace the cache file with ``routes`` in one step.

    The routes go to a temporary file next to the cache, which then takes the cache
    file's place. A reader therefore sees either the old routes or the new ones, never
    a half-written file.
    """
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:  # a temporary file is private by default; keep the permissions the file had
        permissions = _CACHE_PATH.stat().st_mode & 0o777
    except OSError:
        permissions = 0o644
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=_CACHE_PATH.parent,
            prefix=f"{_CACHE_PATH.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(routes, handle, indent=2, ensure_ascii=False)
        temporary.chmod(permissions)
        os.replace(temporary, _CACHE_PATH)
    except BaseException:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
        raise


def _load_cache() -> None:
    if not _CACHE_PATH.exists():
        return
    routes = _read_cache_file()
    _route_cache.update(routes)
    log.info("Loaded %d route(s) from %s", len(routes), _CACHE_PATH)


def _store_route(project_path: str, url: str | None) -> None:
    """Remember ``project_path → url``, or forget the route when ``url`` is ``None``.

    Both the in-memory copy and the cache file are updated. The file receives only this
    one change, merged into whatever it holds at the time: other router processes write
    to it too, and storing this process's whole in-memory copy would drop routes they
    added and bring back routes they removed.

    It blocks until the cache lock is free, so code running on the event loop awaits it
    through :func:`asyncio.to_thread`.
    """
    if url is None:
        _route_cache.pop(project_path, None)
    else:
        _route_cache[project_path] = url
    try:
        with _exclusive_lock(_lock_path()):
            routes = _read_cache_file()
            if url is None:
                routes.pop(project_path, None)
            else:
                routes[project_path] = url
            _write_cache_file(routes)
    except Exception as exc:
        log.error("Cache save failed: %s", exc)


def _save_cache() -> None:
    """Replace the cache file with this process's in-memory routes.

    For callers that hold the complete picture. Routing itself records one route at a
    time through :func:`_store_route`, which is the form that is safe across processes.
    """
    try:
        with _exclusive_lock(_lock_path()):
            _write_cache_file(dict(_route_cache))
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


def _tool_from_ide(data: dict[str, Any]) -> types.Tool:
    """The ``Tool`` for one entry of an IDE's ``tools/list``, passed on as it came.

    A tool definition is more than name, description and inputSchema. ``annotations``
    carry the hints by which a client tells the tools it may run in parallel and how
    risky they are, ``outputSchema`` what a tool returns, and the protocol allows a few
    more fields. They are all kept, so that the client sees what it would with a direct
    connection to the IDE. One definition that does not read as a tool as a whole is
    passed on reduced to the three fields every tool has, rather than left out.
    """
    fields = {
        **data,
        "description": data.get("description", ""),
        "inputSchema": _tool_schema(data.get("inputSchema")),
    }
    try:
        return types.Tool.model_validate(fields)
    except Exception:  # pydantic's ValidationError; pydantic is mcp's dependency
        log.warning(
            "Tool %s has a definition that does not read as a tool as a whole; "
            "passing on its name, description and inputSchema only",
            data.get("name"),
        )
        description = fields["description"]  # not even a string: nothing to pass on
        return types.Tool(
            name=data["name"],
            description=description if isinstance(description, str) else "",
            inputSchema=fields["inputSchema"],
        )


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

    tasks = [asyncio.ensure_future(probe(p)) for p in _candidate_ports()]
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
        _session_ids.pop(url, None)
        await asyncio.to_thread(_store_route, normalized, None)

    url = await _discover_ide(normalized)
    if url is None:
        raise RuntimeError(
            f"No JetBrains IDE found for project: {normalized}\n"
            f"{_scanned_ports_description()} "
            "Is the IDE running with its built-in MCP server enabled?"
        )
    await asyncio.to_thread(_store_route, normalized, url)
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

    ports = _candidate_ports()
    all_results = await asyncio.gather(
        *(_fetch_from(p) for p in ports),
        return_exceptions=False,
    )
    for tools in all_results:
        for t in tools:
            tool = _tool_from_ide(t)
            _remember_tool_timeout_semantics(tool.name, tool.inputSchema)
            if tool.name not in seen:
                seen[tool.name] = tool

    if not seen:
        raise RuntimeError(
            f"No JetBrains IDE found. {_scanned_ports_description(ports)} "
            "Start an IDE with MCP server enabled."
        )
    # denyTools is applied here, at the exit, so that it covers every source of the list.
    tools = [tool for tool in seen.values() if tool.name not in _DENY_TOOLS]
    if len(tools) != len(seen):
        log.info("Left out %d tool(s) named by denyTools", len(seen) - len(tools))
    log.info("Returning %d tools (union of all responding IDEs)", len(tools))
    return tools


def _denied_tool_result(name: str) -> types.CallToolResult:
    """The failure returned for a tool that ``denyTools`` keeps from the client."""
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=f"Tool {name} is excluded on this router (denyTools) and cannot "
                "be called.",
            )
        ],
        isError=True,
    )


def _to_call_tool_result(result: dict[str, Any]) -> types.CallToolResult:
    """Convert an IDE ``tools/call`` result into the result returned to the client.

    ``isError`` and ``structuredContent`` are passed through unchanged, so an IDE-side
    failure (unknown tool, rejected ``projectPath``) reaches the client as a failure
    instead of "success + error text".
    """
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
        elif t == "resource":
            items.append(
                types.EmbeddedResource(type="resource", resource=item["resource"])
            )
    if not items:
        # Fallback: wrap entire result as JSON text
        items.append(types.TextContent(type="text", text=json.dumps(result)))
    structured = result.get("structuredContent")
    return types.CallToolResult(
        content=items,
        structuredContent=structured if isinstance(structured, dict) else None,
        isError=result.get("isError") is True,
    )


@server.call_tool()
async def handle_call_tool(
    name: str,
    arguments: dict[str, Any] | None,
) -> types.CallToolResult:
    """Route a tool call to the IDE that owns the resolved ``projectPath``."""
    if name in _DENY_TOOLS:
        # Refused before any routing, so that a denied tool neither reaches an IDE nor
        # makes the router probe for one. The router's own probes bypass this function.
        log.warning("Refusing to call %s: it is named in denyTools", name)
        return _denied_tool_result(name)

    args = dict(arguments or {})

    # Resolve projectPath: arg → setting → CWD; always re-inject normalised absolute path
    project_path: str = args.get("projectPath") or _DEFAULT_PROJECT or os.getcwd()
    resolved = str(Path(project_path).resolve())
    args["projectPath"] = resolved
    read_timeout = _resolve_tool_read_timeout(name, args)

    url = await _route(resolved)
    log.info("tool=%s → %s (project: %s)", name, url, resolved)
    result = await _post(
        url, "tools/call", {"name": name, "arguments": args}, read_timeout=read_timeout
    )
    return _to_call_tool_result(result)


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
    # The two log settings are read here, not just at startup, so that they take effect
    # whether they come from the config file (_DEBUG, _LOG_FILE) or the environment.
    debug = os.environ.get("JBMCP_DEBUG") or _DEBUG
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.DEBUG if debug else logging.WARNING)
    handlers: list[logging.Handler] = [stderr_handler]

    log_file = os.environ.get("JBMCP_LOG_FILE", _LOG_FILE)
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.INFO)
        handlers.append(file_handler)

    return handlers


def main() -> None:
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    # The config file may name the log file, so it has to be read before logging starts.
    problems = _load_settings()
    handlers = _make_log_handlers()

    # Root logger accepts everything; per-handler levels do the filtering.
    logging.basicConfig(level=logging.DEBUG, format=fmt, handlers=handlers)
    for problem in problems:
        log.warning("%s", problem)

    asyncio.run(_run())


if __name__ == "__main__":
    main()
