"""Read-only checks for local distributions and published release metadata."""

import argparse
import hashlib
import json
import re
import tarfile
import time
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
SERVER = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
NAME = PROJECT["name"]
VERSION = PROJECT["version"]


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def distributions():
    stem = f"{NAME.replace('-', '_')}-{VERSION}"
    files = [ROOT / "dist" / (stem + ext) for ext in ("-py3-none-any.whl", ".tar.gz")]
    actual = {p for p in (ROOT / "dist").iterdir() if not p.name.startswith(".")}
    require(actual == set(files), f"Expected exactly {files}, found {actual}")
    return files


def check_build(tag):
    require(re.fullmatch(r"\d+\.\d+\.\d+", VERSION) and tag == f"v{VERSION}",
            f"Expected a stable v{VERSION} tag, got {tag}")
    wheel, source = distributions()
    with zipfile.ZipFile(wheel) as archive:
        metadata, = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        wheel_info = archive.read(metadata)
    with tarfile.open(source) as archive:
        source_info = archive.extractfile(f"{source.name[:-7]}/PKG-INFO").read()
    for raw in (wheel_info, source_info):
        info = BytesParser().parsebytes(raw)
        require((info["Name"], info["Version"]) == (NAME, VERSION), "Package identity mismatch")
        require(f"mcp-name: {SERVER['name']}".encode() in raw, "Missing MCP ownership marker")


def fetch(url):
    for attempt in range(12):
        try:
            with urlopen(url, timeout=15) as response:
                return json.load(response)
        except URLError:
            if attempt == 11:
                raise
            time.sleep(10)


def check_pypi():
    data = fetch(f"https://pypi.org/pypi/{NAME}/{VERSION}/json")
    require(data["info"]["version"] == VERSION, "Wrong PyPI version")
    require(f"mcp-name: {SERVER['name']}" in data["info"]["description"], "Missing PyPI marker")
    hashes = {item["filename"]: item["digests"]["sha256"] for item in data["urls"]}
    for path in distributions():
        require(hashes.get(path.name) == hashlib.sha256(path.read_bytes()).hexdigest(),
                f"PyPI SHA-256 mismatch for {path.name}")


def check_registry():
    name = quote(SERVER["name"], safe="")
    data = fetch(f"https://registry.modelcontextprotocol.io/v0.1/servers/{name}/versions/{VERSION}")
    require(data["_meta"]["io.modelcontextprotocol.registry/official"]["status"] == "active",
            "Registry entry is not active")
    actual = data["server"]
    for key in ("name", "version"):
        require(actual[key] == SERVER[key], f"Registry {key} mismatch")
    expected, = SERVER["packages"]
    require(any(all(p.get(k) == v for k, v in expected.items()) for p in actual["packages"]),
            "Registry package or transport mismatch")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=["build", "pypi", "registry"])
    parser.add_argument("--tag")
    args = parser.parse_args()
    if args.target == "build":
        check_build(args.tag or f"v{VERSION}")
    elif args.target == "pypi":
        check_pypi()
    else:
        check_registry()
    print(f"{NAME} {VERSION}: {args.target} verified")
