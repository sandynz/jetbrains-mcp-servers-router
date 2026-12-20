"""Launch the built wheel or published version outside the checkout and initialize MCP over stdio."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


async def main(published):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if published:
        command = ["--refresh-package", project["name"], "--default-index", "https://pypi.org/simple",
                   f"{project['name']}@{project['version']}"]
    else:
        wheel, = (ROOT / "dist").glob("*.whl")
        command = ["--from", str(wheel), project["name"]]
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "ci", "version": "1"},
        },
    }
    with tempfile.TemporaryDirectory() as tmp:
        proc = await asyncio.create_subprocess_exec(
            "uvx", "--python", sys.executable, *command,
            cwd=tmp,
            env=dict(os.environ, JBMCP_CACHE=str(Path(tmp) / "cache.json"), JBMCP_LOG_FILE=""),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            proc.stdin.write((json.dumps(request) + "\n").encode())
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=90)
            response = json.loads(line)
            result = response["result"]
            info = result["serverInfo"]
            if (response["id"] != request["id"] or info["name"] != project["name"]
                    or info["version"] != project["version"] or "tools" not in result["capabilities"]):
                raise RuntimeError(f"Unexpected MCP response: {response}")
            print(f"Initialized {info['name']} {info['version']} with tools capability")
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise
        if proc.returncode:
            raise SystemExit(proc.returncode)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--published", action="store_true", help="Install this version from PyPI")
    asyncio.run(main(parser.parse_args().published))
