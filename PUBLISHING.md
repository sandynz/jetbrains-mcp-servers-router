# Publishing a release

The [Release workflow](https://github.com/sandynz/jetbrains-mcp-servers-router/actions/workflows/release.yml)
publishes stable GitHub Releases. A push, tag alone, draft, pre-release or manual
run cannot publish packages. The existing 0.1.0 release predates this workflow.

## One-time setup

- Create the GitHub environments `pypi` and `mcp-registry`. In each environment,
  allow only selected deployment tags matching `v*`. Restrict who can create
  release tags and review workflow changes before tagging.
- In [PyPI publishing settings](https://pypi.org/manage/project/jetbrains-mcp-servers-router/settings/publishing/),
  add a GitHub Trusted Publisher with owner `sandynz`, repository
  `jetbrains-mcp-servers-router`, workflow `release.yml` and environment `pypi`.
- The [MCP Registry](https://modelcontextprotocol.io/registry/github-actions)
  accepts GitHub OIDC for the `io.github.sandynz/` namespace. Neither publisher
  needs a long-lived token. Only the two publishing jobs request OIDC credentials.
- When updating the pinned MCP publisher, update both its release tag and the
  Linux AMD64 archive SHA-256. The build also verifies its Sigstore bundle.

## Prepare and rehearse

1. Set the same stable version (for example, `0.1.1`) in `pyproject.toml`
   and both version fields in `server.json`. Keep the README ownership marker.
2. Push the changes and wait for CI on that commit.
3. Select **Actions → Release → Run workflow** on the intended ref, or run
   `gh workflow run release.yml --ref main`. Check that **build** and
   **rehearsal** pass. This tests the package, CLI handshake, artifacts,
   PyPI dry run and Registry validation. It stores a temporary GitHub Actions
   artifact. It does not authenticate to either registry or test live OIDC grants.

## Publish

Create a GitHub Release with a new tag matching the version (for example,
`v0.1.1`) on the tested commit. Publish it as a stable release. GitHub makes
the release public immediately, before the package publishing jobs finish.

The workflow builds once, verifies the tag and package metadata, and publishes
the tested distributions to PyPI. It compares the published SHA-256 hashes
and README marker, then starts the exact version from PyPI via uvx.
Only after those checks pass does it publish server.json to the MCP Registry
and verify the active version, package and transport.

## Recover a failed release

Use **Re-run failed jobs** on the original release run within the 14-day
artifact retention period. This preserves successful steps in earlier jobs
and reuses the tested files. Manual dispatch always rehearses.

If PyPI is already verified, retry only the failed Registry stage and its
dependents. Existing PyPI filenames are skipped and checked against the build.
A hash mismatch stops publication. Investigate before proceeding. If the
published files need changes, use a new version. Never move the old tag.
