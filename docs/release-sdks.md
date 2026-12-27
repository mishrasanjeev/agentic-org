# Publishing the SDKs

Version is bumped in-repo by the PR that ships the API change; the
actual PyPI / npm publish is a separate manual step (needs
credentials, should not live in CI without a release-gating flow).

## Current release targets

- Python SDK + CLI release target: `agenticorg==0.6.0` (previous: `0.5.0`). The root
  AgenticOrg package also includes `sdk/agenticorg` and exposes the
  direct `agenticorg` CLI so `pip install agenticorg` works for shell
  users, coding tools, VS Code tasks, CI, and runbooks.
  PyPI `agenticorg` remains the lightweight SDK+CLI artifact built from
  `sdk/`; do not upload the root/full-platform wheel to PyPI under the same
  package name.
- TypeScript SDK release target: `agenticorg-sdk@0.6.0` (previous: `0.5.0`). The scoped package
  `@agenticorg/sdk` is not currently published.
- MCP server npm package: `agenticorg-mcp-server@5.3.0` (previous: `5.2.0`).
- MCP registry server: `io.github.mishrasanjeev/agenticorg@5.3.0`.

These are source release targets, not evidence of publication. Verify each
registry independently. The MCP major bump is required because `run_agent`
and `deploy_agent` now require `company_id`; 4.x saved arguments need updating.

## Python SDK (PyPI)

**Prereqs:** `pip install build twine`. PyPI token in `~/.pypirc`.

The SDK source lives under `sdk/agenticorg`. It is also included in
the root wheel so local/full-platform installs expose the same direct
CLI entrypoint as the SDK package.

```bash
cd sdk
rm -rf dist
python -m build
twine check dist/*
twine upload dist/*
```

**Verify:**

```bash
pip install --upgrade agenticorg
python -c "import agenticorg; print(agenticorg.__version__)"
# expect the version from sdk/agenticorg/__init__.py
agenticorg --help
```

The `__version__` in `sdk/agenticorg/__init__.py` must match
`version` in `sdk/pyproject.toml`. CHANGELOG.md under `sdk/` is the
release-notes source; keep the top entry dated.

## Root package CLI check (local/container/internal only)

The root/full-platform wheel is allowed for local, container, and internal
installs so full-platform checkouts expose the same `agenticorg` CLI as the
published SDK. It is **not** the PyPI release artifact while the SDK package
also owns the `agenticorg` distribution name.

Before cutting a root/full-platform wheel for internal use, verify both console
scripts land from the root package metadata:

```bash
python -m build
python -m pip install --force-reinstall --no-deps dist/agenticorg-*.whl
agenticorg --help
agenticorg-bridge --help
```

Do not run `twine upload` from the repository root. Public PyPI publishes for
the `agenticorg` package must come from `sdk/` unless a release owner first
changes the package-name and version policy.

`pyproject.toml` must include `sdk/agenticorg` in
`tool.hatch.build.targets.wheel.packages` and expose:

```toml
[project.scripts]
agenticorg = "agenticorg.cli:main"
agenticorg-bridge = "bridge.cli:main"
```

## TypeScript SDK (npm)

**Prereqs:** `npm login` (or set `NODE_AUTH_TOKEN`).

```bash
cd sdk-ts
npm run build
npm publish --access public
```

**Verify:**

```bash
npm view agenticorg-sdk version
# expect the version from sdk-ts/package.json
```

## MCP server (npm + MCP registry)

**Two separate publishes.** An npm push does NOT propagate to the
MCP registry. They are independent stores, one for the artifact, one
for the discovery metadata. Both steps are required.

### Step 1 — publish the npm tarball

```bash
cd mcp-server
npm run build
npm publish --access public
```

### Step 2 — publish to registry.modelcontextprotocol.io

**Automated via GitHub Actions OIDC (recommended, no stored registry secret):**

[`.github/workflows/publish-mcp.yml`](../.github/workflows/publish-mcp.yml) validates both
`mcp-server/server.json` (`io.github.mishrasanjeev/agenticorg`) and
`mcp-server/shopping/server.json` (`io.github.mishrasanjeev/agenticorg-shopping`) on every
PR touching `mcp-server/**`, and publishes both via GitHub Actions OIDC
(`mcp-publisher login github-oidc` + `mcp-publisher publish --skip-existing`) using a
pinned, Sigstore-verified `mcp-publisher` binary:

```bash
# Trigger manually on main after npm is live (or set publish_npm=true when NPM_TOKEN is configured):
gh workflow run publish-mcp.yml --ref main \
  -f publish_npm=false \
  -f publish_stdio_registry=true \
  -f publish_shopping_registry=true

# Or push a release tag (runs npm publish if NPM_TOKEN is configured and not yet live, then publishes both MCP registry entries):
git tag mcp-v5.3.0
git push origin mcp-v5.3.0
```

**Manual local CLI fallback (interactive GitHub device-flow OAuth):**

Install `mcp-publisher` CLI once per machine. PowerShell:

```powershell
$arch = if ([System.Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture -eq "Arm64") { "arm64" } else { "amd64" }
Invoke-WebRequest -Uri "https://github.com/modelcontextprotocol/registry/releases/latest/download/mcp-publisher_windows_$arch.tar.gz" -OutFile mcp-publisher.tar.gz
tar xf mcp-publisher.tar.gz mcp-publisher.exe
```

Then from `mcp-server/` (and optionally `mcp-server/shopping/`):

```bash
mcp-publisher validate       # catch schema failures (desc <=100 chars, etc.)
mcp-publisher login github   # device-flow OAuth, needs the GitHub account
                             # that owns the `io.github.<user>/*` namespace
mcp-publisher publish        # pushes server.json to the registry
```

The registry validates `description` length (<=100 chars), `version`,
`packages[].version`, and the `$schema` URL. `scripts/consistency_sweep.py`
catches the description-length constraint locally so a preflight fails
instead of a `mcp-publisher validate` later.

### Lockstep rule

`mcp-server/package.json.version`, `mcp-server/server.json.version`,
`mcp-server/server.json.packages[0].version`, and
`mcp-server/shopping/server.json.version` must always move together. Both
`scripts/consistency_sweep.py` and `.github/workflows/publish-mcp.yml` fail if
any drifts.

## Version policy

- Major bump when the wire contract breaks (e.g. field removed).
- Minor bump when a new field is added (backward-compatible) — this
  is what PR-A shipped (canonical `AgentRunResult`).
- Patch bump for bugfix-only changes.

SDK versions track the server's wire contract, not the app version.
Release `0.4.0` adds the current knowledge/OCR, voice, RPA, local bridge,
commerce runtime resources, A2A v1 seller access and machine-safe case methods.
Agent-type execution requires an explicit company context accepted by the
backend. MCP `5.0.0` also introduces that requirement in its tool input schemas.
What matters is that the SDK can parse what the deployed server emits.

## Drift guard

`scripts/consistency_sweep.py` does NOT currently cross-check SDK
versions with published registry versions. Add it to the sweep's
future-checks list only when there's tooling that can query PyPI /
npm cheaply enough not to slow the preflight gate.
