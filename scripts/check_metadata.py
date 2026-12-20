"""Check the project, standalone scripts and MCP Registry entry for drift."""

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def check(label, actual, expected):
    if actual != expected:
        raise SystemExit(f"{label}: expected {expected!r}, got {actual!r}")


project = tomllib.loads(read("pyproject.toml"))["project"]
for filename in ("router.py", "test_router.py"):
    block = read(filename).split("# /// script\n", 1)[1].split("\n# ///", 1)[0]
    script = tomllib.loads("\n".join(line.removeprefix("# ") for line in block.splitlines()))
    check(f"{filename} Python", script["requires-python"], project["requires-python"])
    check(f"{filename} dependencies", sorted(script["dependencies"]), sorted(project["dependencies"]))

server = json.loads(read("server.json"))
package, = [p for p in server["packages"] if p["registryType"] == "pypi"]
check("PyPI package", package["identifier"], project["name"])
check("Server version", server["version"], project["version"])
check("Package version", package["version"], project["version"])
markers = re.findall(r"<!--\s*mcp-name:\s*([^\s]+)\s*-->", read("README.md"))
check("README ownership marker", markers, [server["name"]])
print(f"Metadata matches for {project['name']} {project['version']}")
