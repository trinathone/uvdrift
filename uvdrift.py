#!/usr/bin/env python3
"""uvdrift: show how pinned uv tools drifted in their cached environments.

Pinning a tool launched with uvx does not pin its transitive dependencies.
uv re-resolves them from PyPI whenever it rebuilds the cached environment,
so the same pinned tool can run different code over time. uvdrift reads the
environments already on disk and reports, package by package and build by
build, what changed.

Sources scanned (all read-only, nothing is imported or executed):
  <cache>/environments-v2/<group>/<build>/   uv cache (also environments-v1)
  <home>/.local/share/uv/tools/<tool>/       uv tool environments
  <home>/.local/pipx/venvs/<tool>/           pipx environments

Each environment is inventoried from lib/python*/site-packages/*.dist-info.
Builds are grouped by their parent group directory and ordered by mtime.

Python 3.9+, standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import glob
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

__version__ = "0.1.0"

# Normalized (lowercase, "-" only) names of packages whose drift is HIGH.
SENSITIVE = frozenset(
    {
        "cryptography",
        "pyjwt",
        "certifi",
        "requests",
        "urllib3",
        "httpx",
        "mcp",
        "pydantic",
        "aiohttp",
        "setuptools",
        "pip",
        "wheel",
        "idna",
        "charset-normalizer",
        "oauthlib",
        "pyopenssl",
    }
)

HIGH = "HIGH"
MEDIUM = "MEDIUM"
LOW = "LOW"

UV_CACHE_DIRS = ("environments-v2", "environments-v1")
UV_TOOLS_REL = os.path.join(".local", "share", "uv", "tools")
PIPX_VENVS_REL = (
    os.path.join(".local", "pipx", "venvs"),
    os.path.join(".local", "share", "pipx", "venvs"),
)

_NORMALIZE_RE = re.compile(r"[-_.]+")
_MAJOR_RE = re.compile(r"^(?:\d+!)?v?(\d+)")


@dataclass
class EnvBuild:
    """One environment directory and the packages found in it."""

    group: str
    path: str
    mtime: float
    packages: Dict[str, str] = field(default_factory=dict)

    @property
    def env_hash(self) -> str:
        return env_hash(self.packages)


@dataclass
class Group:
    """Builds that share a parent group directory (or one tool env)."""

    id: str
    source: str
    builds: List[EnvBuild] = field(default_factory=list)


@dataclass
class GroupAnalysis:
    """Drift summary for one group. severity is None for a single build."""

    group: str
    source: str
    build_count: int
    distinct_envs: int
    first_mtime: Optional[float]
    last_mtime: Optional[float]
    drifted: Dict[str, List[str]]
    added: Dict[str, str]
    removed: Dict[str, str]
    sensitive: List[str]
    major_bumps: List[str]
    severity: Optional[str]

    @property
    def span_seconds(self) -> float:
        if self.first_mtime is None or self.last_mtime is None:
            return 0.0
        return self.last_mtime - self.first_mtime


# ---------------------------------------------------------------- inventory


def normalize_name(name: str) -> str:
    """Lowercase and unify runs of "-", "_" and "." into a single "-"."""
    return _NORMALIZE_RE.sub("-", name.strip()).lower()


def env_hash(packages: Dict[str, str]) -> str:
    """Stable hash of the sorted name==version set."""
    text = "\n".join("%s==%s" % (n, v) for n, v in sorted(packages.items()))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def iso_utc(mtime: float) -> str:
    """UTC ISO timestamp (seconds precision) for an mtime."""
    dt = datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_metadata(path: str) -> Optional[Dict[str, str]]:
    """Read Name and Version from the header block of a METADATA file.

    Returns None when the file is unreadable or lacks either field.
    """
    found: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.rstrip("\r\n")
                if not line:
                    break  # end of headers, body is the long description
                key, sep, value = line.partition(":")
                if not sep:
                    continue
                key = key.strip().lower()
                if key in ("name", "version") and key not in found:
                    found[key] = value.strip()
                    if len(found) == 2:
                        break
    except OSError:
        return None
    if "name" in found and "version" in found and found["name"] and found["version"]:
        return found
    return None


def parse_dist_info_dirname(dirname: str) -> Optional[Dict[str, str]]:
    """Fallback: split 'name-1.2.3.dist-info' into name and version."""
    if not dirname.endswith(".dist-info"):
        return None
    stem = dirname[: -len(".dist-info")]
    name, sep, version = stem.rpartition("-")
    if not sep or not name or not version:
        return None
    return {"name": name, "version": version}


def inventory_site_packages(site_packages: str) -> Dict[str, str]:
    """Map normalized package name to version for one site-packages dir.

    METADATA wins; the directory name is the fallback. Unreadable entries
    are skipped. Names are processed in sorted order so a duplicate dist-info
    for the same package resolves deterministically (last one wins).
    """
    packages: Dict[str, str] = {}
    try:
        entries = sorted(os.listdir(site_packages))
    except OSError:
        return packages
    for entry in entries:
        if not entry.endswith(".dist-info"):
            continue
        full = os.path.join(site_packages, entry)
        if not os.path.isdir(full):
            continue
        info = parse_metadata(os.path.join(full, "METADATA"))
        if info is None:
            info = parse_dist_info_dirname(entry)
        if info is None:
            continue
        packages[normalize_name(info["name"])] = info["version"]
    return packages


def find_site_packages(env_dir: str) -> List[str]:
    """Site-packages dirs inside an environment (lib/python*, plus Lib)."""
    pattern = os.path.join(glob.escape(env_dir), "lib", "python*", "site-packages")
    found = sorted(glob.glob(pattern))
    windows = os.path.join(env_dir, "Lib", "site-packages")
    if os.path.isdir(windows):
        found.append(windows)
    return [p for p in found if os.path.isdir(p)]


def inventory_env(env_dir: str) -> Dict[str, str]:
    """Package map for an environment directory (empty if none found)."""
    packages: Dict[str, str] = {}
    for sp in find_site_packages(env_dir):
        packages.update(inventory_site_packages(sp))
    return packages


def _load_build(group_id: str, env_dir: str) -> Optional[EnvBuild]:
    """EnvBuild for env_dir, or None if it has no site-packages at all."""
    if not find_site_packages(env_dir):
        return None
    try:
        mtime = os.stat(env_dir).st_mtime
    except OSError:
        return None
    return EnvBuild(
        group=group_id, path=env_dir, mtime=mtime, packages=inventory_env(env_dir)
    )


def _subdirs(path: str, errors: Optional[List[str]] = None) -> List[str]:
    """Sorted real subdirectory names; records an error if unreadable."""
    try:
        names = sorted(os.listdir(path))
    except OSError as exc:
        if errors is not None:
            errors.append("cannot read %s: %s" % (path, exc.strerror or exc))
        return []
    return [n for n in names if os.path.isdir(os.path.join(path, n))]


# ---------------------------------------------------------------- discovery


def discover_uv_cache(
    cache_dir: str, errors: Optional[List[str]] = None
) -> List[Group]:
    """Groups from <cache>/environments-v2 and environments-v1.

    Layout is <cache>/<envs-dir>/<group>/<build>/. If a group directory is
    itself an environment (has site-packages), it becomes a one-build group.
    Missing environments dirs are fine; an unreadable one is reported.
    """
    groups: List[Group] = []
    for envs_name in UV_CACHE_DIRS:
        envs_dir = os.path.join(cache_dir, envs_name)
        if not os.path.isdir(envs_dir):
            continue
        for group_name in _subdirs(envs_dir, errors):
            group_dir = os.path.join(envs_dir, group_name)
            group = Group(id="uv-cache/%s/%s" % (envs_name, group_name), source="uv-cache")
            if find_site_packages(group_dir):
                build = _load_build(group.id, group_dir)
                if build is not None:
                    group.builds.append(build)
            else:
                for build_name in _subdirs(group_dir, errors):
                    build = _load_build(group.id, os.path.join(group_dir, build_name))
                    if build is not None:
                        group.builds.append(build)
            if group.builds:
                group.builds.sort(key=lambda b: (b.mtime, b.path))
                groups.append(group)
    return groups


def _discover_tool_dir(
    tools_dir: str, source: str, errors: Optional[List[str]] = None
) -> List[Group]:
    groups: List[Group] = []
    if not os.path.isdir(tools_dir):
        return groups
    for tool in _subdirs(tools_dir, errors):
        group = Group(id="%s/%s" % (source, tool), source=source)
        build = _load_build(group.id, os.path.join(tools_dir, tool))
        if build is not None:
            group.builds.append(build)
            groups.append(group)
    return groups


def discover_tools(home: str, errors: Optional[List[str]] = None) -> List[Group]:
    """One single-build group per uv tool env and per pipx venv under home."""
    groups = _discover_tool_dir(os.path.join(home, UV_TOOLS_REL), "uv-tool", errors)
    for rel in PIPX_VENVS_REL:
        groups.extend(_discover_tool_dir(os.path.join(home, rel), "pipx", errors))
    return groups


def discover_all(
    cache_dir: str, home: str, errors: Optional[List[str]] = None
) -> List[Group]:
    """Every group from the uv cache, uv tools and pipx, sorted by id."""
    groups = discover_uv_cache(cache_dir, errors) + discover_tools(home, errors)
    groups.sort(key=lambda g: g.id)
    return groups


# ----------------------------------------------------------------- analysis


def major_of(version: str) -> Optional[int]:
    """Leading major number of a version string, or None if not numeric."""
    m = _MAJOR_RE.match(version.strip())
    return int(m.group(1)) if m else None


def is_major_bump(old: str, new: str) -> bool:
    """True if the major component went up from old to new."""
    a, b = major_of(old), major_of(new)
    return a is not None and b is not None and b > a


def analyze_group(group: Group) -> GroupAnalysis:
    """Compute drift for one group.

    drifted: packages with more than one version across builds, versions in
    first-seen order by build mtime. added/removed compare the oldest build
    with the newest. Severity: HIGH for a drifted sensitive package or any
    major bump; MEDIUM for other version drift, added/removed packages, or
    differing environments; LOW for several builds with no drift; None for a
    single build or an empty group.
    """
    builds = sorted(group.builds, key=lambda b: (b.mtime, b.path))
    count = len(builds)
    if count == 0:
        return GroupAnalysis(
            group=group.id, source=group.source, build_count=0, distinct_envs=0,
            first_mtime=None, last_mtime=None, drifted={}, added={}, removed={},
            sensitive=[], major_bumps=[], severity=None,
        )

    distinct = len({b.env_hash for b in builds})

    seen: Dict[str, List[str]] = {}
    for build in builds:
        for name, version in build.packages.items():
            versions = seen.setdefault(name, [])
            if version not in versions:
                versions.append(version)
    drifted = {n: v for n, v in sorted(seen.items()) if len(v) > 1}

    oldest, newest = builds[0].packages, builds[-1].packages
    added = {n: newest[n] for n in sorted(newest) if n not in oldest}
    removed = {n: oldest[n] for n in sorted(oldest) if n not in newest}

    sensitive = [n for n in drifted if n in SENSITIVE]
    major_bumps = [
        n
        for n, versions in drifted.items()
        if any(is_major_bump(a, b) for a, b in zip(versions, versions[1:]))
    ]

    severity: Optional[str]
    if count < 2:
        severity = None
    elif sensitive or major_bumps:
        severity = HIGH
    elif drifted or added or removed or distinct > 1:
        severity = MEDIUM
    else:
        severity = LOW

    return GroupAnalysis(
        group=group.id,
        source=group.source,
        build_count=count,
        distinct_envs=distinct,
        first_mtime=builds[0].mtime,
        last_mtime=builds[-1].mtime,
        drifted=drifted,
        added=added,
        removed=removed,
        sensitive=sensitive,
        major_bumps=major_bumps,
        severity=severity,
    )


def analyze_all(groups: List[Group]) -> List[GroupAnalysis]:
    """Analyses for every group, sorted by group id."""
    return [analyze_group(g) for g in sorted(groups, key=lambda g: g.id)]


# ----------------------------------------------------------------- baseline

BASELINE_FORMAT = 1

# group id -> {"changed": {name: [old, new]}, "added": {...}, "removed": {...}}
Changes = Dict[str, Dict[str, Dict[str, Any]]]


class BaselineError(Exception):
    """The baseline file is unreadable or not a uvdrift baseline."""


def newest_packages(groups: List[Group]) -> Dict[str, Dict[str, str]]:
    """Package map of the newest build for each group, keyed by group id."""
    out: Dict[str, Dict[str, str]] = {}
    for group in groups:
        if not group.builds:
            continue
        newest = max(group.builds, key=lambda b: (b.mtime, b.path))
        out[group.id] = dict(sorted(newest.packages.items()))
    return dict(sorted(out.items()))


def write_baseline(path: str, groups: List[Group]) -> None:
    """Record the newest build of every group as a JSON baseline file.

    Raises OSError if the file cannot be written.
    """
    data = {
        "format": BASELINE_FORMAT,
        "tool": "uvdrift",
        "groups": {
            gid: {"packages": pkgs} for gid, pkgs in newest_packages(groups).items()
        },
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")


def load_baseline(path: str) -> Dict[str, Dict[str, str]]:
    """Read a baseline file into {group id: package map}.

    Raises BaselineError for unreadable files, bad JSON or the wrong shape.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise BaselineError("cannot read baseline %s: %s" % (path, exc.strerror or exc))
    except ValueError as exc:
        raise BaselineError("baseline %s is not valid JSON: %s" % (path, exc))
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, dict):
        raise BaselineError("baseline %s has no 'groups' object" % path)
    result: Dict[str, Dict[str, str]] = {}
    for gid, entry in groups.items():
        pkgs = entry.get("packages") if isinstance(entry, dict) else None
        if not isinstance(pkgs, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in pkgs.items()
        ):
            raise BaselineError("baseline %s: bad package map for %s" % (path, gid))
        result[gid] = dict(pkgs)
    return result


def compare_baseline(
    baseline: Dict[str, Dict[str, str]], current: Dict[str, Dict[str, str]]
) -> Changes:
    """Changed, added and removed packages per group, newest build vs baseline.

    Only groups with a difference appear. A group missing from the baseline
    counts as all packages added; one missing now counts as all removed.
    """
    changes: Changes = {}
    for gid in sorted(set(baseline) | set(current)):
        old, new = baseline.get(gid, {}), current.get(gid, {})
        changed = {n: [old[n], new[n]] for n in sorted(old) if n in new and old[n] != new[n]}
        added = {n: new[n] for n in sorted(new) if n not in old}
        removed = {n: old[n] for n in sorted(old) if n not in new}
        if changed or added or removed:
            changes[gid] = {"changed": changed, "added": added, "removed": removed}
    return changes


# ------------------------------------------------------------------- report


def _plural(n: int, word: str) -> str:
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def _severity_counts(analyses: List[GroupAnalysis]) -> Dict[str, int]:
    counts = {HIGH: 0, MEDIUM: 0, LOW: 0, "clean": 0}
    for a in analyses:
        counts[a.severity or "clean"] += 1
    return counts


def _scan_header(analyses: List[GroupAnalysis]) -> str:
    counts = _severity_counts(analyses)
    return "uvdrift %s: %s, %s, %d HIGH, %d MEDIUM, %d LOW, %d clean" % (
        __version__,
        _plural(len(analyses), "group"),
        _plural(sum(a.build_count for a in analyses), "build"),
        counts[HIGH], counts[MEDIUM], counts[LOW], counts["clean"],
    )


def _baseline_header(current: Dict[str, Dict[str, str]], changes: Changes) -> str:
    return "uvdrift %s: baseline compare, %s, %d changed" % (
        __version__, _plural(len(current), "group"), len(changes),
    )


def _detail_lines(
    changed: Dict[str, List[str]], added: Dict[str, str], removed: Dict[str, str]
) -> List[str]:
    lines = ["  %s: %s" % (n, " -> ".join(v)) for n, v in changed.items()]
    lines += ["  added: %s==%s" % (n, v) for n, v in added.items()]
    lines += ["  removed: %s==%s" % (n, v) for n, v in removed.items()]
    return lines


def format_scan_text(
    analyses: List[GroupAnalysis], cache_dir: str, home: str, quiet: bool = False
) -> str:
    """Text report for a scan. cache_dir and home are shown as given."""
    header = _scan_header(analyses)
    if quiet:
        return header
    lines = [header, "cache: %s" % cache_dir, "home: %s" % home]
    for a in analyses:
        if a.severity is None:
            continue
        lines.append("")
        lines.append("[%s] %s" % (a.severity, a.group))
        lines.append(
            "  builds: %d, distinct envs: %d, span: %s to %s"
            % (
                a.build_count,
                a.distinct_envs,
                iso_utc(a.first_mtime or 0.0),
                iso_utc(a.last_mtime or 0.0),
            )
        )
        lines += _detail_lines(a.drifted, a.added, a.removed)
    clean = [a for a in analyses if a.severity is None]
    if clean:
        lines.append("")
        lines.append("clean single-build groups: %d" % len(clean))
        lines += ["  %s" % a.group for a in clean]
    return "\n".join(lines)


def format_baseline_text(
    current: Dict[str, Dict[str, str]],
    changes: Changes,
    baseline_path: str,
    cache_dir: str,
    home: str,
    quiet: bool = False,
) -> str:
    header = _baseline_header(current, changes)
    if quiet:
        return header
    lines = [header, "cache: %s" % cache_dir, "home: %s" % home,
             "baseline: %s" % baseline_path]
    for gid, change in changes.items():
        lines.append("")
        lines.append("[CHANGED] %s" % gid)
        lines += _detail_lines(change["changed"], change["added"], change["removed"])
    return "\n".join(lines)


def analysis_to_dict(a: GroupAnalysis) -> Dict[str, Any]:
    return {
        "group": a.group,
        "source": a.source,
        "severity": a.severity,
        "builds": a.build_count,
        "distinct_envs": a.distinct_envs,
        "first_build": iso_utc(a.first_mtime) if a.first_mtime is not None else None,
        "last_build": iso_utc(a.last_mtime) if a.last_mtime is not None else None,
        "drifted": a.drifted,
        "added": a.added,
        "removed": a.removed,
        "sensitive": a.sensitive,
        "major_bumps": a.major_bumps,
    }


def scan_json(analyses: List[GroupAnalysis], cache_dir: str, home: str) -> str:
    counts = _severity_counts(analyses)
    data = {
        "tool": "uvdrift",
        "version": __version__,
        "mode": "scan",
        "cache_dir": cache_dir,
        "home": home,
        "summary": {
            "groups": len(analyses),
            "builds": sum(a.build_count for a in analyses),
            "high": counts[HIGH],
            "medium": counts[MEDIUM],
            "low": counts[LOW],
            "clean": counts["clean"],
        },
        "groups": [analysis_to_dict(a) for a in analyses],
    }
    return json.dumps(data, indent=2, sort_keys=True)


def baseline_json(
    current: Dict[str, Dict[str, str]],
    changes: Changes,
    baseline_path: str,
    cache_dir: str,
    home: str,
) -> str:
    data = {
        "tool": "uvdrift",
        "version": __version__,
        "mode": "baseline",
        "baseline": baseline_path,
        "cache_dir": cache_dir,
        "home": home,
        "summary": {"groups": len(current), "changed": len(changes)},
        "groups": [dict(group=gid, **change) for gid, change in changes.items()],
    }
    return json.dumps(data, indent=2, sort_keys=True)


def scan_exit_code(analyses: List[GroupAnalysis], strict: bool) -> int:
    """1 for any HIGH or MEDIUM group, or LOW when strict; else 0."""
    failing = {HIGH, MEDIUM, LOW} if strict else {HIGH, MEDIUM}
    return 1 if any(a.severity in failing for a in analyses) else 0


# ---------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="uvdrift",
        description="Show how pinned uv tools drifted in their cached environments.",
        epilog="Exit codes: 0 clean, 1 findings, 2 usage or unreadable input.",
    )
    p.add_argument("command", nargs="?", default="scan", choices=["scan"],
                   help="scan the environments on disk (default)")
    p.add_argument("--home", default=None, help="home dir for uv tools and pipx (default: ~)")
    p.add_argument("--cache-dir", default=None,
                   help="uv cache dir (default: ~/.cache/uv)")
    p.add_argument("--json", action="store_true", help="print JSON instead of text")
    p.add_argument("--quiet", action="store_true", help="print the summary line only")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 for LOW groups too (multiple builds, no drift)")
    p.add_argument("--baseline", metavar="FILE",
                   help="compare the newest build per group against FILE")
    p.add_argument("--write-baseline", metavar="FILE",
                   help="record the newest build per group in FILE")
    p.add_argument("--version", action="version", version="uvdrift " + __version__)
    return p


def _fail(message: str) -> int:
    print("uvdrift: error: %s" % message, file=sys.stderr)
    return 2


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.baseline and args.write_baseline:
        return _fail("--baseline and --write-baseline cannot be used together")

    # An explicitly given path that does not exist is a usage error, so a
    # typo cannot silently scan nothing. The defaults may be absent: a
    # machine with no uv cache is simply clean.
    for label, given in (("cache dir", args.cache_dir), ("home", args.home)):
        if given is not None and not os.path.isdir(os.path.expanduser(given)):
            return _fail("%s is not a directory: %s" % (label, given))
    args.cache_dir = args.cache_dir or "~/.cache/uv"
    args.home = args.home or "~"
    cache_dir = os.path.expanduser(args.cache_dir)
    home = os.path.expanduser(args.home)

    baseline: Optional[Dict[str, Dict[str, str]]] = None
    if args.baseline:
        try:
            baseline = load_baseline(args.baseline)
        except BaselineError as exc:
            return _fail(str(exc))

    errors: List[str] = []
    groups = discover_all(cache_dir, home, errors)
    if errors:
        return _fail("; ".join(errors))

    if args.write_baseline:
        try:
            write_baseline(args.write_baseline, groups)
        except OSError as exc:
            return _fail("cannot write baseline %s: %s" % (args.write_baseline, exc.strerror or exc))

    if baseline is not None:
        current = newest_packages(groups)
        changes = compare_baseline(baseline, current)
        if args.json:
            print(baseline_json(current, changes, args.baseline, args.cache_dir, args.home))
        else:
            print(format_baseline_text(
                current, changes, args.baseline, args.cache_dir, args.home, args.quiet))
        return 1 if changes else 0

    analyses = analyze_all(groups)
    if args.json:
        print(scan_json(analyses, args.cache_dir, args.home))
    else:
        print(format_scan_text(analyses, args.cache_dir, args.home, args.quiet))
    if args.write_baseline:
        print("uvdrift: baseline written to %s" % args.write_baseline, file=sys.stderr)
        return 0
    return scan_exit_code(analyses, args.strict)


if __name__ == "__main__":
    sys.exit(main())
