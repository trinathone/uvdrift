"""Tests for uvdrift. Run from the repo root: python3 -m unittest discover tests"""

import contextlib
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import uvdrift  # noqa: E402

FIXTURES = os.path.join(ROOT, "fixtures")
FIXTURE_CACHE = os.path.join(FIXTURES, "cache")
EMPTY_CACHE = os.path.join(FIXTURES, "empty-cache")
FIXTURE_HOME = os.path.join(FIXTURES, "home")

GROUP_A = "uv-cache/environments-v2/aaaa1111"
GROUP_B = "uv-cache/environments-v2/bbbb2222"


def epoch(year, month, day):
    dt = datetime.datetime(year, month, day, tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def run_cli(*argv):
    """Run uvdrift.main; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = uvdrift.main(list(argv))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def make_dist_info(site_packages, dirname, metadata=None):
    """Create <dirname>/METADATA (or only the dir when metadata is None)."""
    path = os.path.join(site_packages, dirname)
    os.makedirs(path)
    if metadata is not None:
        with open(os.path.join(path, "METADATA"), "w", encoding="utf-8") as fh:
            fh.write(metadata)


def make_build(base, packages, mtime=None):
    """Create a fake environment at base with name->version dist-info dirs."""
    sp = os.path.join(base, "lib", "python3.12", "site-packages")
    os.makedirs(sp)
    for name, version in packages.items():
        make_dist_info(
            sp,
            "%s-%s.dist-info" % (name.replace("-", "_"), version),
            "Metadata-Version: 2.1\nName: %s\nVersion: %s\n" % (name, version),
        )
    if mtime is not None:
        os.utime(base, (mtime, mtime))
    return sp


def fixture_group(analyses, group_id):
    return next(a for a in analyses if a.group == group_id)


class FixtureTestCase(unittest.TestCase):
    """Sets deterministic mtimes on the committed fixture builds."""

    def setUp(self):
        envs = os.path.join(FIXTURE_CACHE, "environments-v2")
        self.t1 = epoch(2026, 11, 1)
        self.t2 = epoch(2026, 11, 10)
        self.t3 = epoch(2026, 11, 20)
        for build, t in (("build-1", self.t1), ("build-2", self.t2), ("build-3", self.t3)):
            os.utime(os.path.join(envs, "aaaa1111", build), (t, t))
        os.utime(os.path.join(envs, "bbbb2222", "build-1"), (self.t1, self.t1))
        self.tmp = tempfile.mkdtemp(prefix="uvdrift-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.empty_home = os.path.join(self.tmp, "home")
        os.makedirs(self.empty_home)

    def scan_args(self, *extra):
        return ("--cache-dir", FIXTURE_CACHE, "--home", self.empty_home) + extra

    def analyses(self):
        groups = uvdrift.discover_all(FIXTURE_CACHE, self.empty_home)
        return uvdrift.analyze_all(groups)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="uvdrift-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_inventory_reads_metadata_from_fixture(self):
        env = os.path.join(FIXTURE_CACHE, "environments-v2", "aaaa1111", "build-1")
        self.assertEqual(
            uvdrift.inventory_env(env),
            {
                "cryptography": "50.0.2",
                "certifi": "2026.10.23",
                "httpx": "0.28.1",
                "mcp": "1.0.0",
            },
        )

    def test_normalize_name(self):
        self.assertEqual(uvdrift.normalize_name("Charset_Normalizer"), "charset-normalizer")
        self.assertEqual(uvdrift.normalize_name("zope.interface"), "zope-interface")
        self.assertEqual(uvdrift.normalize_name("A--B__C..D"), "a-b-c-d")

    def test_inventory_normalizes_names_from_metadata(self):
        sp = os.path.join(self.tmp, "sp")
        os.makedirs(sp)
        make_dist_info(
            sp,
            "Charset_Normalizer-3.3.2.dist-info",
            "Metadata-Version: 2.1\nName: Charset_Normalizer\nVersion: 3.3.2\n",
        )
        self.assertEqual(uvdrift.inventory_site_packages(sp), {"charset-normalizer": "3.3.2"})

    def test_metadata_wins_over_dirname(self):
        sp = os.path.join(self.tmp, "sp")
        os.makedirs(sp)
        make_dist_info(
            sp,
            "foo-1.0.0.dist-info",
            "Name: Foo\nVersion: 2.0.0\n",
        )
        self.assertEqual(uvdrift.inventory_site_packages(sp), {"foo": "2.0.0"})

    def test_dirname_fallback_when_metadata_missing(self):
        sp = os.path.join(self.tmp, "sp")
        os.makedirs(sp)
        make_dist_info(sp, "typing_extensions-4.12.2.dist-info", None)
        self.assertEqual(uvdrift.inventory_site_packages(sp), {"typing-extensions": "4.12.2"})

    def test_dirname_fallback_when_metadata_lacks_version(self):
        sp = os.path.join(self.tmp, "sp")
        os.makedirs(sp)
        make_dist_info(sp, "bar-0.3.1.dist-info", "Metadata-Version: 2.1\nName: bar\n")
        self.assertEqual(uvdrift.inventory_site_packages(sp), {"bar": "0.3.1"})

    def test_metadata_body_is_ignored(self):
        sp = os.path.join(self.tmp, "sp")
        os.makedirs(sp)
        make_dist_info(
            sp,
            "baz-1.0.dist-info",
            "Name: baz\nVersion: 1.0\n\nName: other\nVersion: 9.9\n",
        )
        self.assertEqual(uvdrift.inventory_site_packages(sp), {"baz": "1.0"})

    def test_parse_dist_info_dirname_rejects_bad_names(self):
        self.assertIsNone(uvdrift.parse_dist_info_dirname("nodash.dist-info"))
        self.assertIsNone(uvdrift.parse_dist_info_dirname("foo-1.0.egg-info"))
        self.assertEqual(
            uvdrift.parse_dist_info_dirname("foo_bar-1.0.dist-info"),
            {"name": "foo_bar", "version": "1.0"},
        )

    def test_non_dist_info_entries_are_skipped(self):
        sp = os.path.join(self.tmp, "sp")
        os.makedirs(os.path.join(sp, "somepkg"))
        with open(os.path.join(sp, "stray-1.0.dist-info"), "w") as fh:
            fh.write("a file, not a directory")
        self.assertEqual(uvdrift.inventory_site_packages(sp), {})


class DriftTests(FixtureTestCase):
    def test_discovers_both_fixture_groups(self):
        ids = [a.group for a in self.analyses()]
        self.assertEqual(ids, [GROUP_A, GROUP_B])

    def test_builds_ordered_by_mtime_oldest_first(self):
        groups = uvdrift.discover_all(FIXTURE_CACHE, self.empty_home)
        group = next(g for g in groups if g.id == GROUP_A)
        names = [os.path.basename(b.path) for b in group.builds]
        self.assertEqual(names, ["build-1", "build-2", "build-3"])

    def test_mtime_decides_order_not_name(self):
        envs = os.path.join(FIXTURE_CACHE, "environments-v2", "aaaa1111")
        os.utime(os.path.join(envs, "build-1"), (self.t3 + 100, self.t3 + 100))
        groups = uvdrift.discover_all(FIXTURE_CACHE, self.empty_home)
        group = next(g for g in groups if g.id == GROUP_A)
        names = [os.path.basename(b.path) for b in group.builds]
        self.assertEqual(names, ["build-2", "build-3", "build-1"])

    def test_drift_detected_with_version_order(self):
        a = fixture_group(self.analyses(), GROUP_A)
        self.assertEqual(
            a.drifted,
            {
                "certifi": ["2026.10.23", "2026.11.20"],
                "cryptography": ["50.0.2", "51.0.0", "51.0.1"],
                "httpx": ["0.28.1", "0.29.0"],
            },
        )
        self.assertNotIn("mcp", a.drifted)

    def test_version_order_follows_mtime_not_name(self):
        envs = os.path.join(FIXTURE_CACHE, "environments-v2", "aaaa1111")
        # Make build-1 the newest build; cryptography 50.0.2 is now seen last.
        os.utime(os.path.join(envs, "build-1"), (self.t3 + 100, self.t3 + 100))
        a = fixture_group(self.analyses(), GROUP_A)
        self.assertEqual(a.drifted["cryptography"], ["51.0.0", "51.0.1", "50.0.2"])

    def test_sensitive_package_drift_is_high(self):
        a = fixture_group(self.analyses(), GROUP_A)
        self.assertEqual(a.severity, uvdrift.HIGH)
        self.assertEqual(a.sensitive, ["certifi", "cryptography", "httpx"])

    def test_major_bump_detected_in_fixture(self):
        a = fixture_group(self.analyses(), GROUP_A)
        self.assertIn("cryptography", a.major_bumps)
        self.assertNotIn("certifi", a.major_bumps)

    def test_added_package(self):
        a = fixture_group(self.analyses(), GROUP_A)
        self.assertEqual(a.added, {"anyio": "4.0.0"})
        self.assertEqual(a.removed, {})

    def test_distinct_env_count_and_span(self):
        a = fixture_group(self.analyses(), GROUP_A)
        self.assertEqual(a.build_count, 3)
        self.assertEqual(a.distinct_envs, 3)
        self.assertEqual(a.first_mtime, self.t1)
        self.assertEqual(a.last_mtime, self.t3)
        self.assertEqual(a.span_seconds, self.t3 - self.t1)

    def test_single_build_group_is_clean(self):
        b = fixture_group(self.analyses(), GROUP_B)
        self.assertEqual(b.build_count, 1)
        self.assertEqual(b.distinct_envs, 1)
        self.assertIsNone(b.severity)
        self.assertEqual(b.drifted, {})

    def test_env_hash_ignores_order_and_tracks_versions(self):
        h1 = uvdrift.env_hash({"a": "1", "b": "2"})
        self.assertEqual(h1, uvdrift.env_hash({"b": "2", "a": "1"}))
        self.assertNotEqual(h1, uvdrift.env_hash({"a": "1", "b": "3"}))


class SeverityTests(unittest.TestCase):
    """Severity rules on synthetic groups built in a temp dir."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="uvdrift-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cache = os.path.join(self.tmp, "cache")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)

    def make_group(self, builds, group="g1"):
        base = os.path.join(self.cache, "environments-v2", group)
        for i, pkgs in enumerate(builds, start=1):
            t = epoch(2026, 12, i)
            make_build(os.path.join(base, "build-%d" % i), pkgs, t)

    def analysis(self):
        groups = uvdrift.discover_all(self.cache, self.home)
        self.assertEqual(len(groups), 1)
        return uvdrift.analyze_group(groups[0])

    def test_non_sensitive_minor_drift_is_medium(self):
        self.make_group([{"foo": "1.0.0"}, {"foo": "1.1.0"}])
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.MEDIUM)
        self.assertEqual(a.drifted, {"foo": ["1.0.0", "1.1.0"]})
        self.assertEqual(a.sensitive, [])
        self.assertEqual(a.major_bumps, [])

    def test_major_bump_on_non_sensitive_package_is_high(self):
        self.make_group([{"foo": "1.9.0"}, {"foo": "2.0.0"}])
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.HIGH)
        self.assertEqual(a.major_bumps, ["foo"])
        self.assertEqual(a.sensitive, [])

    def test_sensitive_minor_drift_is_high(self):
        self.make_group([{"requests": "2.31.0"}, {"requests": "2.32.0"}])
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.HIGH)
        self.assertEqual(a.sensitive, ["requests"])
        self.assertEqual(a.major_bumps, [])

    def test_sensitive_name_matched_after_normalization(self):
        self.make_group(
            [{"Charset_Normalizer": "3.3.0"}, {"Charset_Normalizer": "3.4.0"}]
        )
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.HIGH)
        self.assertEqual(a.sensitive, ["charset-normalizer"])

    def test_added_package_alone_is_medium(self):
        self.make_group([{"foo": "1.0.0"}, {"foo": "1.0.0", "bar": "0.1.0"}])
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.MEDIUM)
        self.assertEqual(a.added, {"bar": "0.1.0"})
        self.assertEqual(a.drifted, {})

    def test_removed_package_is_medium(self):
        self.make_group([{"foo": "1.0.0", "bar": "0.1.0"}, {"foo": "1.0.0"}])
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.MEDIUM)
        self.assertEqual(a.removed, {"bar": "0.1.0"})

    def test_identical_builds_are_low(self):
        self.make_group([{"foo": "1.0.0"}, {"foo": "1.0.0"}])
        a = self.analysis()
        self.assertEqual(a.severity, uvdrift.LOW)
        self.assertEqual(a.build_count, 2)
        self.assertEqual(a.distinct_envs, 1)

    def test_major_helpers(self):
        self.assertEqual(uvdrift.major_of("50.0.2"), 50)
        self.assertEqual(uvdrift.major_of("1!2.0"), 2)
        self.assertIsNone(uvdrift.major_of("dev"))
        self.assertTrue(uvdrift.is_major_bump("1.9", "2.0"))
        self.assertFalse(uvdrift.is_major_bump("2.0", "1.9"))
        self.assertFalse(uvdrift.is_major_bump("1.0", "1.5"))


class CliScanTests(FixtureTestCase):
    def test_scan_exit_1_on_fixture_cache(self):
        code, out, _ = run_cli(*self.scan_args())
        self.assertEqual(code, 1)
        self.assertIn("[HIGH] " + GROUP_A, out)
        self.assertIn("cryptography: 50.0.2 -> 51.0.0 -> 51.0.1", out)
        self.assertIn("added: anyio==4.0.0", out)
        self.assertIn("builds: 3, distinct envs: 3", out)
        self.assertIn("span: 2026-11-01T00:00:00Z to 2026-11-20T00:00:00Z", out)
        self.assertIn("clean single-build groups: 1", out)
        self.assertIn(GROUP_B, out)

    def test_default_command_is_scan(self):
        code, _, _ = run_cli(*self.scan_args())
        code2, _, _ = run_cli("scan", *self.scan_args())
        self.assertEqual(code, code2)

    def test_output_is_deterministic(self):
        first = run_cli(*self.scan_args())
        second = run_cli(*self.scan_args())
        self.assertEqual(first, second)

    def test_quiet_prints_summary_line_only(self):
        code, out, _ = run_cli(*self.scan_args("--quiet"))
        self.assertEqual(code, 1)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("2 groups, 4 builds, 1 HIGH, 0 MEDIUM, 0 LOW, 1 clean", lines[0])

    def test_json_shape(self):
        code, out, _ = run_cli(*self.scan_args("--json"))
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["tool"], "uvdrift")
        self.assertEqual(data["mode"], "scan")
        self.assertEqual(
            data["summary"],
            {"groups": 2, "builds": 4, "high": 1, "medium": 0, "low": 0, "clean": 1},
        )
        self.assertEqual([g["group"] for g in data["groups"]], [GROUP_A, GROUP_B])
        a = data["groups"][0]
        for key in (
            "group", "source", "severity", "builds", "distinct_envs", "first_build",
            "last_build", "drifted", "added", "removed", "sensitive", "major_bumps",
        ):
            self.assertIn(key, a)
        self.assertEqual(a["severity"], "HIGH")
        self.assertEqual(a["source"], "uv-cache")
        self.assertEqual(a["first_build"], "2026-11-01T00:00:00Z")
        self.assertEqual(a["last_build"], "2026-11-20T00:00:00Z")
        self.assertEqual(a["added"], {"anyio": "4.0.0"})
        self.assertEqual(a["drifted"]["cryptography"], ["50.0.2", "51.0.0", "51.0.1"])
        self.assertIsNone(data["groups"][1]["severity"])

    def test_empty_cache_exit_0(self):
        code, out, _ = run_cli("--cache-dir", EMPTY_CACHE, "--home", self.empty_home)
        self.assertEqual(code, 0)
        self.assertIn("0 groups, 0 builds", out)

    def test_empty_cache_strict_still_exit_0(self):
        code, _, _ = run_cli("--cache-dir", EMPTY_CACHE, "--home", self.empty_home, "--strict")
        self.assertEqual(code, 0)

    def test_missing_explicit_cache_dir_exit_2(self):
        # An explicit path that does not exist is a typo, not a clean scan.
        missing = os.path.join(self.tmp, "nope")
        code, _, err = run_cli("--cache-dir", missing, "--home", self.empty_home)
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)

    def test_cache_dir_that_is_a_file_exit_2(self):
        path = os.path.join(self.tmp, "afile")
        with open(path, "w") as fh:
            fh.write("x")
        code, _, err = run_cli("--cache-dir", path, "--home", self.empty_home)
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)

    def test_no_em_dashes_in_output(self):
        _, out, _ = run_cli(*self.scan_args())
        self.assertNotIn(chr(0x2014), out)


class MissingCacheTests(FixtureTestCase):
    def test_unreadable_environments_dir_exit_2(self):
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("permission bits are not enforced for this user")
        cache = os.path.join(self.tmp, "cache")
        envs = os.path.join(cache, "environments-v2")
        os.makedirs(envs)
        os.chmod(envs, 0)
        self.addCleanup(os.chmod, envs, 0o700)
        code, _, err = run_cli("--cache-dir", cache, "--home", self.empty_home)
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_missing_baseline_file_exit_2(self):
        code, _, err = run_cli(
            *self.scan_args("--baseline", os.path.join(self.tmp, "absent.json"))
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot read baseline", err)


class ToolDiscoveryTests(FixtureTestCase):
    def test_uv_tool_and_pipx_discovered(self):
        code, out, _ = run_cli(
            "--cache-dir", EMPTY_CACHE, "--home", FIXTURE_HOME, "--json"
        )
        self.assertEqual(code, 0)
        data = json.loads(out)
        by_id = {g["group"]: g for g in data["groups"]}
        self.assertEqual(sorted(by_id), ["pipx/pipx-demo", "uv-tool/demo-tool"])
        self.assertEqual(by_id["uv-tool/demo-tool"]["source"], "uv-tool")
        self.assertEqual(by_id["pipx/pipx-demo"]["source"], "pipx")
        self.assertEqual(data["summary"]["clean"], 2)

    def test_tool_envs_inventory_versions(self):
        groups = uvdrift.discover_tools(FIXTURE_HOME)
        packages = {g.id: g.builds[0].packages for g in groups}
        self.assertEqual(packages["uv-tool/demo-tool"], {"demo-tool": "1.2.3"})
        self.assertEqual(packages["pipx/pipx-demo"], {"pipx-demo": "0.5.0"})

    def test_tools_listed_in_text_summary(self):
        _, out, _ = run_cli("--cache-dir", EMPTY_CACHE, "--home", FIXTURE_HOME)
        self.assertIn("clean single-build groups: 2", out)
        self.assertIn("uv-tool/demo-tool", out)
        self.assertIn("pipx/pipx-demo", out)

    def test_tools_and_cache_combined(self):
        code, out, _ = run_cli(
            "--cache-dir", FIXTURE_CACHE, "--home", FIXTURE_HOME, "--json"
        )
        self.assertEqual(code, 1)
        ids = [g["group"] for g in json.loads(out)["groups"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), 4)


class LowGroupTests(FixtureTestCase):
    def setUp(self):
        super().setUp()
        self.cache = os.path.join(self.tmp, "lowcache")
        base = os.path.join(self.cache, "environments-v2", "cccc3333")
        make_build(os.path.join(base, "build-1"), {"foo": "1.0.0", "bar": "2.0.0"}, self.t1)
        make_build(os.path.join(base, "build-2"), {"foo": "1.0.0", "bar": "2.0.0"}, self.t2)

    def test_low_group_exit_0(self):
        code, out, _ = run_cli("--cache-dir", self.cache, "--home", self.empty_home)
        self.assertEqual(code, 0)
        self.assertIn("[LOW] uv-cache/environments-v2/cccc3333", out)
        self.assertIn("1 LOW", out)

    def test_low_group_strict_exit_1(self):
        code, _, _ = run_cli(
            "--cache-dir", self.cache, "--home", self.empty_home, "--strict"
        )
        self.assertEqual(code, 1)

    def test_strict_does_not_change_high_result(self):
        code, _, _ = run_cli(*self.scan_args("--strict"))
        self.assertEqual(code, 1)


class BaselineTests(FixtureTestCase):
    def setUp(self):
        super().setUp()
        # Work on a copy so tests can change versions without touching fixtures.
        self.cache = os.path.join(self.tmp, "cache")
        shutil.copytree(FIXTURE_CACHE, self.cache)
        envs = os.path.join(self.cache, "environments-v2")
        for build, t in (("build-1", self.t1), ("build-2", self.t2), ("build-3", self.t3)):
            os.utime(os.path.join(envs, "aaaa1111", build), (t, t))
        os.utime(os.path.join(envs, "bbbb2222", "build-1"), (self.t1, self.t1))
        self.baseline = os.path.join(self.tmp, "baseline.json")

    def args(self, *extra):
        return ("--cache-dir", self.cache, "--home", self.empty_home) + extra

    def newest_sp(self):
        return os.path.join(
            self.cache, "environments-v2", "aaaa1111", "build-3",
            "lib", "python3.12", "site-packages",
        )

    def test_write_baseline_records_newest_build_per_group(self):
        code, _, err = run_cli(*self.args("--write-baseline", self.baseline))
        self.assertEqual(code, 0)
        self.assertIn("baseline written", err)
        with open(self.baseline) as fh:
            data = json.load(fh)
        self.assertEqual(data["tool"], "uvdrift")
        self.assertEqual(set(data["groups"]), {GROUP_A, GROUP_B})
        self.assertEqual(
            data["groups"][GROUP_A]["packages"],
            {
                "anyio": "4.0.0",
                "certifi": "2026.11.20",
                "cryptography": "51.0.1",
                "httpx": "0.29.0",
                "mcp": "1.0.0",
            },
        )
        self.assertEqual(data["groups"][GROUP_B]["packages"], {"requests": "2.32.0"})

    def test_compare_unchanged_exit_0_despite_historical_drift(self):
        run_cli(*self.args("--write-baseline", self.baseline))
        code, out, _ = run_cli(*self.args("--baseline", self.baseline))
        self.assertEqual(code, 0)
        self.assertIn("baseline compare, 2 groups, 0 changed", out)
        self.assertNotIn("[CHANGED]", out)

    def test_compare_after_version_change_exit_1(self):
        run_cli(*self.args("--write-baseline", self.baseline))
        sp = self.newest_sp()
        shutil.rmtree(os.path.join(sp, "cryptography-51.0.1.dist-info"))
        make_dist_info(
            sp,
            "cryptography-51.0.2.dist-info",
            "Metadata-Version: 2.1\nName: cryptography\nVersion: 51.0.2\n",
        )
        code, out, _ = run_cli(*self.args("--baseline", self.baseline))
        self.assertEqual(code, 1)
        self.assertIn("[CHANGED] " + GROUP_A, out)
        self.assertIn("cryptography: 51.0.1 -> 51.0.2", out)

    def test_compare_reports_added_and_removed(self):
        run_cli(*self.args("--write-baseline", self.baseline))
        sp = self.newest_sp()
        shutil.rmtree(os.path.join(sp, "anyio-4.0.0.dist-info"))
        make_dist_info(
            sp, "idna-3.7.dist-info", "Metadata-Version: 2.1\nName: idna\nVersion: 3.7\n"
        )
        code, out, _ = run_cli(*self.args("--baseline", self.baseline, "--json"))
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["mode"], "baseline")
        self.assertEqual(data["summary"], {"groups": 2, "changed": 1})
        change = data["groups"][0]
        self.assertEqual(change["group"], GROUP_A)
        self.assertEqual(change["added"], {"idna": "3.7"})
        self.assertEqual(change["removed"], {"anyio": "4.0.0"})
        self.assertEqual(change["changed"], {})

    def test_compare_quiet_is_one_line(self):
        run_cli(*self.args("--write-baseline", self.baseline))
        code, out, _ = run_cli(*self.args("--baseline", self.baseline, "--quiet"))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_new_group_since_baseline_is_a_finding(self):
        run_cli(*self.args("--write-baseline", self.baseline))
        base = os.path.join(self.cache, "environments-v2", "dddd4444", "build-1")
        make_build(base, {"newpkg": "0.1.0"}, self.t3)
        code, out, _ = run_cli(*self.args("--baseline", self.baseline))
        self.assertEqual(code, 1)
        self.assertIn("[CHANGED] uv-cache/environments-v2/dddd4444", out)
        self.assertIn("added: newpkg==0.1.0", out)

    def test_invalid_baseline_json_exit_2(self):
        with open(self.baseline, "w") as fh:
            fh.write("{not json")
        code, _, err = run_cli(*self.args("--baseline", self.baseline))
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)

    def test_baseline_wrong_shape_exit_2(self):
        for body in ('[]', '{"groups": []}', '{"groups": {"g": {"packages": {"a": 1}}}}'):
            with open(self.baseline, "w") as fh:
                fh.write(body)
            code, _, err = run_cli(*self.args("--baseline", self.baseline))
            self.assertEqual(code, 2, body)
            self.assertIn("baseline", err)

    def test_baseline_and_write_baseline_together_exit_2(self):
        code, _, err = run_cli(
            *self.args("--baseline", self.baseline, "--write-baseline", self.baseline)
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot be used together", err)

    def test_write_baseline_to_bad_path_exit_2(self):
        bad = os.path.join(self.tmp, "no-such-dir", "b.json")
        code, _, err = run_cli(*self.args("--write-baseline", bad))
        self.assertEqual(code, 2)
        self.assertIn("cannot write baseline", err)


class FixtureSafetyTests(unittest.TestCase):
    def test_fixture_layout_is_present(self):
        for rel in (
            "cache/environments-v2/aaaa1111/build-1",
            "cache/environments-v2/aaaa1111/build-2",
            "cache/environments-v2/aaaa1111/build-3",
            "cache/environments-v2/bbbb2222/build-1",
            "empty-cache/environments-v2/.gitkeep",
            "home/.local/share/uv/tools/demo-tool",
            "home/.local/pipx/venvs/pipx-demo",
        ):
            self.assertTrue(os.path.exists(os.path.join(FIXTURES, rel)), rel)

    def test_no_em_dashes_in_repo_text_files(self):
        for path in (
            os.path.join(ROOT, "uvdrift.py"),
            os.path.abspath(__file__),
        ):
            with open(path, encoding="utf-8") as fh:
                self.assertNotIn(chr(0x2014), fh.read(), path)


if __name__ == "__main__":
    unittest.main()
