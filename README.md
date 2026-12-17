# uvdrift

Show how a pinned uv tool already drifted in its cached environments, package by package and build by build.

Single-file, standard-library Python 3.9+. It is read-only: it never executes or imports the packages it inventories, and it makes no network calls.

## The pain

Pinning an MCP server or CLI tool launched with `uvx` does not pin its transitive dependencies. uv re-resolves them from PyPI whenever it rebuilds the cached environment, so the same pinned tool silently runs different code over time.

Corelight measured this ([MCP server supply chain risk](https://corelight.com/blog/mcp-server-supply-chain-risk), Nov 10, updated Dec 2, 2026): one pinned MCP server ran 15 distinct dependency sets across 19 cached builds over five weeks. 23 of its 69 packages changed versions, including cryptography and PyJWT (four versions). 23 of 35 reviewed MCP servers had a recommended install that re-resolves fresh.

The delivery channel is real. On Dec 10, 2026, unpinned `uvx` configs for zotero-mcp-server auto-pulled the malicious 0.18.1.

## The gap

Config auditors (mcp-audit-kit, @miaggy/mcp-audit, mcp-inventory) flag unpinned runners in your config files. None of them read the cached environments on disk to show that a pinned tool already drifted. uv itself has no drift report for `environments-v2`. uvdrift reads what is actually there.

## What it checks

| Source | Location |
| --- | --- |
| uv cache environments | `<cache>/environments-v2/<group>/<build>/`, and `environments-v1` if present |
| uv tool envs | `~/.local/share/uv/tools/<tool>/` |
| pipx venvs | `~/.local/pipx/venvs/<tool>/` |

Packages are inventoried from `lib/python*/site-packages/*.dist-info` (METADATA name and version, falling back to the directory name). Builds are grouped by parent group directory and ordered by mtime. Per group it reports:

- **drift**: packages with more than one version across builds, versions in first-seen order
- **added / removed**: packages that differ between the oldest and newest build
- **distinct env count**: unique name==version sets, hashed
- build count and time span (UTC, from mtime)

Severity:

| Level | Rule |
| --- | --- |
| HIGH | a sensitive package drifted (cryptography, pyjwt, certifi, requests, urllib3, httpx, mcp, pydantic, aiohttp, setuptools, pip, wheel, idna, charset-normalizer, oauthlib, pyopenssl), or a major version bump on any package |
| MEDIUM | other version drift, or added/removed packages |
| LOW | multiple builds, no drift (informational; fails only with `--strict`) |

Single-build groups are clean inventory and appear only in the summary.

## Demo

The fixtures ship with whatever mtimes your checkout gave them. Set them explicitly so the demo is reproducible:

```
touch -d 2026-11-01 fixtures/cache/environments-v2/aaaa1111/build-1 fixtures/cache/environments-v2/bbbb2222/build-1
touch -d 2026-11-10 fixtures/cache/environments-v2/aaaa1111/build-2
touch -d 2026-11-20 fixtures/cache/environments-v2/aaaa1111/build-3
```

Scan:

```
python3 uvdrift.py --cache-dir fixtures/cache --home fixtures/home
```

```
uvdrift 0.1.0: 4 groups, 6 builds, 1 HIGH, 0 MEDIUM, 0 LOW, 3 clean
cache: fixtures/cache
home: fixtures/home

[HIGH] uv-cache/environments-v2/aaaa1111
  builds: 3, distinct envs: 3, span: 2026-11-01T00:00:00Z to 2026-11-20T00:00:00Z
  certifi: 2026.10.23 -> 2026.11.20
  cryptography: 50.0.2 -> 51.0.0 -> 51.0.1
  httpx: 0.28.1 -> 0.29.0
  added: anyio==4.0.0

clean single-build groups: 3
  pipx/pipx-demo
  uv-cache/environments-v2/bbbb2222
  uv-tool/demo-tool
```

Exit code 1.

Baseline: record the current state, then compare against it.

```
python3 uvdrift.py --cache-dir fixtures/cache --home fixtures/home --write-baseline baseline.json
python3 uvdrift.py --cache-dir fixtures/cache --home fixtures/home --baseline baseline.json
```

```
uvdrift 0.1.0: baseline compare, 4 groups, 0 changed
cache: fixtures/cache
home: fixtures/home
baseline: baseline.json
```

Exit code 0.

## Baseline workflow

1. Run a scan and review the historical drift.
2. `--write-baseline FILE` records the newest build of every group.
3. Later, `--baseline FILE` compares the current newest build per group against it. Changed, added and removed packages are findings (exit 1). If nothing changed it exits 0, even when historical drift exists, because that drift was already reviewed.

## Usage

Run with no arguments to scan `~/.cache/uv` and `~`.

```
python3 uvdrift.py [scan] [options]
```

| Flag | Effect |
| --- | --- |
| `--cache-dir DIR` | uv cache dir (default `~/.cache/uv`) |
| `--home DIR` | home dir for uv tools and pipx (default `~`) |
| `--json` | print JSON instead of text |
| `--quiet` | print the summary line only |
| `--strict` | exit 1 for LOW groups too |
| `--baseline FILE` | compare the newest build per group against FILE |
| `--write-baseline FILE` | record the newest build per group in FILE |
| `--version` | print the version |

`--baseline` and `--write-baseline` cannot be combined. Output is deterministic and sorted.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | clean (or baseline unchanged, or baseline written) |
| 1 | findings (HIGH or MEDIUM; LOW too with `--strict`; any baseline change) |
| 2 | usage error or unreadable input |

## Limits

- The uv cache layout is an internal detail and may change. If `environments-v2` moves, uvdrift stops seeing it.
- Drift is not proof of compromise. Most drift is routine re-resolution; it tells you where to look.
- `uv cache prune` can delete old builds, so absence of drift is not proof that none happened.
- Build order comes from directory mtime, which anything that touches the directory can change.

## Tests

```
python3 -m unittest discover -s tests
```

## License

MIT
