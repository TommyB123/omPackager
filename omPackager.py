#!/usr/bin/env python3
"""omPackager — install open.mp components, legacy SA-MP plugins, and includes."""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable, Iterator

__version__ = "1.5.1"

LOG = logging.getLogger("omPackager")

GITHUB_API = "https://api.github.com"
USER_AGENT = f"omPackager/{__version__}"
# Keep the existing on-disk cache name so previously installed projects stay cached.
CACHE_FILENAME = ".omp-pm-cache.json"
CACHE_FORMAT_VERSION = 1

# Binary extensions considered for open.mp components / SA-MP plugins.
COMPONENT_EXTS = {".dll", ".so", ".dylib"}
PLUGIN_EXTS = {".dll", ".so"}
INCLUDE_EXT = ".inc"
# Nested include trees that must keep their folder layout under includes/.
AMX_ASSEMBLY_DIRNAME = "amx_assembly"

# Legacy SA-MP shared binaries that must live in the project root (not plugins/).
ROOT_SHARED_BINARY_STEMS = frozenset({"log-core", "log-core2"})

ARCHIVE_EXTS = (".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar")

WIN_HINTS = ("win", "windows", "win32", "win64", "mingw", "msvc")
LINUX_HINTS = ("linux", "ubuntu", "debian", "gnu")
X64_HINTS = ("x64", "x86_64", "amd64", "64bit", "64-bit", "win64")
X86_HINTS = ("x86", "i386", "i686", "win32", "32bit", "32-bit")
# open.mp Linux components often ship both OpenSSL linkage variants.
STATIC_HINTS = ("static", "ssl-static", "openssl-static")
DYNAMIC_HINTS = ("dynamic", "ssl-dynamic", "openssl-dynamic", "shared-ssl")


# ---------------------------------------------------------------------------
# Platform helpers
# ---------------------------------------------------------------------------

def detect_os() -> str:
    """Return 'windows' or 'linux'. Other OSes are treated as linux-like for .so."""
    system = platform.system().lower()
    if system.startswith("win"):
        return "windows"
    return "linux"


def detect_arch() -> str:
    """
    Return the preferred binary architecture for asset selection.
    SA-MP / open.mp plugin and component releases are treated as 32-bit (x86);
    clearly marked 64-bit assets are skipped regardless of host CPU.
    """
    return "x86"


def _name_has_any(name: str, hints: Iterable[str]) -> bool:
    lower = name.lower()
    return any(h in lower for h in hints)


def score_asset_for_platform(name: str, target_os: str, target_arch: str) -> int | None:
    """
    Score a release asset name for the current platform.
    Returns None if the asset is clearly for the wrong OS, or is a 64-bit build
    (x64/amd64/win64/… are skipped).
    Higher scores are better matches.
    Individual .inc files are never rejected as wrong-OS (they are source includes).
    """
    lower = name.lower()
    score = 0

    # Plain include assets are portable — do not apply OS/arch binary filters.
    if lower.endswith(INCLUDE_EXT):
        score += 3
        return score

    # Skip explicitly 64-bit release assets (prefer 32-bit / unmarked builds).
    if _name_has_any(lower, X64_HINTS):
        LOG.debug("Skipping 64-bit asset: %s", name)
        return None

    is_win = _name_has_any(lower, WIN_HINTS) or lower.endswith(".dll")
    is_linux = _name_has_any(lower, LINUX_HINTS) or lower.endswith(".so")

    if target_os == "windows":
        if is_linux and not is_win:
            return None
        if is_win:
            score += 10
        if lower.endswith(".dll"):
            score += 5
    else:
        if is_win and not is_linux:
            return None
        if is_linux:
            score += 10
        if lower.endswith(".so"):
            score += 5

    # Prefer assets that advertise 32-bit / x86.
    if _name_has_any(lower, X86_HINTS):
        score += 4

    # On Linux, prefer statically linked SSL builds over dynamic ones.
    if target_os == "linux":
        if _name_has_any(lower, STATIC_HINTS):
            score += 6
        if _name_has_any(lower, DYNAMIC_HINTS):
            score -= 6

    # Prefer archives slightly (they often contain the full package).
    if any(lower.endswith(ext) for ext in ARCHIVE_EXTS):
        score += 1

    return score


# ---------------------------------------------------------------------------
# Specifier parsing
# ---------------------------------------------------------------------------

SPEC_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/"
    r"(?P<owner>[^/\s:]+)/(?P<repo>[^/\s:#]+?)"
    r"(?:\.git)?"
    r"/*"
    r"(?::(?P<tag>[^\s]+))?$",
    re.IGNORECASE,
)


_WRAP_QUOTES = frozenset("\"'`“”‘’«»")


def normalize_cli_specifier(raw: object) -> str:
    """
    Normalize a specifier copied from packages.json or typed on the CLI.
    Strips BOM/whitespace, JSON/CLI wrapping quotes, trailing commas,
    Windows backslashes, and spaces around the :tag separator.
    """
    if not isinstance(raw, str):
        return ""
    s = raw.replace("\ufeff", "").strip()
    for _ in range(8):
        prev = s
        s = s.strip().rstrip(",").strip()
        if len(s) >= 2 and s[0] in _WRAP_QUOTES and s[-1] in _WRAP_QUOTES:
            s = s[1:-1]
            continue
        if s[:1] in _WRAP_QUOTES:
            s = s[1:]
            continue
        if s[-1:] in _WRAP_QUOTES:
            s = s[:-1]
            continue
        if s == prev:
            break
    s = s.replace("\\", "/").strip()
    s = re.sub(r"\s*:\s*", ":", s)
    return s


def parse_specifier(spec: str) -> tuple[str, str, str | None]:
    """
    Parse 'github.com/owner/repo:tag', 'https://github.com/owner/repo:tag',
    or an untagged 'github.com/owner/repo' (tag is None).
    Returns (owner, repo, tag_or_none).
    """
    spec = normalize_cli_specifier(spec).rstrip("/")
    match = SPEC_RE.match(spec)
    if not match:
        raise ValueError(
            f"Invalid package specifier {spec!r}. "
            "Expected github.com/owner/repo[:tag] or https://github.com/owner/repo[:tag]"
        )
    owner = match.group("owner")
    repo = re.sub(r"\.git$", "", match.group("repo").rstrip("/"), flags=re.IGNORECASE)
    tag = (match.group("tag") or "").strip() or None
    return owner, repo, tag


def github_clone_url(owner: str, repo: str) -> str:
    return f"https://github.com/{owner}/{repo}.git"


# ---------------------------------------------------------------------------
# HTTP / GitHub
# ---------------------------------------------------------------------------

def http_get(url: str, *, binary: bool = False) -> bytes | str:
    """GET a URL. Returns bytes when binary=True, otherwise decoded text."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json" if "api.github.com" in url else "*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} for {url}: {body[:200]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc

    if binary:
        return data
    return data.decode("utf-8")


def fetch_release(owner: str, repo: str, tag: str) -> dict:
    """Fetch a GitHub release by tag via the Releases API."""
    url = f"{GITHUB_API}/repos/{owner}/{repo}/releases/tags/{tag}"
    LOG.info("Looking up release %s/%s @ %s", owner, repo, tag)
    try:
        text = http_get(url)
    except RuntimeError as exc:
        msg = str(exc)
        if "HTTP 404" in msg:
            raise RuntimeError(
                f"Release not found for {owner}/{repo} tag {tag!r}. "
                "Check the repository URL and version tag."
            ) from exc
        raise
    return json.loads(text)


def _is_inc_asset(name: str) -> bool:
    return name.lower().endswith(INCLUDE_EXT)


def _asset_key(asset: dict) -> str:
    return (asset.get("browser_download_url") or asset.get("name") or str(id(asset))).lower()


def select_assets(
    assets: list[dict],
    target_os: str,
    target_arch: str,
    *,
    need_binary: bool,
) -> list[dict]:
    """
    Pick the best release asset(s) for the current platform.

    Individual .inc release assets are always kept when present — winner-take-all
    scoring must not drop them in favor of a higher-scoring binary/archive.
    When need_binary is False (include-only packages), prefer .inc files and
    include-oriented archives over platform binaries.
    """
    if not assets:
        raise RuntimeError("Release has no assets to download.")

    scored: list[tuple[int, dict]] = []
    inc_assets: list[dict] = []
    for asset in assets:
        name = asset.get("name") or ""
        if _is_inc_asset(name):
            inc_assets.append(asset)
        score = score_asset_for_platform(name, target_os, target_arch)
        if score is None:
            LOG.debug("Skipping wrong-OS asset: %s", name)
            continue
        if not need_binary:
            # Soft-penalize pure binary blobs for include packages.
            lower = name.lower()
            if any(lower.endswith(ext) for ext in (".dll", ".so", ".dylib")):
                score -= 5
            if (
                any(lower.endswith(ext) for ext in ARCHIVE_EXTS)
                or "include" in lower
                or lower.endswith(INCLUDE_EXT)
            ):
                score += 3
        scored.append((score, asset))

    if not scored and not inc_assets:
        names = ", ".join(a.get("name", "?") for a in assets)
        raise RuntimeError(
            f"No release assets match this OS ({target_os}/{target_arch}). "
            f"Available assets: {names}"
        )

    chosen: list[dict] = []
    seen: set[str] = set()

    def add(asset: dict) -> None:
        key = _asset_key(asset)
        if key in seen:
            return
        seen.add(key)
        chosen.append(asset)

    # Always download every individual .inc release asset.
    for asset in inc_assets:
        add(asset)

    if need_binary:
        binary_scored = [
            (score, asset)
            for score, asset in scored
            if not _is_inc_asset(asset.get("name") or "")
        ]
        if not binary_scored:
            names = ", ".join(a.get("name", "?") for a in assets)
            raise RuntimeError(
                f"No release assets match this OS ({target_os}/{target_arch}). "
                f"Available assets: {names}"
            )
        binary_scored.sort(key=lambda t: t[0], reverse=True)
        best_score = binary_scored[0][0]
        for score, asset in binary_scored:
            if score == best_score:
                add(asset)

        # Loose binaries often outscore package archives. Always also download the
        # best OS-compatible archive so nested .inc files (e.g. pawno/include/*.inc)
        # are found alongside the component/plugin binary.
        selected_has_archive = any(
            is_archive_name(a.get("name") or "") for a in chosen
        )
        if not selected_has_archive:
            archives = [
                (score, asset)
                for score, asset in binary_scored
                if is_archive_name(asset.get("name") or "")
            ]
            if archives:
                archives.sort(key=lambda t: t[0], reverse=True)
                best_archive_score = archives[0][0]
                for score, asset in archives:
                    if score == best_archive_score:
                        add(asset)
                        LOG.info(
                            "Also fetching archive %s for nested includes",
                            asset.get("name"),
                        )
    else:
        # Include packages: keep every individual .inc. Also pull the best
        # include-oriented archive when useful. If the release has no .inc
        # files at all, fall back to the best portable non-binary asset(s).
        non_inc = [
            (score, asset)
            for score, asset in scored
            if not _is_inc_asset(asset.get("name") or "")
        ]
        if non_inc:
            non_inc.sort(key=lambda t: t[0], reverse=True)
            best_score = non_inc[0][0]
            for score, asset in non_inc:
                if score != best_score:
                    continue
                name = (asset.get("name") or "").lower()
                is_archive = any(name.endswith(ext) for ext in ARCHIVE_EXTS)
                is_binary = any(name.endswith(ext) for ext in (".dll", ".so", ".dylib"))
                if is_binary:
                    continue
                if inc_assets and not is_archive:
                    # Already have loose .incs — skip unrelated loose files
                    # (README, license, etc.).
                    continue
                add(asset)

        if not chosen:
            names = ", ".join(a.get("name", "?") for a in assets)
            raise RuntimeError(
                f"No include assets found in release. Available assets: {names}"
            )

    LOG.info(
        "Selected asset(s): %s",
        ", ".join(a.get("name", "?") for a in chosen),
    )
    return chosen


# ---------------------------------------------------------------------------
# Download / extract
# ---------------------------------------------------------------------------

def is_archive_name(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(ext) for ext in ARCHIVE_EXTS)


def download_to(path: Path, url: str) -> None:
    LOG.info("Downloading %s", url)
    data = http_get(url, binary=True)
    assert isinstance(data, bytes)
    path.write_bytes(data)
    LOG.info("Saved %s (%d bytes)", path, len(data))


def extract_archive(archive_path: Path, dest: Path) -> None:
    name = archive_path.name.lower()
    LOG.info("Extracting %s → %s", archive_path.name, dest)
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(dest)
        return
    # tar.* family
    with tarfile.open(archive_path, "r:*") as tf:
        # Python 3.12+ supports filter=; use when available for safety.
        try:
            tf.extractall(dest, filter=tarfile.data_filter)  # type: ignore[call-arg]
        except (TypeError, AttributeError):
            tf.extractall(dest)


def collect_files(root: Path, *, skip_git: bool = False) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if skip_git and ".git" in path.parts:
            continue
        files.append(path)
    return files


def _rmtree_force(path: Path) -> None:
    def _handle_remove_error(func, path_str: str, _exc: object) -> None:
        try:
            os.chmod(path_str, stat.S_IWRITE | stat.S_IREAD)
            func(path_str)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_remove_error)
    else:
        shutil.rmtree(path, onerror=_handle_remove_error)


@contextlib.contextmanager
def _temp_work_dir(prefix: str = "omPackager_") -> Iterator[Path]:
    """
    Temporary directory whose cleanup handles Windows read-only files
    (such as .git/objects/pack/* created by git clone) without raising.
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield tmp_dir
    finally:
        try:
            _rmtree_force(tmp_dir)
        except OSError as exc:
            LOG.debug("Could not fully remove temp dir %s: %s", tmp_dir, exc)


def _run_git(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        return subprocess.run(
            ["git", *args],
            check=True,
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd else None,
            env=env,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "git is required to clone source for include fallbacks "
            "(untagged includes, empty include releases, or component/plugin "
            "releases without .inc assets), but was not found on PATH."
        ) from exc


def git_clone(owner: str, repo: str, dest: Path, *, ref: str | None = None) -> Path:
    """
    Shallow-clone the repository into dest/repo.
    When ref is set, check out that tag/branch (the commit associated with the version).
    When ref is None, clone the default branch (latest code).
    Requires git on PATH.
    """
    dest.mkdir(parents=True, exist_ok=True)
    clone_dir = dest / repo
    url = github_clone_url(owner, repo)
    what = f"{owner}/{repo}" + (f"@{ref}" if ref else "")

    try:
        if ref is None:
            LOG.info("Cloning latest %s/%s → %s", owner, repo, clone_dir)
            _run_git(["clone", "--depth", "1", "--single-branch", url, str(clone_dir)])
            return clone_dir

        LOG.info("Cloning %s/%s @ %s → %s", owner, repo, ref, clone_dir)
        # Fast path: works when the ref is advertised as a remote branch/tag tip.
        try:
            _run_git(
                [
                    "clone",
                    "--depth",
                    "1",
                    "--single-branch",
                    "--branch",
                    ref,
                    url,
                    str(clone_dir),
                ]
            )
            return clone_dir
        except subprocess.CalledProcessError as clone_exc:
            detail = (clone_exc.stderr or clone_exc.stdout or "").strip()
            LOG.debug("Direct clone --branch %s failed (%s); fetching tag ref", ref, detail)
            if clone_dir.exists():
                _rmtree_force(clone_dir)

        # Explicit tag fetch — covers release tags that clone --branch missed.
        clone_dir.mkdir(parents=True, exist_ok=True)
        _run_git(["init"], cwd=clone_dir)
        _run_git(["remote", "add", "origin", url], cwd=clone_dir)
        fetch_error: Exception | None = None
        for fetch_ref in (f"refs/tags/{ref}:refs/tags/{ref}", f"{ref}:{ref}"):
            try:
                _run_git(["fetch", "--depth", "1", "origin", fetch_ref], cwd=clone_dir)
                _run_git(["checkout", "--force", "FETCH_HEAD"], cwd=clone_dir)
                return clone_dir
            except subprocess.CalledProcessError as exc:
                fetch_error = exc
                continue
        detail = ""
        if isinstance(fetch_error, subprocess.CalledProcessError):
            detail = (fetch_error.stderr or fetch_error.stdout or "").strip()
        raise RuntimeError(
            f"git clone failed for {what}: could not resolve tag/branch {ref!r}. {detail}"
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"git clone failed for {what}: {detail or exc}") from exc


def git_clone_latest(owner: str, repo: str, dest: Path) -> Path:
    """Shallow-clone the repository default branch into dest/repo."""
    return git_clone(owner, repo, dest, ref=None)


def git_rev_parse_head(repo_dir: Path) -> str:
    result = _run_git(["rev-parse", "HEAD"], cwd=repo_dir)
    return (result.stdout or "").strip().lower()


_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def resolve_remote_head_sha(owner: str, repo: str, *, retries: int = 2) -> str | None:
    """Return the remote default-branch tip SHA, or None if it cannot be resolved."""
    url = github_clone_url(owner, repo)
    attempts = max(1, retries)
    for attempt in range(1, attempts + 1):
        try:
            result = _run_git(["ls-remote", url, "HEAD"])
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            LOG.debug(
                "git ls-remote failed for %s/%s (attempt %d/%d): %s",
                owner,
                repo,
                attempt,
                attempts,
                exc,
            )
            if attempt < attempts:
                time.sleep(0.5)
                continue
            return None
        for line in (result.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "HEAD":
                sha = parts[0].strip().lower()
                if _HEX_SHA_RE.match(sha):
                    return sha
        LOG.debug("git ls-remote returned no HEAD ref for %s/%s", owner, repo)
        return None
    return None


def install_includes_from_git(
    owner: str,
    repo: str,
    project_root: Path,
    *,
    ref: str | None = None,
    target_os: str,
    target_arch: str,
    exclude: Iterable[str] | None = None,
    excluded_out: list[str] | None = None,
    skipped_out: list[str] | None = None,
) -> tuple[list[str], str | None]:
    """
    Clone source (latest or a specific tag/ref) and install .inc files.
    Returns (installed relative paths, resolved HEAD sha when available).
    """
    with _temp_work_dir(prefix="omPackager_") as work:
        clone_dir = git_clone(owner, repo, work, ref=ref)
        head_sha: str | None = None
        try:
            head_sha = git_rev_parse_head(clone_dir)
        except (RuntimeError, subprocess.CalledProcessError):
            head_sha = None
        files = collect_files(clone_dir, skip_git=True)
        if not files:
            what = f"{owner}/{repo}" + (f"@{ref}" if ref else "")
            raise RuntimeError(f"No files found after cloning {what}.")
        installed = install_from_files(
            files,
            pkg_type="includes",
            project_root=project_root,
            target_os=target_os,
            target_arch=target_arch,
            exclude=exclude,
            base_dir=clone_dir,
            excluded_out=excluded_out,
            skipped_out=skipped_out,
        )
        return installed, head_sha


def is_binary_candidate(path: Path, allowed_exts: set[str]) -> bool:
    return path.suffix.lower() in allowed_exts


def is_root_shared_binary(path: Path) -> bool:
    """True for legacy shared libs (log-core / log-core2) that belong in project root."""
    return path.stem.lower() in ROOT_SHARED_BINARY_STEMS


def filter_binaries_for_os(paths: Iterable[Path], target_os: str) -> list[Path]:
    """Keep binaries matching the current OS; drop clearly wrong-OS files."""
    result: list[Path] = []
    for path in paths:
        ext = path.suffix.lower()
        name = path.name.lower()
        if target_os == "windows":
            if ext == ".so" or (_name_has_any(name, LINUX_HINTS) and ext != ".dll"):
                LOG.debug("Ignoring non-Windows binary: %s", path)
                continue
            if ext in {".dll", ".dylib"} or _name_has_any(name, WIN_HINTS):
                result.append(path)
            elif ext in COMPONENT_EXTS:
                # Unknown platform marker — skip to avoid mixing.
                LOG.debug("Ignoring ambiguous binary on Windows: %s", path)
        else:
            if ext == ".dll" or (_name_has_any(name, WIN_HINTS) and ext != ".so"):
                LOG.debug("Ignoring non-Linux binary: %s", path)
                continue
            if ext in {".so", ".dylib"} or _name_has_any(name, LINUX_HINTS):
                result.append(path)
            elif ext in COMPONENT_EXTS:
                LOG.debug("Ignoring ambiguous binary on Linux: %s", path)
    return result


def prefer_arch(paths: list[Path], target_arch: str) -> list[Path]:
    """
    Drop clearly 64-bit binaries and prefer x86 when both are present.
    target_arch is accepted for call-site compatibility; 64-bit builds are always skipped.
    """
    del target_arch  # 64-bit releases are skipped regardless of host arch.
    if not paths:
        return paths

    non_x64 = [p for p in paths if not _name_has_any(p.name, X64_HINTS)]
    if not non_x64:
        LOG.debug(
            "All candidate binaries look 64-bit; skipping: %s",
            ", ".join(p.name for p in paths),
        )
        return []

    x86 = [p for p in non_x64 if _name_has_any(p.name, X86_HINTS)]
    if x86:
        return x86
    return non_x64


def prefer_static_ssl(paths: list[Path], target_os: str) -> list[Path]:
    """
    When both static and dynamic SSL Linux builds are present, keep static.
    No-op on Windows or when linkage is not advertised in the filename.
    """
    if target_os != "linux" or len(paths) <= 1:
        return paths

    static = [p for p in paths if _name_has_any(p.name, STATIC_HINTS)]
    dynamic = [p for p in paths if _name_has_any(p.name, DYNAMIC_HINTS)]
    if static and dynamic:
        LOG.debug(
            "Preferring static SSL binary over dynamic: %s",
            ", ".join(p.name for p in static),
        )
        return static
    if static:
        return static
    return paths


def copy_into(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    shutil.copy2(src, dest)
    return dest


def find_amx_assembly_dir(path: Path, base_dir: Path | None = None) -> Path | None:
    """
    Return the amx_assembly directory that contains path, if any.
    Search stops at base_dir so staging/clone parents are ignored.
    """
    current = path if path.is_dir() else path.parent
    base_resolved = base_dir.resolve() if base_dir is not None else None
    while True:
        if current.name.lower() == AMX_ASSEMBLY_DIRNAME:
            return current
        if base_resolved is not None:
            try:
                if current.resolve() == base_resolved:
                    return None
            except OSError:
                if current == base_dir:
                    return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def install_amx_assembly_files(
    files: list[Path],
    *,
    project_root: Path,
    base_dir: Path | None = None,
) -> tuple[list[str], list[Path]]:
    """
    Copy every file that lives under an amx_assembly/ folder into
    includes/amx_assembly/, preserving relative paths.
    Returns (installed relative paths, remaining files outside those folders).
    """
    includes_dir = project_root / "includes"
    installed: list[str] = []
    remaining: list[Path] = []
    copied_roots: set[str] = set()

    for path in files:
        asm_root = find_amx_assembly_dir(path, base_dir)
        if asm_root is None:
            remaining.append(path)
            continue
        try:
            rel_inside = path.relative_to(asm_root)
        except ValueError:
            remaining.append(path)
            continue
        dest = includes_dir / AMX_ASSEMBLY_DIRNAME / rel_inside
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        rel = f"includes/{AMX_ASSEMBLY_DIRNAME}/{rel_inside.as_posix()}"
        installed.append(rel)
        copied_roots.add(str(asm_root))
        LOG.info("Installed amx_assembly file → %s", dest)

    if copied_roots:
        LOG.info(
            "Copied %d amx_assembly folder(s) into %s",
            len(copied_roots),
            includes_dir / AMX_ASSEMBLY_DIRNAME,
        )
    return installed, remaining


def _relative_posix(path: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            return path.relative_to(base_dir).as_posix()
        except ValueError:
            pass
    return path.as_posix().replace("\\", "/")


def is_excluded(
    path: Path,
    patterns: Iterable[str],
    *,
    base_dir: Path | None = None,
) -> bool:
    """
    Return True if path matches any exclude pattern.
    Patterns are matched case-insensitively against the basename and the
    relative (or full) POSIX path (supports globs like '*.inc', 'a_samp.inc', '*/docs/*').
    """
    if not patterns:
        return False
    name_l = path.name.lower()
    posix_l = _relative_posix(path, base_dir).lower()
    leading_posix_l = posix_l if posix_l.startswith("/") else "/" + posix_l
    for raw in patterns:
        pattern = (raw or "").strip().replace("\\", "/")
        if not pattern:
            continue
        pattern_l = pattern.lower()
        if (
            fnmatch.fnmatch(name_l, pattern_l)
            or fnmatch.fnmatch(posix_l, pattern_l)
            or fnmatch.fnmatch(leading_posix_l, pattern_l)
        ):
            return True
        # Also allow plain path-fragment exclusions without glob metacharacters.
        if "*" not in pattern_l and "?" not in pattern_l and "[" not in pattern_l:
            if name_l == pattern_l or leading_posix_l.endswith("/" + pattern_l) or pattern_l in posix_l:
                return True
    return False


def apply_excludes(
    files: list[Path],
    exclude: Iterable[str],
    *,
    base_dir: Path | None = None,
    excluded_out: list[str] | None = None,
) -> list[Path]:
    """Filter out files matching exclude patterns; log each skip."""
    patterns = [p for p in exclude if isinstance(p, str) and p.strip()]
    if not patterns:
        return files
    kept: list[Path] = []
    for path in files:
        if is_excluded(path, patterns, base_dir=base_dir):
            LOG.info("Excluded %s", path.name)
            if excluded_out is not None:
                excluded_out.append(_relative_posix(path, base_dir))
            continue
        kept.append(path)
    return kept


def is_sampctl_generated_version_inc(path: Path) -> bool:
    """
    True for sampctl-generated '*_version.inc' stubs.
    Requires both the filename suffix and a sampctl generation marker in the body.
    """
    if not path.name.lower().endswith("_version.inc"):
        return False
    try:
        # These stubs are tiny; read a modest prefix to detect the marker.
        text = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return False
    lower = text.lower()
    return "sampctl" in lower and "generated" in lower


# ---------------------------------------------------------------------------
# Install logic
# ---------------------------------------------------------------------------

def install_from_files(
    files: list[Path],
    *,
    pkg_type: str,
    project_root: Path,
    target_os: str,
    target_arch: str,
    exclude: Iterable[str] | None = None,
    base_dir: Path | None = None,
    excluded_out: list[str] | None = None,
    skipped_out: list[str] | None = None,
) -> list[str]:
    """Install files into the project; return relative paths that were written."""
    includes_dir = project_root / "includes"
    components_dir = project_root / "components"
    plugins_dir = project_root / "plugins"
    installed: list[str] = []

    files = apply_excludes(
        list(files),
        exclude or [],
        base_dir=base_dir,
        excluded_out=excluded_out,
    )

    # Keep amx_assembly trees intact under includes/ instead of flattening .incs.
    asm_installed, files = install_amx_assembly_files(
        files,
        project_root=project_root,
        base_dir=base_dir,
    )
    installed.extend(asm_installed)

    inc_files = [p for p in files if p.suffix.lower() == INCLUDE_EXT]
    seen_incs: set[str] = set()
    unique_incs: list[Path] = []
    for inc in inc_files:
        key = inc.name.lower()
        if key in seen_incs:
            continue
        seen_incs.add(key)
        if is_sampctl_generated_version_inc(inc):
            LOG.info("Skipped sampctl-generated version include %s", inc.name)
            if skipped_out is not None:
                skipped_out.append(_relative_posix(inc, base_dir))
            continue
        unique_incs.append(inc)
    inc_files = unique_incs
    for inc in inc_files:
        dest = copy_into(inc, includes_dir)
        installed.append(f"includes/{dest.name}")
        LOG.info("Installed include → %s", dest)

    if pkg_type == "includes":
        if not inc_files and not asm_installed:
            LOG.warning("No .inc files found in include package.")
        return installed

    if pkg_type == "components":
        allowed = COMPONENT_EXTS
        dest_dir = components_dir
        label = "component"
        rel_prefix = "components"
    else:
        allowed = PLUGIN_EXTS
        dest_dir = plugins_dir
        label = "plugin"
        rel_prefix = "plugins"

    binaries = [p for p in files if is_binary_candidate(p, allowed)]
    binaries = filter_binaries_for_os(binaries, target_os)
    binaries = prefer_arch(binaries, target_arch)
    binaries = prefer_static_ssl(binaries, target_os)
    # Prefer one file per basename when a loose binary and an archive both ship it.
    deduped: list[Path] = []
    seen_names: set[str] = set()
    for binary in binaries:
        key = binary.name.lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        deduped.append(binary)
    binaries = deduped

    shared = [p for p in binaries if is_root_shared_binary(p)]
    plugins_or_components = [p for p in binaries if not is_root_shared_binary(p)]

    if not shared and not plugins_or_components:
        raise RuntimeError(
            f"No matching {label} binary found for {target_os}/{target_arch}. "
            "The release may lack a build for this platform."
        )

    # log-core / log-core2 are shared SA-MP runtime libs — project root, not plugins/.
    for binary in shared:
        dest = copy_into(binary, project_root)
        installed.append(dest.name)
        LOG.info("Installed shared binary → %s (project root)", dest)

    for binary in plugins_or_components:
        dest = copy_into(binary, dest_dir)
        installed.append(f"{rel_prefix}/{dest.name}")
        LOG.info("Installed %s binary → %s", label, dest)

    return installed


# ---------------------------------------------------------------------------
# Install cache (.omp-pm-cache.json; retained name for existing projects)
# ---------------------------------------------------------------------------

def cache_path(project_root: Path) -> Path:
    return project_root / CACHE_FILENAME


def _normalize_cache_key(raw_key: str) -> str:
    if "|" not in raw_key:
        return raw_key.strip().lower()
    pkg_type, rest = raw_key.split("|", 1)
    return f"{pkg_type.strip().lower()}|{rest.strip().lower()}"


def normalize_rel_path(rel: object) -> str | None:
    """
    Normalize a cached relative path to POSIX form ('includes/foo.inc', 'log-core.so').
    Returns None if empty or unsafe (contains '..').
    """
    if not isinstance(rel, str):
        return None
    cleaned = rel.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return None
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def normalize_version(version: object) -> str | None:
    if not isinstance(version, str):
        return None
    val = version.strip()
    if not val:
        return None
    if val.lower().startswith("git:"):
        return "git:" + val[4:].strip().lower()
    return val


def load_cache(project_root: Path) -> dict:
    path = cache_path(project_root)
    if not path.is_file():
        return {"version": CACHE_FORMAT_VERSION, "packages": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("Ignoring unreadable cache %s (%s)", path, exc)
        return {"version": CACHE_FORMAT_VERSION, "packages": {}}
    if not isinstance(data, dict):
        return {"version": CACHE_FORMAT_VERSION, "packages": {}}
    raw_packages = data.get("packages")
    packages: dict[str, dict] = {}
    if isinstance(raw_packages, dict):
        for k, v in raw_packages.items():
            if isinstance(k, str) and isinstance(v, dict):
                packages[_normalize_cache_key(k)] = v
    return {"version": CACHE_FORMAT_VERSION, "packages": packages}


def _clear_windows_file_attrs(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    if os.name == "nt":
        try:
            import ctypes  # noqa: PLC0415

            FILE_ATTRIBUTE_NORMAL = 0x80
            ctypes.windll.kernel32.SetFileAttributesW(str(path), FILE_ATTRIBUTE_NORMAL)
        except Exception:  # noqa: BLE001
            pass


def save_cache(project_root: Path, cache: dict) -> None:
    project_root.mkdir(parents=True, exist_ok=True)
    path = cache_path(project_root)
    payload = {
        "version": CACHE_FORMAT_VERSION,
        "packages": cache.get("packages") or {},
    }
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=project_root,
            prefix=f"{CACHE_FILENAME}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.replace(tmp_path, path)
        except PermissionError:
            if os.name == "nt" and path.exists():
                _clear_windows_file_attrs(path)
                os.replace(tmp_path, path)
            else:
                raise
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    LOG.debug("Wrote cache %s", path)


def package_cache_key(pkg_type: str, owner: str, repo: str) -> str:
    return f"{pkg_type.strip().lower()}|{owner.strip().lower()}/{repo.strip().lower()}"


def normalize_exclude(exclude: Iterable[str] | None) -> list[str]:
    return sorted({
        p.strip().replace("\\", "/").lower()
        for p in (exclude or [])
        if isinstance(p, str) and p.strip()
    })


def _exclude_allows_cache_hit(
    entry: dict,
    norm_files: list[str],
    exclude: Iterable[str] | None,
) -> tuple[bool, str]:
    """
    Determine whether the current exclude list is compatible with a cached entry.
    Adding an exclude rule only invalidates packages whose installed files match
    the newly added rule. Removing a rule only invalidates packages that had a
    recorded excluded file matching the removed rule (or legacy entries that
    lack 'excluded_files').
    """
    cached_exclude = set(normalize_exclude(entry.get("exclude")))
    current_exclude = set(normalize_exclude(exclude))
    if cached_exclude == current_exclude:
        return True, ""

    added = current_exclude - cached_exclude
    removed = cached_exclude - current_exclude

    if added:
        for rel in norm_files:
            if is_excluded(Path(rel), added):
                return False, f"added exclude pattern matches installed file {rel}"

    if removed:
        if "excluded_files" not in entry or not isinstance(entry.get("excluded_files"), list):
            return False, "exclude pattern removed on legacy cache entry without excluded_files"
        for raw_ex in entry["excluded_files"]:
            if not isinstance(raw_ex, str) or not raw_ex.strip():
                continue
            if not is_excluded(Path(raw_ex.replace("\\", "/")), current_exclude):
                return False, f"previously excluded file {raw_ex} is no longer excluded"

    return True, ""


def cache_entry_fresh(
    project_root: Path,
    entry: dict | None,
    *,
    version: str,
    exclude: Iterable[str] | None,
) -> bool:
    """True when cached version/exclude match and every recorded file still exists."""
    if not entry or not isinstance(entry, dict):
        LOG.debug("Cache miss: no entry")
        return False
    cached_ver = normalize_version(entry.get("version"))
    want_ver = normalize_version(version)
    if not cached_ver or not want_ver or cached_ver != want_ver:
        LOG.debug("Cache miss: version mismatch (cached=%r, want=%r)", cached_ver, want_ver)
        return False

    files = entry.get("files")
    if not isinstance(files, list):
        LOG.debug("Cache miss: invalid files field")
        return False
    has_recorded_skips = bool(entry.get("excluded_files")) or bool(entry.get("skipped_files"))
    if not files and not has_recorded_skips:
        LOG.debug("Cache miss: empty files list")
        return False

    norm_files: list[str] = []
    for rel in files:
        norm = normalize_rel_path(rel)
        if norm is None:
            LOG.debug("Cache miss: invalid cached file path %r", rel)
            return False
        norm_files.append(norm)

    exclude_ok, exclude_reason = _exclude_allows_cache_hit(entry, norm_files, exclude)
    if not exclude_ok:
        LOG.debug("Cache miss: %s", exclude_reason)
        return False

    for norm in norm_files:
        if not project_root.joinpath(*norm.split("/")).is_file():
            LOG.debug("Cache miss: missing file %s", norm)
            return False
    return True


def remember_package(
    cache: dict,
    *,
    pkg_type: str,
    owner: str,
    repo: str,
    version: str,
    files: list[str],
    exclude: Iterable[str] | None,
    excluded_files: Iterable[str] | None = None,
    skipped_files: Iterable[str] | None = None,
) -> None:
    key = package_cache_key(pkg_type, owner, repo)
    norm_files = sorted({
        norm
        for f in files
        if (norm := normalize_rel_path(f)) is not None
    })
    norm_excluded = sorted({
        norm
        for f in (excluded_files or [])
        if (norm := normalize_rel_path(f)) is not None
    })
    norm_skipped = sorted({
        norm
        for f in (skipped_files or [])
        if (norm := normalize_rel_path(f)) is not None
    })
    entry: dict[str, object] = {
        "type": pkg_type,
        "owner": owner,
        "repo": repo,
        "version": normalize_version(version) or version,
        "exclude": normalize_exclude(exclude),
        "files": norm_files,
        "excluded_files": norm_excluded,
    }
    if norm_skipped:
        entry["skipped_files"] = norm_skipped
    cache.setdefault("packages", {})[key] = entry


def download_and_stage(assets: list[dict], work: Path) -> list[Path]:
    """Download assets into work/, extract archives, return all staged files."""
    staged_root = work / "staged"
    staged_root.mkdir(parents=True, exist_ok=True)
    raw_dir = work / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    for asset in assets:
        name = asset.get("name") or "download.bin"
        url = asset.get("browser_download_url")
        if not url:
            raise RuntimeError(f"Asset {name!r} has no browser_download_url.")
        dest = raw_dir / name
        download_to(dest, url)

        if is_archive_name(name):
            extract_dir = staged_root / (dest.stem.replace(".tar", ""))
            extract_dir.mkdir(parents=True, exist_ok=True)
            extract_archive(dest, extract_dir)
        else:
            # Loose file (binary or .inc) — place directly into staged.
            shutil.copy2(dest, staged_root / name)

    return collect_files(staged_root)


def install_package(
    spec: str,
    *,
    pkg_type: str,
    project_root: Path,
    target_os: str,
    target_arch: str,
    exclude: Iterable[str] | None = None,
    cache: dict | None = None,
) -> str:
    """
    Install one package. Returns 'installed' or 'skipped'.
    When cache is provided, skip download/clone if the version is unchanged and
    every previously installed file is still present under the project folders.
    """
    owner, repo, tag = parse_specifier(spec)
    label = tag if tag else "latest (git)"
    LOG.info("=== Installing %s: %s/%s @ %s ===", pkg_type, owner, repo, label)

    cache_key = package_cache_key(pkg_type, owner, repo)
    cached = None
    if cache is not None:
        cached = (cache.get("packages") or {}).get(cache_key)

    def maybe_skip(version: str) -> bool:
        if cache is None:
            return False
        if cache_entry_fresh(project_root, cached, version=version, exclude=exclude):
            LOG.info(
                "Skipping %s/%s @ %s — version unchanged and cached files present",
                owner,
                repo,
                version,
            )
            return True
        return False

    # Untagged specs are only valid for include packages: clone latest source and
    # install .inc files. Components/plugins still require a release tag.
    if tag is None:
        if pkg_type != "includes":
            raise ValueError(
                f"{pkg_type} packages require a version tag "
                f"(e.g. github.com/{owner}/{repo}:1.0.0). "
                "Untagged specs are only allowed for includes."
            )
        # Light check: remote HEAD SHA vs cache (no clone if unchanged).
        head = resolve_remote_head_sha(owner, repo)
        if head and maybe_skip(f"git:{head}"):
            return "skipped"

        excluded_files: list[str] = []
        skipped_files: list[str] = []
        installed, head_sha = install_includes_from_git(
            owner,
            repo,
            project_root,
            ref=None,
            target_os=target_os,
            target_arch=target_arch,
            exclude=exclude,
            excluded_out=excluded_files,
            skipped_out=skipped_files,
        )
        version = f"git:{head_sha}" if head_sha else "git:latest"
        if cache is not None:
            remember_package(
                cache,
                pkg_type=pkg_type,
                owner=owner,
                repo=repo,
                version=version,
                files=installed,
                exclude=exclude,
                excluded_files=excluded_files,
                skipped_files=skipped_files,
            )
        LOG.info("Done: %s/%s @ %s", owner, repo, version)
        return "installed"

    # Tagged packages: skip before hitting the Releases API when cache is fresh.
    if maybe_skip(tag):
        return "skipped"

    release = fetch_release(owner, repo, tag)
    assets = release.get("assets") or []

    # Tagged include with an empty release: clone the tag commit and take .incs.
    if not assets and pkg_type == "includes":
        git_ref = release.get("tag_name") or tag
        LOG.info(
            "Release %s/%s @ %s has no assets; cloning tag commit instead",
            owner,
            repo,
            git_ref,
        )
        excluded_files = []
        skipped_files = []
        installed, _head_sha = install_includes_from_git(
            owner,
            repo,
            project_root,
            ref=git_ref,
            target_os=target_os,
            target_arch=target_arch,
            exclude=exclude,
            excluded_out=excluded_files,
            skipped_out=skipped_files,
        )
        if cache is not None:
            remember_package(
                cache,
                pkg_type=pkg_type,
                owner=owner,
                repo=repo,
                version=tag,
                files=installed,
                exclude=exclude,
                excluded_files=excluded_files,
                skipped_files=skipped_files,
            )
        LOG.info("Done: %s/%s @ %s (git tag)", owner, repo, git_ref)
        return "installed"

    need_binary = pkg_type in ("components", "plugins")
    chosen = select_assets(assets, target_os, target_arch, need_binary=need_binary)
    chosen_has_loose = any(
        not is_archive_name(a.get("name") or "") and not _is_inc_asset(a.get("name") or "")
        for a in chosen
    )

    excluded_files = []
    skipped_files = []
    with _temp_work_dir(prefix="omPackager_") as work:
        files = download_and_stage(chosen, work)
        if not files:
            raise RuntimeError(f"No files found after downloading {owner}/{repo}@{tag}.")
        installed = install_from_files(
            files,
            pkg_type=pkg_type,
            project_root=project_root,
            target_os=target_os,
            target_arch=target_arch,
            exclude=exclude,
            base_dir=work / "staged",
            excluded_out=excluded_files,
            skipped_out=skipped_files,
        )

    # Components/plugins often ship loose binaries without .inc assets. When no
    # include was installed from the release, clone the latest default-branch
    # commit and search there for .inc files (not the release tag commit).
    if need_binary and not any(path.startswith("includes/") for path in installed):
        reason = (
            "loose release files had no .inc"
            if chosen_has_loose
            else "release assets had no .inc"
        )
        LOG.info(
            "No .inc installed from release (%s); cloning latest %s/%s for includes",
            reason,
            owner,
            repo,
        )
        try:
            more_incs, head_sha = install_includes_from_git(
                owner,
                repo,
                project_root,
                ref=None,
                target_os=target_os,
                target_arch=target_arch,
                exclude=exclude,
                excluded_out=excluded_files,
                skipped_out=skipped_files,
            )
            if more_incs:
                installed = list(dict.fromkeys([*installed, *more_incs]))
            else:
                LOG.warning(
                    "Cloned latest %s/%s%s but found no .inc files to install",
                    owner,
                    repo,
                    f" @ {head_sha[:12]}" if head_sha else "",
                )
        except (ValueError, RuntimeError) as exc:
            LOG.warning(
                "Could not clone latest %s/%s for .inc fallback: %s",
                owner,
                repo,
                exc,
            )

    if cache is not None:
        remember_package(
            cache,
            pkg_type=pkg_type,
            owner=owner,
            repo=repo,
            version=tag,
            files=installed,
            exclude=exclude,
            excluded_files=excluded_files,
            skipped_files=skipped_files,
        )
    LOG.info("Done: %s/%s @ %s", owner, repo, tag)
    return "installed"


def ensure_project_dirs(project_root: Path) -> None:
    for name in ("components", "plugins", "includes"):
        path = project_root / name
        path.mkdir(parents=True, exist_ok=True)
        LOG.debug("Ensured directory %s", path)


PKG_ARRAY_KEYS = ("components", "plugins", "includes")

# Singular CLI type → packages.json array key / install_package pkg_type.
CLI_TYPE_TO_ARRAY = {
    "component": "components",
    "plugin": "plugins",
    "include": "includes",
}


def empty_packages_data() -> dict:
    return {
        "components": [],
        "plugins": [],
        "includes": [],
        "exclude": [],
    }


def load_packages(path: Path, *, create_if_missing: bool = False) -> dict:
    if not path.is_file():
        if create_if_missing:
            LOG.info("Creating packages file %s", path)
            data = empty_packages_data()
            save_packages(path, data)
            return data
        raise RuntimeError(f"Packages file not found: {path}")

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON in {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise RuntimeError("packages.json must be a JSON object with components/plugins/includes arrays.")

    for key in PKG_ARRAY_KEYS:
        value = data.get(key, [])
        if value is None:
            data[key] = []
        elif not isinstance(value, list):
            raise RuntimeError(f"packages.json key {key!r} must be an array of package specifiers.")
        else:
            for i, item in enumerate(value):
                if not isinstance(item, str) or not item.strip():
                    raise RuntimeError(f"packages.json[{key}][{i}] must be a non-empty string specifier.")

    exclude = data.get("exclude", [])
    if exclude is None:
        data["exclude"] = []
    elif not isinstance(exclude, list):
        raise RuntimeError("packages.json key 'exclude' must be an array of filename/glob patterns.")
    else:
        for i, item in enumerate(exclude):
            if not isinstance(item, str) or not item.strip():
                raise RuntimeError(f"packages.json[exclude][{i}] must be a non-empty string pattern.")
        data["exclude"] = exclude
    return data


def save_packages(path: Path, data: dict) -> None:
    """Atomically write packages.json, preserving key order."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {}
    for key in PKG_ARRAY_KEYS:
        payload[key] = list(data.get(key) or [])
    if "exclude" in data or data.get("exclude") is not None:
        payload["exclude"] = list(data.get("exclude") or [])
    # Preserve any extra top-level keys the user may have added.
    for key, value in data.items():
        if key not in payload:
            payload[key] = value
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.replace(tmp_path, path)
        except PermissionError:
            if os.name == "nt" and path.exists():
                _clear_windows_file_attrs(path)
                os.replace(tmp_path, path)
            else:
                raise
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    LOG.debug("Wrote packages file %s", path)


def spec_identity(spec: str) -> tuple[str, str, str | None]:
    """Normalized (owner_lower, repo_lower, tag_or_none) for comparing package entries."""
    owner, repo, tag = parse_specifier(spec)
    return owner.lower(), repo.lower(), tag


def _tag_key(tag: str | None) -> str | None:
    return tag.lower() if isinstance(tag, str) and tag else None


def find_package_entry(
    data: dict,
    repo_url: str,
) -> tuple[str, str, int] | None:
    """
    Locate repo_url in packages.json.
    Returns (array_key, stored_entry_string, index) or None.

    Accepts an exact copy of the stored packages.json string, including JSON
    wrapping quotes/commas, and the same specifier variants install accepts
    (https vs bare, .git, trailing slash, owner/repo/tag case). If the CLI
    specifier omits a tag, a unique owner/repo match is used.
    """
    needle_raw = (repo_url or "").strip()
    needle = normalize_cli_specifier(repo_url)

    # Pass 1: exact / sanitized string match against the stored entry.
    for key in PKG_ARRAY_KEYS:
        entries = data.get(key) or []
        for i, entry in enumerate(entries):
            if not isinstance(entry, str) or not entry.strip():
                continue
            stored = entry.strip()
            if stored == needle_raw or stored == needle:
                return key, entry, i
            if normalize_cli_specifier(stored) == needle:
                return key, entry, i

    # Pass 2: owner/repo + tag identity (https/.git/slash/case insensitive).
    try:
        want_owner, want_repo, want_tag = spec_identity(needle or needle_raw)
    except ValueError:
        return None
    want_tag_key = _tag_key(want_tag)
    owner_repo_hits: list[tuple[str, str, int]] = []
    tag_hits: list[tuple[str, str, int]] = []
    for key in PKG_ARRAY_KEYS:
        entries = data.get(key) or []
        for i, entry in enumerate(entries):
            if not isinstance(entry, str) or not entry.strip():
                continue
            try:
                got_owner, got_repo, got_tag = spec_identity(entry)
            except ValueError:
                continue
            if got_owner != want_owner or got_repo != want_repo:
                continue
            hit = (key, entry, i)
            owner_repo_hits.append(hit)
            if _tag_key(got_tag) == want_tag_key:
                tag_hits.append(hit)

    if len(tag_hits) == 1:
        return tag_hits[0]
    if len(tag_hits) > 1:
        # Ambiguous duplicate listings — prefer the first exact-array hit.
        return tag_hits[0]

    # Untagged CLI form: match the unique packages.json listing for that repo.
    if want_tag is None and len(owner_repo_hits) == 1:
        return owner_repo_hits[0]
    return None


def find_duplicate_in_array(data: dict, array_key: str, repo_url: str) -> str | None:
    """Return the existing entry string if owner/repo already appears under array_key."""
    try:
        want_owner, want_repo, _want_tag = spec_identity(repo_url)
    except ValueError:
        return None
    for entry in data.get(array_key) or []:
        if not isinstance(entry, str) or not entry.strip():
            continue
        try:
            owner, repo, _tag = spec_identity(entry)
        except ValueError:
            continue
        if owner == want_owner and repo == want_repo:
            return entry
    return None


def append_package_entry(data: dict, array_key: str, repo_url: str) -> None:
    entries = list(data.get(array_key) or [])
    entries.append(repo_url.strip())
    data[array_key] = entries


def remove_package_entry(data: dict, array_key: str, index: int) -> str:
    entries = list(data.get(array_key) or [])
    removed = entries.pop(index)
    data[array_key] = entries
    return removed


def forget_package(cache: dict, *, pkg_type: str, owner: str, repo: str) -> dict | None:
    """Remove a package from the install cache; return the removed entry if any."""
    key = package_cache_key(pkg_type, owner, repo)
    packages = cache.setdefault("packages", {})
    return packages.pop(key, None)


def _prune_empty_parents(path: Path, stop_at: Path) -> None:
    """Remove empty parent directories up to (but not including) stop_at."""
    current = path.parent
    stop = stop_at.resolve()
    while True:
        try:
            resolved = current.resolve()
        except OSError:
            break
        if resolved == stop:
            break
        try:
            resolved.relative_to(stop)
        except ValueError:
            break
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def delete_tracked_files(project_root: Path, files: Iterable[object]) -> list[str]:
    """Delete relative paths listed in a cache entry; return deleted paths."""
    deleted: list[str] = []
    includes_dir = project_root / "includes"
    for raw in files:
        norm = normalize_rel_path(raw)
        if norm is None:
            continue
        path = project_root.joinpath(*norm.split("/"))
        try:
            if path.is_file():
                path.unlink()
                deleted.append(norm)
                LOG.info("Deleted %s", path)
                if norm.startswith(f"includes/{AMX_ASSEMBLY_DIRNAME}/") or norm == f"includes/{AMX_ASSEMBLY_DIRNAME}":
                    _prune_empty_parents(path, includes_dir)
            elif path.is_dir() and (
                norm == f"includes/{AMX_ASSEMBLY_DIRNAME}"
                or norm.startswith(f"includes/{AMX_ASSEMBLY_DIRNAME}/")
            ):
                _rmtree_force(path)
                deleted.append(norm)
                LOG.info("Deleted %s", path)
                _prune_empty_parents(path, includes_dir)
            elif path.exists():
                LOG.warning("Skipping non-file path from cache: %s", path)
            else:
                LOG.debug("Cached file already absent: %s", path)
        except OSError as exc:
            LOG.warning("Could not delete %s: %s", path, exc)
    # If uninstall removed every tracked file, drop a leftover empty tree.
    asm_dir = includes_dir / AMX_ASSEMBLY_DIRNAME
    if asm_dir.is_dir():
        try:
            next(asm_dir.rglob("*"))
        except StopIteration:
            try:
                asm_dir.rmdir()
                LOG.info("Deleted empty %s", asm_dir)
            except OSError:
                pass
    return deleted


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def normalize_argv(argv: list[str]) -> list[str]:
    """
    Rewrite legacy `omPackager.py [options] packages.json` into
    `omPackager.py [options] -p packages.json` so subcommands can coexist.
    """
    if not argv:
        return argv
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help", "--version"):
            return argv
        if arg in ("-v", "--verbose"):
            i += 1
            continue
        if arg in ("-C", "--project-root", "-p", "--packages"):
            i += 2
            continue
        if arg.startswith("--project-root=") or arg.startswith("--packages="):
            i += 1
            continue
        if arg in ("install", "uninstall"):
            return argv
        # First bare positional → packages file for default sync.
        return [*argv[:i], "-p", arg, *argv[i + 1 :]]
    return argv


def _add_common_cli_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    """
    Shared options for the top-level parser and each subcommand.
    Subparsers use suppress_defaults=True so values set on the parent
    (e.g. `omPackager.py -C srv install ...`) are not overwritten by child defaults.
    """
    packages_default: object = argparse.SUPPRESS if suppress_defaults else "packages.json"
    root_default: object = argparse.SUPPRESS if suppress_defaults else "."
    verbose_default: object = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument(
        "-p",
        "--packages",
        dest="packages_file",
        default=packages_default,
        help="Path to packages JSON file (default: packages.json)",
    )
    parser.add_argument(
        "-C",
        "--project-root",
        default=root_default,
        help="Project directory to install into (default: current directory)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=verbose_default,
        help="Enable debug logging",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omPackager.py",
        description=(
            "omPackager: install open.mp components, legacy SA-MP plugins, and include libraries.\n\n"
            "Default (no subcommand): sync every package listed in packages.json.\n"
            "  omPackager.py install <type> <repo-url>   add + install one package\n"
            "  omPackager.py uninstall <repo-url>        remove files + packages.json entry"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_cli_args(parser)
    parser.add_argument(
        "--version",
        action="version",
        version=f"omPackager {__version__}",
    )

    sub = parser.add_subparsers(dest="command")

    install_p = sub.add_parser(
        "install",
        help="Install one package and append it to packages.json",
        description=(
            "Fetch a single GitHub package (same tagged/untagged rules as sync) "
            "and append the specifier under components, plugins, or includes."
        ),
    )
    _add_common_cli_args(install_p, suppress_defaults=True)
    install_p.add_argument(
        "pkg_kind",
        metavar="TYPE",
        choices=sorted(CLI_TYPE_TO_ARRAY),
        help="Package kind: component, include, or plugin",
    )
    install_p.add_argument(
        "repo_url",
        metavar="REPO_URL",
        help="GitHub specifier, e.g. github.com/owner/repo:1.0.0 or https://github.com/owner/repo",
    )

    uninstall_p = sub.add_parser(
        "uninstall",
        help="Remove a package's files, packages.json entry, and cache entry",
        description=(
            "Look up REPO_URL in packages.json (exact string or same owner/repo/tag), "
            "delete tracked files from the project via .omp-pm-cache.json, then update "
            "packages.json and the cache."
        ),
    )
    _add_common_cli_args(uninstall_p, suppress_defaults=True)
    uninstall_p.add_argument(
        "repo_url",
        metavar="REPO_URL",
        help=(
            "GitHub specifier as listed in packages.json, or an equivalent form "
            "(https/bare, .git, trailing slash, JSON quotes)"
        ),
    )
    return parser


def cmd_sync(packages_path: Path, project_root: Path) -> int:
    data = load_packages(packages_path)
    ensure_project_dirs(project_root)
    exclude = data.get("exclude") or []
    if exclude:
        LOG.info("Exclude patterns: %s", ", ".join(exclude))

    cache = load_cache(project_root)
    LOG.debug("Cache file: %s", cache_path(project_root))

    plan = [
        ("components", data.get("components") or []),
        ("plugins", data.get("plugins") or []),
        ("includes", data.get("includes") or []),
    ]

    total = sum(len(items) for _, items in plan)
    if total == 0:
        LOG.warning("No packages listed in %s", packages_path)
        return 0

    target_os = detect_os()
    target_arch = detect_arch()
    errors: list[str] = []
    installed_count = 0
    skipped_count = 0
    for pkg_type, specs in plan:
        for spec in specs:
            try:
                result = install_package(
                    spec,
                    pkg_type=pkg_type,
                    project_root=project_root,
                    target_os=target_os,
                    target_arch=target_arch,
                    exclude=exclude,
                    cache=cache,
                )
                if result == "skipped":
                    skipped_count += 1
                else:
                    installed_count += 1
                    save_cache(project_root, cache)
            except (
                ValueError,
                RuntimeError,
                OSError,
                zipfile.BadZipFile,
                tarfile.TarError,
            ) as exc:
                LOG.error("[%s] %s — %s", pkg_type, spec, exc)
                errors.append(f"{pkg_type}: {spec}: {exc}")

    if errors:
        LOG.error("%d package(s) failed:", len(errors))
        for err in errors:
            LOG.error("  • %s", err)
        return 1

    LOG.info(
        "Finished %d package(s): %d installed, %d skipped (cache).",
        total,
        installed_count,
        skipped_count,
    )
    return 0


def cmd_install(
    packages_path: Path,
    project_root: Path,
    *,
    pkg_kind: str,
    repo_url: str,
) -> int:
    array_key = CLI_TYPE_TO_ARRAY[pkg_kind]
    spec = normalize_cli_specifier(repo_url)
    # Validate specifier early (also enforces tagged rules inside install_package).
    parse_specifier(spec)

    data = load_packages(packages_path, create_if_missing=True)
    existing = find_duplicate_in_array(data, array_key, spec)
    if existing is not None:
        raise RuntimeError(
            f"{array_key} already lists {existing!r}. "
            "Uninstall it first, or edit packages.json manually."
        )
    # Refuse if the same owner/repo is registered under any other array.
    for other_key in PKG_ARRAY_KEYS:
        if other_key == array_key:
            continue
        other = find_duplicate_in_array(data, other_key, spec)
        if other is not None:
            raise RuntimeError(
                f"Package already listed under {other_key} as {other!r}. "
                "Uninstall it first before installing as a different type."
            )

    ensure_project_dirs(project_root)
    exclude = data.get("exclude") or []
    if exclude:
        LOG.info("Exclude patterns: %s", ", ".join(exclude))

    cache = load_cache(project_root)
    target_os = detect_os()
    target_arch = detect_arch()

    result = install_package(
        spec,
        pkg_type=array_key,
        project_root=project_root,
        target_os=target_os,
        target_arch=target_arch,
        exclude=exclude,
        cache=cache,
    )
    append_package_entry(data, array_key, spec)
    save_packages(packages_path, data)
    save_cache(project_root, cache)

    LOG.info(
        "Added %s to %s[%s] (%s).",
        spec,
        packages_path.name,
        array_key,
        result,
    )
    return 0


def cmd_uninstall(
    packages_path: Path,
    project_root: Path,
    *,
    repo_url: str,
) -> int:
    data = load_packages(packages_path)
    found = find_package_entry(data, repo_url)
    if found is None:
        shown = normalize_cli_specifier(repo_url) or repo_url
        raise RuntimeError(
            f"Package {shown!r} not found in {packages_path}. "
            "Use the GitHub link as listed under components, plugins, or includes."
        )
    array_key, entry, index = found
    owner, repo, tag = parse_specifier(entry)
    label = tag if tag else "latest (git)"
    LOG.info("=== Uninstalling %s: %s/%s @ %s ===", array_key, owner, repo, label)

    cache = load_cache(project_root)
    removed_entry = forget_package(cache, pkg_type=array_key, owner=owner, repo=repo)
    deleted: list[str] = []
    if removed_entry and isinstance(removed_entry.get("files"), list):
        deleted = delete_tracked_files(project_root, removed_entry["files"])
    elif removed_entry is None:
        LOG.warning(
            "No cache entry for %s/%s — packages.json will be updated but "
            "installed files were not tracked (delete them manually if needed).",
            owner,
            repo,
        )
    else:
        LOG.info("Cache entry had no tracked files to delete.")

    remove_package_entry(data, array_key, index)
    save_packages(packages_path, data)
    save_cache(project_root, cache)

    LOG.info(
        "Removed %s from %s[%s]; deleted %d tracked file(s).",
        entry,
        packages_path.name,
        array_key,
        len(deleted),
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(normalize_argv(raw))

    verbose = bool(getattr(args, "verbose", False))
    packages_file = getattr(args, "packages_file", None) or "packages.json"
    project_root_arg = getattr(args, "project_root", None) or "."

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    packages_path = Path(packages_file).expanduser().resolve()
    project_root = Path(project_root_arg).expanduser().resolve()

    LOG.info("Platform: %s / %s", detect_os(), detect_arch())
    LOG.info("Project root: %s", project_root)
    LOG.info("Packages file: %s", packages_path)

    try:
        if args.command == "install":
            return cmd_install(
                packages_path,
                project_root,
                pkg_kind=args.pkg_kind,
                repo_url=args.repo_url,
            )
        if args.command == "uninstall":
            return cmd_uninstall(
                packages_path,
                project_root,
                repo_url=args.repo_url,
            )
        return cmd_sync(packages_path, project_root)
    except (ValueError, RuntimeError, OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
