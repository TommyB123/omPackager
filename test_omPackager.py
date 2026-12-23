#!/usr/bin/env python3
"""Targeted tests for omPackager.py cache validation, normalization, and durability."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import omPackager


def _make_zip(dest: Path, entries: dict[str, str | bytes]) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return dest


class SpecifierAndNormalizationTests(unittest.TestCase):
    def test_specifier_variants_produce_same_cache_key_and_tag(self) -> None:
        variants = [
            "github.com/Owner/My-Plugin:1.2.3",
            "https://github.com/owner/my-plugin:1.2.3",
            "http://www.github.com/OWNER/MY-PLUGIN:1.2.3",
            "https://github.com/owner/my-plugin.git:1.2.3",
            "https://github.com/owner/my-plugin.GIT:1.2.3",
            "https://github.com/owner/my-plugin/:1.2.3",
            "https://github.com/owner/my-plugin.git/:1.2.3",
            "  https://github.com/owner/my-plugin:1.2.3/  ",
        ]
        keys = set()
        for spec in variants:
            owner, repo, tag = omPackager.parse_specifier(spec)
            self.assertEqual(owner.lower(), "owner", spec)
            self.assertEqual(repo.lower(), "my-plugin", spec)
            self.assertEqual(tag, "1.2.3", spec)
            keys.add(omPackager.package_cache_key("plugins", owner, repo))
        self.assertEqual(keys, {"plugins|owner/my-plugin"})

    def test_untagged_specifier_variants(self) -> None:
        variants = [
            "github.com/openmultiplayer/omp-stdlib",
            "https://github.com/OpenMultiplayer/OMP-Stdlib/",
            "https://github.com/openmultiplayer/omp-stdlib.git",
            "https://github.com/openmultiplayer/omp-stdlib.GIT/",
        ]
        for spec in variants:
            owner, repo, tag = omPackager.parse_specifier(spec)
            self.assertIsNone(tag, spec)
            self.assertEqual(
                omPackager.package_cache_key("includes", owner, repo),
                "includes|openmultiplayer/omp-stdlib",
            )

    def test_normalize_rel_path_handles_windows_and_posix_and_rejects_traversal(self) -> None:
        self.assertEqual(omPackager.normalize_rel_path(r"includes\a_samp.inc"), "includes/a_samp.inc")
        self.assertEqual(omPackager.normalize_rel_path(r".\log-core.dll"), "log-core.dll")
        self.assertEqual(omPackager.normalize_rel_path("./log-core2.so"), "log-core2.so")
        self.assertEqual(omPackager.normalize_rel_path("/plugins//streamer.so"), "plugins/streamer.so")
        self.assertIsNone(omPackager.normalize_rel_path("../secret.inc"))
        self.assertIsNone(omPackager.normalize_rel_path(r"includes\..\..\secret.inc"))
        self.assertIsNone(omPackager.normalize_rel_path(""))
        self.assertIsNone(omPackager.normalize_rel_path("   "))

    def test_normalize_exclude_ignores_order_case_slashes_and_none(self) -> None:
        self.assertEqual(omPackager.normalize_exclude(None), [])
        self.assertEqual(omPackager.normalize_exclude([]), [])
        a = omPackager.normalize_exclude(["b.inc", r"*\Tests\*", "A_NPC.INC", "b.inc"])
        b = omPackager.normalize_exclude(["a_npc.inc", "*/tests/*", "B.inc"])
        self.assertEqual(a, b)
        self.assertEqual(a, ["*/tests/*", "a_npc.inc", "b.inc"])

    def test_is_excluded_with_base_dir_and_windows_slashes(self) -> None:
        base = Path("/tmp/tests_temp_dir/repo")
        good_file = base / "include" / "foo.inc"
        docs_file = base / "docs" / "example.inc"
        self.assertFalse(omPackager.is_excluded(good_file, ["tests"], base_dir=base))
        self.assertTrue(omPackager.is_excluded(docs_file, [r"*\docs\*"], base_dir=base))
        self.assertTrue(omPackager.is_excluded(docs_file, ["*/docs/*"], base_dir=base))


class CacheFreshnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "includes").mkdir()
        (self.root / "plugins").mkdir()
        (self.root / "components").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_windows_backslash_and_root_shared_binary_paths_validate_on_any_os(self) -> None:
        (self.root / "includes" / "a_samp.inc").write_text("// ok\n", encoding="utf-8")
        (self.root / "plugins" / "mysql.dll").write_bytes(b"bin")
        (self.root / "log-core.dll").write_bytes(b"shared")
        (self.root / "log-core2.dll").write_bytes(b"shared2")

        entry = {
            "version": "R41-4",
            "exclude": [],
            "files": [
                r"includes\a_samp.inc",
                r"plugins\mysql.dll",
                r".\log-core.dll",
                "log-core2.dll",
            ],
            "excluded_files": [],
        }
        self.assertTrue(
            omPackager.cache_entry_fresh(self.root, entry, version="R41-4", exclude=None)
        )

        # Removing the root log-core binary must invalidate the entry.
        (self.root / "log-core.dll").unlink()
        self.assertFalse(
            omPackager.cache_entry_fresh(self.root, entry, version="R41-4", exclude=None)
        )

    def test_exclude_order_case_slash_and_unrelated_changes_do_not_invalidate(self) -> None:
        (self.root / "includes" / "streamer.inc").write_text("// ok\n", encoding="utf-8")
        (self.root / "plugins" / "streamer.so").write_bytes(b"bin")

        entry = {
            "version": "v2.9.6",
            "exclude": ["*/tests/*", "a_npc.inc"],
            "files": ["includes/streamer.inc", "plugins/streamer.so"],
            "excluded_files": ["tests/test_streamer.inc"],
        }

        # Reordered, different case, Windows backslash -> still fresh.
        self.assertTrue(
            omPackager.cache_entry_fresh(
                self.root,
                entry,
                version="v2.9.6",
                exclude=["A_NPC.inc", r"*\Tests\*"],
            )
        )

        # Adding an unrelated exclude pattern -> still fresh.
        self.assertTrue(
            omPackager.cache_entry_fresh(
                self.root,
                entry,
                version="v2.9.6",
                exclude=["*/tests/*", "a_npc.inc", "unrelated_other.inc"],
            )
        )

        # Removing an exclude pattern that didn't exclude anything in this package -> still fresh.
        self.assertTrue(
            omPackager.cache_entry_fresh(
                self.root,
                entry,
                version="v2.9.6",
                exclude=["*/tests/*"],
            )
        )

        # Adding an exclude pattern that matches an installed file -> stale.
        self.assertFalse(
            omPackager.cache_entry_fresh(
                self.root,
                entry,
                version="v2.9.6",
                exclude=["*/tests/*", "a_npc.inc", "streamer.inc"],
            )
        )

        # Removing an exclude pattern that previously excluded a file in this package -> stale.
        self.assertFalse(
            omPackager.cache_entry_fresh(
                self.root,
                entry,
                version="v2.9.6",
                exclude=["a_npc.inc"],
            )
        )

    def test_legacy_cache_entry_without_excluded_files(self) -> None:
        (self.root / "includes" / "foo.inc").write_text("// ok\n", encoding="utf-8")
        legacy_entry = {
            "version": "1.0.0",
            "exclude": ["old.inc"],
            "files": ["includes/foo.inc"],
        }
        # Unchanged exclude -> fresh.
        self.assertTrue(
            omPackager.cache_entry_fresh(self.root, legacy_entry, version="1.0.0", exclude=["OLD.inc"])
        )
        # Added unrelated pattern -> fresh.
        self.assertTrue(
            omPackager.cache_entry_fresh(
                self.root, legacy_entry, version="1.0.0", exclude=["old.inc", "other.inc"]
            )
        )
        # Removed pattern on legacy entry -> conservatively stale.
        self.assertFalse(
            omPackager.cache_entry_fresh(self.root, legacy_entry, version="1.0.0", exclude=[])
        )

    def test_empty_files_list_with_excluded_or_skipped_files_stays_fresh(self) -> None:
        excluded_only = {
            "version": "1.0.0",
            "exclude": ["only.inc"],
            "files": [],
            "excluded_files": ["only.inc"],
        }
        self.assertTrue(
            omPackager.cache_entry_fresh(self.root, excluded_only, version="1.0.0", exclude=["only.inc"])
        )

        skipped_only = {
            "version": "1.0.0",
            "exclude": [],
            "files": [],
            "excluded_files": [],
            "skipped_files": ["pkg_version.inc"],
        }
        self.assertTrue(
            omPackager.cache_entry_fresh(self.root, skipped_only, version="1.0.0", exclude=[])
        )

        corrupt_empty = {
            "version": "1.0.0",
            "exclude": [],
            "files": [],
            "excluded_files": [],
        }
        self.assertFalse(
            omPackager.cache_entry_fresh(self.root, corrupt_empty, version="1.0.0", exclude=[])
        )

    def test_load_cache_handles_utf8_bom_and_uppercase_keys(self) -> None:
        payload = {
            "version": 1,
            "packages": {
                "Plugins|TommyB123/Advanced-Settings": {
                    "type": "plugins",
                    "owner": "TommyB123",
                    "repo": "Advanced-Settings",
                    "version": "1.0.7",
                    "exclude": [],
                    "files": ["plugins/adv.so"],
                    "excluded_files": [],
                }
            },
        }
        cache_file = omPackager.cache_path(self.root)
        cache_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

        loaded = omPackager.load_cache(self.root)
        self.assertIn("plugins|tommyb123/advanced-settings", loaded["packages"])

    def test_git_sha_case_normalization(self) -> None:
        (self.root / "includes" / "std.inc").write_text("// ok\n", encoding="utf-8")
        sha = "A" * 40
        entry = {
            "version": f"git:{sha}",
            "exclude": [],
            "files": ["includes/std.inc"],
            "excluded_files": [],
        }
        self.assertTrue(
            omPackager.cache_entry_fresh(
                self.root, entry, version=f"git:{sha.lower()}", exclude=[]
            )
        )


class GitAndTempCleanupTests(unittest.TestCase):
    def test_resolve_remote_head_sha_retries_transient_failure_and_lowercases(self) -> None:
        sha_upper = "0123456789ABCDEF" * 2 + "01234567"
        ok = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout=f"{sha_upper}\tHEAD\n", stderr=""
        )
        err = subprocess.CalledProcessError(returncode=128, cmd=["git"], stderr="transient")
        with mock.patch.object(omPackager, "_run_git", side_effect=[err, ok]) as m_git:
            with mock.patch.object(omPackager.time, "sleep"):
                resolved = omPackager.resolve_remote_head_sha("openmultiplayer", "omp-stdlib")
        self.assertEqual(resolved, sha_upper.lower())
        self.assertEqual(m_git.call_count, 2)

    def test_resolve_remote_head_sha_rejects_malformed_output(self) -> None:
        bad = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout="not-a-sha\tHEAD\n", stderr=""
        )
        with mock.patch.object(omPackager, "_run_git", return_value=bad):
            self.assertIsNone(omPackager.resolve_remote_head_sha("owner", "repo"))

    def test_temp_work_dir_cleans_up_readonly_files(self) -> None:
        created: Path | None = None
        with omPackager._temp_work_dir(prefix="omPackager_test_") as work:
            created = work
            pack_dir = work / "repo" / ".git" / "objects" / "pack"
            pack_dir.mkdir(parents=True)
            pack_file = pack_dir / "pack-1234.idx"
            pack_file.write_bytes(b"readonly-pack")
            os.chmod(pack_file, stat.S_IREAD)
        assert created is not None
        self.assertFalse(created.exists())


class RepeatedRunsAndIncrementalSaveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "server"
        self.root.mkdir()
        self.artifacts = Path(self._tmp.name) / "artifacts"
        self.artifacts.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_repeated_runs_skip_all_packages_including_root_log_core_and_untagged_git(self) -> None:
        pkg_zip = _make_zip(
            self.artifacts / "mysql-linux.zip",
            {
                "plugins/mysql.so": b"mysql-bin",
                "log-core.so": b"log-core-bin",
                "pawno/include/a_mysql.inc": "// mysql include\n",
                "tests/skip_me.inc": "// test include\n",
            },
        )
        comp_zip = _make_zip(
            self.artifacts / "comp-linux.zip",
            {
                "components/mycomp.so": b"comp-bin",
                "includes/mycomp.inc": "// comp include\n",
            },
        )
        pkg_json = self.root / "packages.json"
        pkg_json.write_text(
            json.dumps(
                {
                    "components": ["github.com/org/MyComp:1.0.0"],
                    "plugins": ["https://github.com/org/mysql:R41-4"],
                    "includes": ["github.com/org/stdinc"],
                    "exclude": ["*/tests/*"],
                }
            ),
            encoding="utf-8",
        )

        head_sha = "abcdef0123456789" * 2 + "abcdef01"

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            if repo.lower() == "mysql":
                return {
                    "tag_name": tag,
                    "assets": [
                        {
                            "name": "mysql-linux.zip",
                            "browser_download_url": str(pkg_zip),
                        }
                    ],
                }
            return {
                "tag_name": tag,
                "assets": [
                    {
                        "name": "comp-linux.zip",
                        "browser_download_url": str(comp_zip),
                    }
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        def fake_git_clone(owner: str, repo: str, dest: Path, ref: str | None = None) -> Path:
            clone_dir = dest / repo
            clone_dir.mkdir(parents=True, exist_ok=True)
            (clone_dir / "stdinc.inc").write_text("// stdinc\n", encoding="utf-8")
            return clone_dir

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release) as m_rel,
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to) as m_dl,
            mock.patch.object(omPackager, "git_clone", side_effect=fake_git_clone) as m_clone,
            mock.patch.object(omPackager, "git_rev_parse_head", return_value=head_sha),
            mock.patch.object(omPackager, "resolve_remote_head_sha", return_value=head_sha),
        ):
            # First run installs everything.
            rc1 = omPackager.main([str(pkg_json), "-C", str(self.root)])
            self.assertEqual(rc1, 0)
            self.assertTrue((self.root / "components" / "mycomp.so").is_file())
            self.assertTrue((self.root / "plugins" / "mysql.so").is_file())
            self.assertTrue((self.root / "log-core.so").is_file())
            self.assertTrue((self.root / "includes" / "a_mysql.inc").is_file())
            self.assertTrue((self.root / "includes" / "stdinc.inc").is_file())
            self.assertFalse((self.root / "includes" / "skip_me.inc").exists())
            self.assertEqual(m_rel.call_count, 2)
            self.assertEqual(m_dl.call_count, 2)
            self.assertEqual(m_clone.call_count, 1)

            # Rewrite packages.json with different specifier styles, BOM, and an unrelated exclude.
            pkg_json.write_bytes(
                b"\xef\xbb\xbf"
                + json.dumps(
                    {
                        "components": ["https://github.com/ORG/mycomp.git/:1.0.0"],
                        "plugins": ["github.com/ORG/MySQL:R41-4"],
                        "includes": ["https://github.com/ORG/STDINC.git/"],
                        "exclude": ["some_other_file.inc", r"*\TESTS\*"],
                    }
                ).encode("utf-8")
            )

            cache_file = omPackager.cache_path(self.root)
            mtime_before = cache_file.stat().st_mtime_ns

            # Second run must skip ALL packages with zero API/download/clone calls.
            m_rel.reset_mock()
            m_dl.reset_mock()
            m_clone.reset_mock()
            rc2 = omPackager.main([str(pkg_json), "-C", str(self.root)])
            self.assertEqual(rc2, 0)
            self.assertEqual(m_rel.call_count, 0)
            self.assertEqual(m_dl.call_count, 0)
            self.assertEqual(m_clone.call_count, 0)
            self.assertEqual(cache_file.stat().st_mtime_ns, mtime_before)

    def test_partial_run_failure_persists_earlier_installed_packages_in_cache(self) -> None:
        good_zip = _make_zip(
            self.artifacts / "good-linux.zip",
            {
                "plugins/good.so": b"good-bin",
                "includes/good.inc": "// good\n",
            },
        )
        pkg_json = self.root / "packages.json"
        pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [
                        "github.com/org/good:1.0.0",
                        "github.com/org/broken:1.0.0",
                    ],
                    "includes": [],
                }
            ),
            encoding="utf-8",
        )

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            if repo == "broken":
                raise OSError("simulated transient I/O error")
            return {
                "tag_name": tag,
                "assets": [
                    {"name": "good-linux.zip", "browser_download_url": str(good_zip)}
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release) as m_rel,
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to),
        ):
            rc1 = omPackager.main([str(pkg_json), "-C", str(self.root)])
            self.assertEqual(rc1, 1)

            # Even though package #2 raised OSError, package #1 was saved incrementally.
            cache = omPackager.load_cache(self.root)
            self.assertIn("plugins|org/good", cache["packages"])
            self.assertNotIn("plugins|org/broken", cache["packages"])

            # Re-running must skip 'good' and only attempt 'broken'.
            m_rel.reset_mock()
            rc2 = omPackager.main([str(pkg_json), "-C", str(self.root)])
            self.assertEqual(rc2, 1)
            self.assertEqual(m_rel.call_count, 1)
            self.assertEqual(m_rel.call_args.args[1], "broken")

    def test_atomic_save_cache_leaves_no_temp_files(self) -> None:
        cache = {"version": 1, "packages": {"includes|a/b": {"version": "1.0", "files": ["includes/b.inc"]}}}
        omPackager.save_cache(self.root, cache)
        tmp_files = list(self.root.glob(".omp-pm-cache.*.tmp"))
        self.assertEqual(tmp_files, [])
        self.assertEqual(omPackager.load_cache(self.root)["packages"]["includes|a/b"]["version"], "1.0")

    def test_all_excluded_or_sampctl_skipped_include_package_is_cached_on_rerun(self) -> None:
        pkg_json = self.root / "packages.json"
        pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [],
                    "includes": ["github.com/org/only-excluded", "github.com/org/only-version-stub"],
                    "exclude": ["skip_all.inc"],
                }
            ),
            encoding="utf-8",
        )
        head_sha = "1234567890abcdef" * 2 + "12345678"

        def fake_git_clone(owner: str, repo: str, dest: Path, ref: str | None = None) -> Path:
            clone_dir = dest / repo
            clone_dir.mkdir(parents=True, exist_ok=True)
            if repo == "only-excluded":
                (clone_dir / "skip_all.inc").write_text("// excluded\n", encoding="utf-8")
            else:
                (clone_dir / "foo_version.inc").write_text(
                    "// This file was generated by sampctl\n", encoding="utf-8"
                )
            return clone_dir

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "git_clone", side_effect=fake_git_clone) as m_clone,
            mock.patch.object(omPackager, "git_rev_parse_head", return_value=head_sha),
            mock.patch.object(omPackager, "resolve_remote_head_sha", return_value=head_sha),
        ):
            self.assertEqual(omPackager.main([str(pkg_json), "-C", str(self.root)]), 0)
            self.assertEqual(m_clone.call_count, 2)

            m_clone.reset_mock()
            self.assertEqual(omPackager.main([str(pkg_json), "-C", str(self.root)]), 0)
            self.assertEqual(m_clone.call_count, 0)


class InstallUninstallCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "server"
        self.root.mkdir()
        self.artifacts = Path(self._tmp.name) / "artifacts"
        self.artifacts.mkdir()
        self.pkg_json = self.root / "packages.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_argv_legacy_packages_path(self) -> None:
        self.assertEqual(
            omPackager.normalize_argv(["packages.json", "-C", "srv"]),
            ["-p", "packages.json", "-C", "srv"],
        )
        self.assertEqual(
            omPackager.normalize_argv(["-C", "srv", "my-packages.json"]),
            ["-C", "srv", "-p", "my-packages.json"],
        )
        self.assertEqual(
            omPackager.normalize_argv(["install", "plugin", "github.com/a/b:1.0"]),
            ["install", "plugin", "github.com/a/b:1.0"],
        )
        self.assertEqual(
            omPackager.normalize_argv(["-v", "uninstall", "github.com/a/b:1.0"]),
            ["-v", "uninstall", "github.com/a/b:1.0"],
        )

    def test_cli_options_work_before_and_after_subcommand(self) -> None:
        parser = omPackager.build_parser()
        before = parser.parse_args(
            omPackager.normalize_argv(
                ["-p", "before.json", "-C", "before-root", "install", "plugin", "github.com/a/b:1"]
            )
        )
        self.assertEqual(before.command, "install")
        self.assertEqual(getattr(before, "packages_file", None) or "packages.json", "before.json")
        self.assertEqual(getattr(before, "project_root", None) or ".", "before-root")

        after = parser.parse_args(
            omPackager.normalize_argv(
                ["install", "include", "github.com/a/b", "-p", "after.json", "-C", "after-root"]
            )
        )
        self.assertEqual(after.command, "install")
        self.assertEqual(getattr(after, "packages_file", None) or "packages.json", "after.json")
        self.assertEqual(getattr(after, "project_root", None) or ".", "after-root")

    def test_install_plugin_appends_packages_json_and_writes_files(self) -> None:
        plugin_zip = _make_zip(
            self.artifacts / "streamer-linux.zip",
            {
                "plugins/streamer.so": b"streamer-bin",
                "pawno/include/streamer.inc": "// streamer\n",
                "log-core.so": b"log-core-bin",
            },
        )
        self.pkg_json.write_text(
            json.dumps({"components": [], "plugins": [], "includes": [], "exclude": []}),
            encoding="utf-8",
        )
        spec = "github.com/org/streamer:v2.9.6"

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            return {
                "tag_name": tag,
                "assets": [
                    {"name": "streamer-linux.zip", "browser_download_url": str(plugin_zip)}
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release),
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to),
        ):
            rc = omPackager.main(
                ["install", "plugin", spec, "-p", str(self.pkg_json), "-C", str(self.root)]
            )
        self.assertEqual(rc, 0)
        self.assertTrue((self.root / "plugins" / "streamer.so").is_file())
        self.assertTrue((self.root / "includes" / "streamer.inc").is_file())
        self.assertTrue((self.root / "log-core.so").is_file())

        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["plugins"], [spec])
        self.assertEqual(data["components"], [])
        self.assertEqual(data["includes"], [])

        cache = omPackager.load_cache(self.root)
        self.assertIn("plugins|org/streamer", cache["packages"])
        self.assertIn("plugins/streamer.so", cache["packages"]["plugins|org/streamer"]["files"])
        self.assertIn("log-core.so", cache["packages"]["plugins|org/streamer"]["files"])

    def test_install_include_untagged_and_creates_packages_json(self) -> None:
        missing = self.root / "fresh-packages.json"
        self.assertFalse(missing.exists())
        head_sha = "fedcba9876543210" * 2 + "fedcba98"
        spec = "https://github.com/org/stdinc"

        def fake_git_clone(owner: str, repo: str, dest: Path, ref: str | None = None) -> Path:
            clone_dir = dest / repo
            clone_dir.mkdir(parents=True, exist_ok=True)
            (clone_dir / "stdinc.inc").write_text("// std\n", encoding="utf-8")
            return clone_dir

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "git_clone", side_effect=fake_git_clone),
            mock.patch.object(omPackager, "git_rev_parse_head", return_value=head_sha),
            mock.patch.object(omPackager, "resolve_remote_head_sha", return_value=head_sha),
        ):
            rc = omPackager.main(
                ["install", "include", spec, "-p", str(missing), "-C", str(self.root)]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(missing.is_file())
        data = json.loads(missing.read_text(encoding="utf-8"))
        self.assertEqual(data["includes"], [spec])
        self.assertTrue((self.root / "includes" / "stdinc.inc").is_file())

    def test_install_component_requires_tag(self) -> None:
        self.pkg_json.write_text(
            json.dumps({"components": [], "plugins": [], "includes": [], "exclude": []}),
            encoding="utf-8",
        )
        rc = omPackager.main(
            [
                "install",
                "component",
                "github.com/org/comp",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 1)
        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["components"], [])

    def test_install_rejects_duplicate_owner_repo(self) -> None:
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": ["github.com/org/streamer:v1.0.0"],
                    "includes": [],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )
        rc = omPackager.main(
            [
                "install",
                "plugin",
                "https://github.com/ORG/streamer:v2.0.0",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 1)

        # Same owner/repo under a different type is also rejected.
        rc2 = omPackager.main(
            [
                "install",
                "include",
                "github.com/org/streamer",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc2, 1)

    def test_uninstall_deletes_tracked_files_and_updates_manifest_and_cache(self) -> None:
        plugin_zip = _make_zip(
            self.artifacts / "mysql-linux.zip",
            {
                "plugins/mysql.so": b"mysql-bin",
                "includes/a_mysql.inc": "// mysql\n",
                "log-core.so": b"shared",
            },
        )
        # Keep an unrelated include so uninstall must not touch it.
        (self.root / "includes").mkdir(parents=True, exist_ok=True)
        (self.root / "includes" / "keep.inc").write_text("// keep\n", encoding="utf-8")
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [],
                    "includes": ["github.com/org/keep"],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )
        # Seed a cache entry for the unrelated include so uninstall identity is clear.
        omPackager.save_cache(
            self.root,
            {
                "version": 1,
                "packages": {
                    "includes|org/keep": {
                        "type": "includes",
                        "owner": "org",
                        "repo": "keep",
                        "version": "git:1" * 20,
                        "exclude": [],
                        "files": ["includes/keep.inc"],
                        "excluded_files": [],
                    }
                },
            },
        )

        spec = "github.com/org/mysql:R41-4"

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            return {
                "tag_name": tag,
                "assets": [
                    {"name": "mysql-linux.zip", "browser_download_url": str(plugin_zip)}
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release),
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to),
        ):
            self.assertEqual(
                omPackager.main(
                    ["install", "plugin", spec, "-p", str(self.pkg_json), "-C", str(self.root)]
                ),
                0,
            )

        self.assertTrue((self.root / "plugins" / "mysql.so").is_file())
        self.assertTrue((self.root / "log-core.so").is_file())

        # Uninstall using an equivalent (not exact) specifier string.
        rc = omPackager.main(
            [
                "uninstall",
                "https://github.com/ORG/mysql.git:R41-4",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "plugins" / "mysql.so").exists())
        self.assertFalse((self.root / "includes" / "a_mysql.inc").exists())
        self.assertFalse((self.root / "log-core.so").exists())
        self.assertTrue((self.root / "includes" / "keep.inc").is_file())

        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["plugins"], [])
        self.assertEqual(data["includes"], ["github.com/org/keep"])

        cache = omPackager.load_cache(self.root)
        self.assertNotIn("plugins|org/mysql", cache["packages"])
        self.assertIn("includes|org/keep", cache["packages"])

    def test_uninstall_missing_cache_still_removes_packages_json_entry(self) -> None:
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": ["github.com/org/comp:1.0.0"],
                    "plugins": [],
                    "includes": [],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )
        rc = omPackager.main(
            [
                "uninstall",
                "github.com/org/comp:1.0.0",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 0)
        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["components"], [])

    def test_uninstall_unknown_package_fails(self) -> None:
        self.pkg_json.write_text(
            json.dumps({"components": [], "plugins": [], "includes": [], "exclude": []}),
            encoding="utf-8",
        )
        rc = omPackager.main(
            [
                "uninstall",
                "github.com/org/missing:1.0.0",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 1)

    def _write_lookup_manifest(self) -> dict:
        data = {
            "components": [
                "github.com/TommyB123/advanced-settings:1.0.7",
                "https://github.com/openmultiplayer/example-component:v1.0.0",
            ],
            "plugins": [
                "github.com/samp-incognito/samp-streamer-plugin:v2.9.6",
                "https://github.com/pawn-lang/sscanf:v2.8.3",
            ],
            "includes": [
                "github.com/pawn-lang/samp-stdlib:0.3.7-R2-1-1",
                "https://github.com/pawn-lang/YSI-Includes",
            ],
            "exclude": [],
        }
        self.pkg_json.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return data

    def test_find_package_entry_exact_copy_and_equivalent_forms(self) -> None:
        data = self._write_lookup_manifest()
        cases = [
            # Exact copies as stored (tagged bare, tagged https, untagged https).
            ("github.com/TommyB123/advanced-settings:1.0.7", "components", "github.com/TommyB123/advanced-settings:1.0.7"),
            ("https://github.com/openmultiplayer/example-component:v1.0.0", "components", "https://github.com/openmultiplayer/example-component:v1.0.0"),
            ("github.com/samp-incognito/samp-streamer-plugin:v2.9.6", "plugins", "github.com/samp-incognito/samp-streamer-plugin:v2.9.6"),
            ("https://github.com/pawn-lang/sscanf:v2.8.3", "plugins", "https://github.com/pawn-lang/sscanf:v2.8.3"),
            ("github.com/pawn-lang/samp-stdlib:0.3.7-R2-1-1", "includes", "github.com/pawn-lang/samp-stdlib:0.3.7-R2-1-1"),
            ("https://github.com/pawn-lang/YSI-Includes", "includes", "https://github.com/pawn-lang/YSI-Includes"),
            # JSON / CLI quoting of an exact copy.
            ('"github.com/TommyB123/advanced-settings:1.0.7"', "components", "github.com/TommyB123/advanced-settings:1.0.7"),
            ('"https://github.com/pawn-lang/YSI-Includes",', "includes", "https://github.com/pawn-lang/YSI-Includes"),
            ("'https://github.com/pawn-lang/sscanf:v2.8.3'", "plugins", "https://github.com/pawn-lang/sscanf:v2.8.3"),
            # https vs bare.
            ("https://github.com/TommyB123/advanced-settings:1.0.7", "components", "github.com/TommyB123/advanced-settings:1.0.7"),
            ("github.com/openmultiplayer/example-component:v1.0.0", "components", "https://github.com/openmultiplayer/example-component:v1.0.0"),
            ("github.com/pawn-lang/YSI-Includes", "includes", "https://github.com/pawn-lang/YSI-Includes"),
            ("https://github.com/pawn-lang/samp-stdlib:0.3.7-R2-1-1", "includes", "github.com/pawn-lang/samp-stdlib:0.3.7-R2-1-1"),
            # Trailing slash, .git, case, untagged unique owner/repo.
            ("github.com/TommyB123/advanced-settings:1.0.7/", "components", "github.com/TommyB123/advanced-settings:1.0.7"),
            ("https://github.com/pawn-lang/YSI-Includes/", "includes", "https://github.com/pawn-lang/YSI-Includes"),
            ("https://github.com/pawn-lang/sscanf.git:v2.8.3", "plugins", "https://github.com/pawn-lang/sscanf:v2.8.3"),
            ("github.com/pawn-lang/YSI-Includes.git", "includes", "https://github.com/pawn-lang/YSI-Includes"),
            ("GITHUB.COM/SAMP-INCOGNITO/SAMP-STREAMER-PLUGIN:V2.9.6", "plugins", "github.com/samp-incognito/samp-streamer-plugin:v2.9.6"),
            ("github.com/samp-incognito/samp-streamer-plugin", "plugins", "github.com/samp-incognito/samp-streamer-plugin:v2.9.6"),
            (r"github.com\pawn-lang\YSI-Includes", "includes", "https://github.com/pawn-lang/YSI-Includes"),
        ]
        for needle, want_key, want_entry in cases:
            found = omPackager.find_package_entry(data, needle)
            self.assertIsNotNone(found, needle)
            assert found is not None
            self.assertEqual(found[0], want_key, needle)
            self.assertEqual(found[1], want_entry, needle)

    def test_uninstall_exact_copy_removes_entry_and_cached_files(self) -> None:
        stored = "github.com/samp-incognito/samp-streamer-plugin:v2.9.6"
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [stored],
                    "includes": ["https://github.com/pawn-lang/YSI-Includes"],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "plugins").mkdir(parents=True, exist_ok=True)
        (self.root / "includes").mkdir(parents=True, exist_ok=True)
        (self.root / "plugins" / "streamer.so").write_bytes(b"streamer-bin")
        (self.root / "includes" / "streamer.inc").write_text("// streamer\n", encoding="utf-8")
        (self.root / "includes" / "y_iterate.inc").write_text("// ysi\n", encoding="utf-8")
        omPackager.save_cache(
            self.root,
            {
                "version": 1,
                "packages": {
                    "plugins|samp-incognito/samp-streamer-plugin": {
                        "type": "plugins",
                        "owner": "samp-incognito",
                        "repo": "samp-streamer-plugin",
                        "version": "v2.9.6",
                        "exclude": [],
                        "files": ["plugins/streamer.so", "includes/streamer.inc"],
                        "excluded_files": [],
                    },
                    "includes|pawn-lang/ysi-includes": {
                        "type": "includes",
                        "owner": "pawn-lang",
                        "repo": "YSI-Includes",
                        "version": "git:" + ("ab" * 20),
                        "exclude": [],
                        "files": ["includes/y_iterate.inc"],
                        "excluded_files": [],
                    },
                },
            },
        )

        rc = omPackager.main(
            ["uninstall", stored, "-p", str(self.pkg_json), "-C", str(self.root)]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "plugins" / "streamer.so").exists())
        self.assertFalse((self.root / "includes" / "streamer.inc").exists())
        self.assertTrue((self.root / "includes" / "y_iterate.inc").is_file())
        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["plugins"], [])
        self.assertEqual(data["includes"], ["https://github.com/pawn-lang/YSI-Includes"])
        cache = omPackager.load_cache(self.root)
        self.assertNotIn("plugins|samp-incognito/samp-streamer-plugin", cache["packages"])
        self.assertIn("includes|pawn-lang/ysi-includes", cache["packages"])

        # Untagged exact copy of the remaining include entry.
        rc2 = omPackager.main(
            [
                "uninstall",
                "https://github.com/pawn-lang/YSI-Includes",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc2, 0)
        self.assertFalse((self.root / "includes" / "y_iterate.inc").exists())
        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["includes"], [])

    def test_uninstall_accepts_https_slash_quote_and_untagged_forms(self) -> None:
        stored_tagged = "https://github.com/pawn-lang/sscanf:v2.8.3"
        stored_untagged = "github.com/pawn-lang/YSI-Includes"
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [stored_tagged],
                    "includes": [stored_untagged],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "plugins").mkdir(parents=True, exist_ok=True)
        (self.root / "includes").mkdir(parents=True, exist_ok=True)
        (self.root / "plugins" / "sscanf.so").write_bytes(b"bin")
        (self.root / "includes" / "sscanf2.inc").write_text("//\n", encoding="utf-8")
        (self.root / "includes" / "y_hooks.inc").write_text("//\n", encoding="utf-8")
        omPackager.save_cache(
            self.root,
            {
                "version": 1,
                "packages": {
                    "plugins|pawn-lang/sscanf": {
                        "type": "plugins",
                        "version": "v2.8.3",
                        "files": ["plugins/sscanf.so", "includes/sscanf2.inc"],
                        "excluded_files": [],
                    },
                    "includes|pawn-lang/ysi-includes": {
                        "type": "includes",
                        "version": "git:" + ("cd" * 20),
                        "files": ["includes/y_hooks.inc"],
                        "excluded_files": [],
                    },
                },
            },
        )

        # Quoted JSON copy + bare form of an https-stored tagged plugin.
        rc = omPackager.main(
            [
                "uninstall",
                '"github.com/pawn-lang/sscanf:v2.8.3"',
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "plugins" / "sscanf.so").exists())
        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["plugins"], [])

        # Trailing slash + https form of a bare untagged include.
        rc2 = omPackager.main(
            [
                "uninstall",
                "https://github.com/pawn-lang/YSI-Includes/",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc2, 0)
        self.assertFalse((self.root / "includes" / "y_hooks.inc").exists())
        data = json.loads(self.pkg_json.read_text(encoding="utf-8"))
        self.assertEqual(data["includes"], [])


class AmxAssemblyInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "server"
        self.root.mkdir()
        self.artifacts = Path(self._tmp.name) / "artifacts"
        self.artifacts.mkdir()
        self.pkg_json = self.root / "packages.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_include_release_copies_amx_assembly_folder_intact(self) -> None:
        pkg_zip = _make_zip(
            self.artifacts / "lib-includes.zip",
            {
                "repo-1.0.0/lib.inc": "// top-level\n",
                "repo-1.0.0/amx_assembly/opcode.inc": "// opcode\n",
                "repo-1.0.0/amx_assembly/nested/helper.inc": "// helper\n",
                "repo-1.0.0/amx_assembly/readme.txt": "notes\n",
            },
        )
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [],
                    "includes": ["github.com/org/lib:1.0.0"],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            return {
                "tag_name": tag,
                "assets": [
                    {"name": "lib-includes.zip", "browser_download_url": str(pkg_zip)}
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release),
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to),
        ):
            self.assertEqual(
                omPackager.main([str(self.pkg_json), "-C", str(self.root)]),
                0,
            )

        self.assertTrue((self.root / "includes" / "lib.inc").is_file())
        self.assertTrue((self.root / "includes" / "amx_assembly" / "opcode.inc").is_file())
        self.assertTrue(
            (self.root / "includes" / "amx_assembly" / "nested" / "helper.inc").is_file()
        )
        self.assertTrue((self.root / "includes" / "amx_assembly" / "readme.txt").is_file())
        # Nested amx_assembly includes must not be flattened into includes/.
        self.assertFalse((self.root / "includes" / "opcode.inc").exists())
        self.assertFalse((self.root / "includes" / "helper.inc").exists())

        cache = omPackager.load_cache(self.root)
        files = cache["packages"]["includes|org/lib"]["files"]
        self.assertIn("includes/lib.inc", files)
        self.assertIn("includes/amx_assembly/opcode.inc", files)
        self.assertIn("includes/amx_assembly/nested/helper.inc", files)
        self.assertIn("includes/amx_assembly/readme.txt", files)

        # Second run skips using nested cached paths.
        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release) as m_rel,
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to) as m_dl,
        ):
            self.assertEqual(omPackager.main([str(self.pkg_json), "-C", str(self.root)]), 0)
            self.assertEqual(m_rel.call_count, 0)
            self.assertEqual(m_dl.call_count, 0)

        rc = omPackager.main(
            [
                "uninstall",
                "github.com/org/lib:1.0.0",
                "-p",
                str(self.pkg_json),
                "-C",
                str(self.root),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "includes" / "lib.inc").exists())
        self.assertFalse((self.root / "includes" / "amx_assembly").exists())

    def test_untagged_git_include_and_plugin_release_preserve_amx_assembly(self) -> None:
        plugin_zip = _make_zip(
            self.artifacts / "plugin-linux.zip",
            {
                "plugins/demo.so": b"demo-bin",
                "pawno/include/demo.inc": "// demo\n",
                "pawno/include/amx_assembly/disasm.inc": "// disasm\n",
            },
        )
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": ["github.com/org/demo:2.0.0"],
                    "includes": ["github.com/org/gitlib"],
                    "exclude": [],
                }
            ),
            encoding="utf-8",
        )
        head_sha = "aa" * 20

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            return {
                "tag_name": tag,
                "assets": [
                    {"name": "plugin-linux.zip", "browser_download_url": str(plugin_zip)}
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        def fake_git_clone(owner: str, repo: str, dest: Path, ref: str | None = None) -> Path:
            clone_dir = dest / repo
            asm = clone_dir / "amx_assembly" / "core"
            asm.mkdir(parents=True, exist_ok=True)
            (clone_dir / "gitlib.inc").write_text("// gitlib\n", encoding="utf-8")
            (asm / "ops.inc").write_text("// ops\n", encoding="utf-8")
            (clone_dir / "amx_assembly" / "table.bin").write_bytes(b"tbl")
            return clone_dir

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release),
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to),
            mock.patch.object(omPackager, "git_clone", side_effect=fake_git_clone),
            mock.patch.object(omPackager, "git_rev_parse_head", return_value=head_sha),
            mock.patch.object(omPackager, "resolve_remote_head_sha", return_value=head_sha),
        ):
            self.assertEqual(omPackager.main([str(self.pkg_json), "-C", str(self.root)]), 0)

        self.assertTrue((self.root / "plugins" / "demo.so").is_file())
        self.assertTrue((self.root / "includes" / "demo.inc").is_file())
        self.assertTrue((self.root / "includes" / "amx_assembly" / "disasm.inc").is_file())
        self.assertFalse((self.root / "includes" / "disasm.inc").exists())
        self.assertTrue((self.root / "includes" / "gitlib.inc").is_file())
        self.assertTrue(
            (self.root / "includes" / "amx_assembly" / "core" / "ops.inc").is_file()
        )
        self.assertTrue((self.root / "includes" / "amx_assembly" / "table.bin").is_file())
        self.assertFalse((self.root / "includes" / "ops.inc").exists())

        cache = omPackager.load_cache(self.root)
        plugin_files = cache["packages"]["plugins|org/demo"]["files"]
        self.assertIn("includes/amx_assembly/disasm.inc", plugin_files)
        include_files = cache["packages"]["includes|org/gitlib"]["files"]
        self.assertIn("includes/amx_assembly/core/ops.inc", include_files)
        self.assertIn("includes/amx_assembly/table.bin", include_files)

    def test_exclude_still_applies_inside_amx_assembly(self) -> None:
        pkg_zip = _make_zip(
            self.artifacts / "ex-includes.zip",
            {
                "amx_assembly/keep.inc": "// keep\n",
                "amx_assembly/skip_me.inc": "// skip\n",
            },
        )
        self.pkg_json.write_text(
            json.dumps(
                {
                    "components": [],
                    "plugins": [],
                    "includes": ["github.com/org/exlib:1.0.0"],
                    "exclude": ["skip_me.inc"],
                }
            ),
            encoding="utf-8",
        )

        def fake_fetch_release(owner: str, repo: str, tag: str) -> dict:
            return {
                "tag_name": tag,
                "assets": [
                    {"name": "ex-includes.zip", "browser_download_url": str(pkg_zip)}
                ],
            }

        def fake_download_to(dest: Path, url: str) -> None:
            dest.write_bytes(Path(url).read_bytes())

        with (
            mock.patch.object(omPackager, "detect_os", return_value="linux"),
            mock.patch.object(omPackager, "fetch_release", side_effect=fake_fetch_release),
            mock.patch.object(omPackager, "download_to", side_effect=fake_download_to),
        ):
            self.assertEqual(omPackager.main([str(self.pkg_json), "-C", str(self.root)]), 0)

        self.assertTrue((self.root / "includes" / "amx_assembly" / "keep.inc").is_file())
        self.assertFalse((self.root / "includes" / "amx_assembly" / "skip_me.inc").exists())
        self.assertFalse((self.root / "includes" / "keep.inc").exists())


if __name__ == "__main__":
    unittest.main()
