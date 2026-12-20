# Publishing a release

Run these commands from the repository root with Python 3.11+ and [uv](https://docs.astral.sh/uv/).
Install the official [mcp-publisher CLI](https://modelcontextprotocol.io/registry/quickstart) before the registry step.

## Prepare and verify

1. Set the same release version in `pyproject.toml` and both version fields of `server.json`.
2. Keep the `mcp-name` comment in `README.md` identical to the registry name.
   The registry checks the long description of the uploaded PyPI package.
3. Test and build. Use a clean checkout or ensure `dist/` contains only this release.

```sh
uv run test_router.py
uv build
uvx twine check --strict dist/*
uv publish --dry-run --trusted-publishing never
```

To test the exact wheel, use the filename printed by the build. For 0.1.0:

```sh
uvx --from ./dist/jetbrains_mcp_servers_router-0.1.0-py3-none-any.whl jetbrains-mcp-servers-router
```

The process waits for an MCP client on stdio. Stop it with Ctrl+C.
Commit and push the release files before publishing so the repository matches the distribution.

## Publish to PyPI

Set `UV_PUBLISH_TOKEN` privately in your shell or secret manager with a PyPI token
authorized to publish this project. Keep credentials out of Git.

```sh
uv publish
```

Verify the [PyPI listing](https://pypi.org/project/jetbrains-mcp-servers-router/)
links to this repository. Test the released version from outside the checkout:

```sh
uvx jetbrains-mcp-servers-router@0.1.0
```

## Publish to the Official MCP Registry

Once PyPI serves the new version, authenticate as the GitHub user `sandynz`
and publish from the directory containing `server.json`.

```sh
mcp-publisher login github
mcp-publisher publish
```

Search the [registry](https://registry.modelcontextprotocol.io/) for
`io.github.sandynz/jetbrains-mcp-servers-router` and verify the version and PyPI identifier.
If registry publication fails, correct the registry metadata and retry that step.
PyPI does not allow replacing an uploaded distribution with the same filename.
