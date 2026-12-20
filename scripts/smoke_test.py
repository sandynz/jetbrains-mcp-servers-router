"""Launch the built wheel or published version outside the checkout and initialize MCP over stdio."""

import argparse
import asyncio
import json
import os
import re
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
    target = f"{project['name']}=={project['version']}"
    delays = (0, 10, 20, 30, 60) if published else (0,)
    for attempt, delay in enumerate(delays, 1):
        if delay:
            print(f"PyPI version unavailable. Retrying in {delay}s...", flush=True)
            await asyncio.sleep(delay)
        print(f"[{attempt}/{len(delays)}] Starting {command[-1]}", flush=True)
        code, line, stderr = await launch(command, request)
        if not line:
            missing = rf"there is no version of {re.escape(target)}(?=\s|,|$)"
            if code and attempt < len(delays) and re.search(missing, " ".join(stderr.split())):
                continue
            raise RuntimeError(f"uvx exited with code {code} before MCP initialization for {target}")
        response = json.loads(line)
        result = response["result"]
        info = result["serverInfo"]
        if (response["id"] != request["id"] or info["name"] != project["name"]
                or info["version"] != project["version"] or "tools" not in result["capabilities"]):
            raise RuntimeError(f"Unexpected MCP response: {response}")
        if code:
            raise SystemExit(code)
        print(f"Initialized {info['name']} {info['version']} with tools capability")
        return


async def launch(command, request):
    # A file keeps verbose installer diagnostics from blocking the stdio handshake.
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as errors:
        proc = await asyncio.create_subprocess_exec(
            "uvx", "--python", sys.executable, *command,
            cwd=tmp,
            env=dict(os.environ, JBMCP_CACHE=str(Path(tmp) / "cache.json"), JBMCP_LOG_FILE=""),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=errors,
        )
        try:
            proc.stdin.write((json.dumps(request) + "\n").encode())
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=90)
        finally:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            finally:
                errors.seek(0)
                stderr = errors.read().decode(errors="replace").rstrip()
                if stderr:
                    print(stderr, file=sys.stderr, flush=True)
        return proc.returncode, line, stderr


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--published", action="store_true", help="Install this version from PyPI")
    asyncio.run(main(parser.parse_args().published))
