#!/usr/bin/env python3
# coding: utf-8
"""Install / roll back the locally generated OpenResty.docset for Dash 7.2.1.

Imported by `openresty.py --install` (the generator calls
`install.install_docset(docset, dash_dir, version)`) and usable as a CLI.

Recommended (default) mode -- "local":
  1. Back up Dash preferences + old user-contributed OpenResty folder.
  2. Move `User Contributed/OpenResty` out of Dash into the backup.
  3. Atomically install the new docset as
     `~/Library/Application Support/Dash/DocSets/OpenResty/OpenResty.docset`.
  4. Relaunch Dash if it was running (or always, unless --no-relaunch).

Alternative mode -- "usercontrib":
  Replace `User Contributed/OpenResty/OpenResty.docset` in place and patch
  Info.plist DocSetPlatformFamily to `usercontribOpenResty` so Dash's
  DHUserRepo entry still matches.  See README.md for the trade-offs.

Rollback is a separate subcommand and never touches library.dash or prefs.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DASH_APP = Path("/Applications/Dash.app")
DEFAULT_DASH_DIR = Path.home() / "Library" / "Application Support" / "Dash"
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_BACKUP_ROOT = SCRIPT_DIR / "backups"

BUNDLE_NAME = "OpenResty"
KEYWORD = "openresty"
DOCSET_SUFFIX = "OpenResty.docset"
DOCSET_ROOTS = ("DocSets", "User Contributed", "GitHub", "Versioned DocSets")
MODE_LOCAL = "local"
MODE_USERCONTRIB = "usercontrib"
PLATFORM_BY_MODE = {
    MODE_LOCAL: "openresty",
    MODE_USERCONTRIB: "usercontribOpenResty",
}
OLD_USERCONTRIB_REL = Path("User Contributed") / "OpenResty"
LOCAL_INSTALL_REL = Path("DocSets") / "OpenResty" / DOCSET_SUFFIX
USERCONTRIB_INSTALL_REL = Path("User Contributed") / "OpenResty" / DOCSET_SUFFIX


class InstallError(RuntimeError):
    """A fatal, user-actionable install/rollback error."""


def log(message: str) -> None:
    print("[install] %s" % message, flush=True)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _run(cmd: Sequence[str], timeout: float = 30.0, check: bool = False) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            list(cmd), capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise InstallError("Required command not found: %s" % cmd[0]) from exc
    except subprocess.TimeoutExpired as exc:
        raise InstallError("Command timed out: %s" % " ".join(cmd)) from exc
    if check and result.returncode != 0:
        raise InstallError(
            "Command failed (%d): %s\n%s"
            % (result.returncode, " ".join(cmd), (result.stderr or result.stdout).strip())
        )
    return result


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_plist(path: Path) -> Dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
    except Exception as exc:  # noqa: BLE001
        raise InstallError("Cannot read plist %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise InstallError("Plist is not a dictionary: %s" % path)
    return data


def _tree_stats(root: Path) -> Tuple[int, int]:
    """Return (file count, total bytes) for regular files below root."""
    files = 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_file() and not p.is_symlink():
                files += 1
                total += p.stat().st_size
    return files, total


def norm_path(value: os.PathLike | str) -> str:
    return os.path.normpath(os.path.expanduser(str(value)))


def resolve_dash_dir(value: Optional[os.PathLike | str]) -> Path:
    """Resolve the Dash application-support directory."""
    if value is None or str(value) == "":
        return DEFAULT_DASH_DIR
    return Path(value).expanduser().resolve()


def is_real_dash_dir(path: Path) -> bool:
    try:
        return path.resolve() == DEFAULT_DASH_DIR.resolve()
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Dash process handling
# ---------------------------------------------------------------------------


def dash_pids() -> List[int]:
    """Return running Dash GUI process ids (exact process name match)."""
    for pattern in (["pgrep", "-x", "Dash"], ["pgrep", "-f", "^/Applications/Dash.app/Contents/MacOS/Dash$"]):
        try:
            result = subprocess.run(pattern, capture_output=True, text=True, timeout=10)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        pids = sorted({int(part) for part in result.stdout.split() if part.isdigit()})
        if pids:
            return pids
    return []


def dash_running() -> bool:
    return bool(dash_pids())


def quit_dash(timeout: float = 25.0) -> None:
    """Ask Dash to quit gracefully via AppleScript and wait for exit."""
    pids = dash_pids()
    if not pids:
        return
    log("Asking Dash to quit (pid %s) ..." % ", ".join(str(p) for p in pids))
    result = _run(
        ["osascript", "-e", 'tell application "Dash" to quit'],
        timeout=20.0,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise InstallError(
            "Could not quit Dash via AppleScript: %s\n"
            "Quit Dash manually (Cmd+Q in Dash) and rerun with --no-quit." % detail
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not dash_pids():
            log("Dash quit gracefully.")
            time.sleep(1.0)  # let cfprefsd flush preferences
            return
        time.sleep(0.4)
    raise InstallError(
        "Dash did not exit within %.0fs. Quit it manually (Cmd+Q) and retry." % timeout
    )


def relaunch_dash() -> None:
    if not DASH_APP.is_dir():
        raise InstallError("Dash.app not found at %s" % DASH_APP)
    result = _run(["open", "-a", str(DASH_APP)], timeout=20.0)
    if result.returncode != 0:
        raise InstallError("Failed to relaunch Dash: %s" % (result.stderr or result.stdout).strip())
    log("Relaunched Dash: %s" % DASH_APP)


# ---------------------------------------------------------------------------
# Docset validation / discovery
# ---------------------------------------------------------------------------


def validate_source(docset: Path) -> Dict[str, Any]:
    """Validate a generated docset well enough to install it safely."""
    if not docset.is_dir():
        raise InstallError("Docset does not exist or is not a directory: %s" % docset)
    info_path = docset / "Contents" / "Info.plist"
    dsidx = docset / "Contents" / "Resources" / "docSet.dsidx"
    documents = docset / "Contents" / "Resources" / "Documents"
    for required in (info_path, dsidx, documents):
        if not required.exists():
            raise InstallError("Invalid docset, missing %s" % required)

    info = _load_plist(info_path)
    if not info.get("isDashDocset"):
        raise InstallError("Info.plist is missing isDashDocset=true")
    if info.get("CFBundleName") != BUNDLE_NAME:
        raise InstallError(
            "Info.plist CFBundleName is %r, expected %r" % (info.get("CFBundleName"), BUNDLE_NAME)
        )
    index_file = info.get("dashIndexFilePath", "")
    if not isinstance(index_file, str) or not index_file:
        raise InstallError("Info.plist is missing dashIndexFilePath")
    index_rel = urllib.parse.unquote(index_file.split("#", 1)[0])
    index_target = (documents / index_rel).resolve()
    try:
        index_target.relative_to(documents.resolve())
    except ValueError as exc:
        raise InstallError("dashIndexFilePath escapes Documents/: %r" % index_file) from exc
    if not index_target.is_file():
        raise InstallError("dashIndexFilePath target is missing: %s" % index_target)

    keyword = info.get("DashDocSetKeyword")
    if keyword != KEYWORD:
        raise InstallError(
            "Info.plist DashDocSetKeyword is %r, expected %r" % (keyword, KEYWORD)
        )

    try:
        connection = sqlite3.connect(dsidx.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise InstallError("docSet.dsidx integrity_check failed: %r" % (integrity,))
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "searchIndex" not in tables:
                raise InstallError("docSet.dsidx has no searchIndex table")
            columns = [row[1] for row in connection.execute("PRAGMA table_info(searchIndex)")]
            if not {"name", "type", "path"}.issubset(columns):
                raise InstallError("searchIndex columns unexpected: %r" % columns)
            rows = connection.execute("SELECT name, type, path FROM searchIndex").fetchall()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise InstallError("Cannot read docSet.dsidx: %s" % exc) from exc

    if not rows:
        raise InstallError("docSet.dsidx is empty")
    bad_paths: List[str] = []
    for _name, _kind, rel in rows:
        if not isinstance(rel, str) or not rel:
            bad_paths.append(repr(rel))
            continue
        file_part = urllib.parse.unquote(rel.split("#", 1)[0])
        if file_part.startswith("/") or ".." in Path(file_part).parts:
            bad_paths.append(rel)
            continue
        if not (documents / file_part).is_file():
            bad_paths.append(rel)
    if bad_paths:
        raise InstallError(
            "docSet.dsidx references missing/unsafe files (e.g. %s)" % ", ".join(bad_paths[:5])
        )

    html_count = sum(1 for p in documents.rglob("*.html") if p.is_file())
    files, total = _tree_stats(docset)
    return {
        "info": info,
        "index_entries": len(rows),
        "html_files": html_count,
        "file_count": files,
        "total_bytes": total,
        "dsidx_sha256": _sha256(dsidx),
        "platform": info.get("DocSetPlatformFamily"),
        "version": info.get("CFBundleShortVersionString"),
        "index_path": index_file,
    }


def discover_openresty_bundles(dash_dir: Path) -> List[Dict[str, Any]]:
    """Find installed docsets that look like OpenResty (name/platform/keyword)."""
    found: List[Dict[str, Any]] = []
    for root_name in DOCSET_ROOTS:
        root = dash_dir / root_name
        if not root.is_dir():
            continue
        try:
            candidates = sorted(root.rglob("*.docset"))
        except OSError:
            continue
        for bundle in candidates:
            if not bundle.is_dir():
                continue
            info_path = bundle / "Contents" / "Info.plist"
            if not info_path.is_file():
                continue
            try:
                info = _load_plist(info_path)
            except InstallError:
                continue
            platform = info.get("DocSetPlatformFamily")
            name = info.get("CFBundleName")
            keyword = info.get("DashDocSetKeyword")
            if (
                name == BUNDLE_NAME
                or platform in PLATFORM_BY_MODE.values()
                or keyword == KEYWORD
            ):
                dsidx = bundle / "Contents" / "Resources" / "docSet.dsidx"
                found.append(
                    {
                        "rel": str(bundle.relative_to(dash_dir)),
                        "path": bundle,
                        "name": name,
                        "platform": platform,
                        "keyword": keyword,
                        "has_dsidx": dsidx.is_file(),
                        "has_tarix": (bundle / "Contents" / "Resources" / "tarix.tgz").exists(),
                    }
                )
    return found


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


def _make_backup_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    base = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = root / base
    suffix = 1
    while candidate.exists():
        candidate = root / ("%s-%d" % (base, suffix))
        suffix += 1
    candidate.mkdir(parents=True)
    return candidate


def _write_manifest(backup_dir: Path, manifest: Dict[str, Any]) -> None:
    target = backup_dir / "manifest.json"
    temp = backup_dir / "manifest.json.tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=False)
        handle.write("\n")
    os.replace(temp, target)


def _export_prefs(dest: Path) -> bool:
    """Best-effort export of com.kapeli.dashdoc (read-only, for disaster recovery)."""
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["defaults", "export", "com.kapeli.dashdoc", str(dest)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        return result.returncode == 0 and dest.is_file() and dest.stat().st_size > 0
    except (OSError, subprocess.SubprocessError):
        return False


def _plan(
    source: Path,
    dash_dir: Path,
    mode: str,
    force: bool,
) -> Dict[str, Any]:
    if mode not in PLATFORM_BY_MODE:
        raise InstallError("Unknown mode: %r" % mode)
    source_info = validate_source(source)

    if mode == MODE_LOCAL:
        target_rel = LOCAL_INSTALL_REL
        target_parent_rel = Path("DocSets") / "OpenResty"
        expect_platform = PLATFORM_BY_MODE[MODE_LOCAL]
    else:
        target_rel = USERCONTRIB_INSTALL_REL
        target_parent_rel = Path("User Contributed") / "OpenResty"
        expect_platform = PLATFORM_BY_MODE[MODE_USERCONTRIB]

    # Directories that must be moved out of Dash before installing.
    remove_rels: List[Path] = []
    if mode == MODE_LOCAL:
        if (dash_dir / OLD_USERCONTRIB_REL).exists():
            remove_rels.append(OLD_USERCONTRIB_REL)
        if (dash_dir / target_parent_rel).exists():
            remove_rels.append(target_parent_rel)  # previous install of ours
    else:
        if (dash_dir / target_parent_rel).exists():
            remove_rels.append(target_parent_rel)

    # Any *other* OpenResty-looking docset would cause a duplicate entry.
    allowed_rels = {
        str(target_rel),
        str(target_rel.parent),
    }
    for rel in remove_rels:
        allowed_rels.add(str(rel))
        allowed_rels.add(str(rel / DOCSET_SUFFIX))
    others = [
        item
        for item in discover_openresty_bundles(dash_dir)
        if item["rel"] not in allowed_rels
    ]
    if others and not force:
        raise InstallError(
            "Found unexpected OpenResty-like docset(s) outside the install plan: %s. "
            "Resolve them first (or pass --force after review)."
            % ", ".join(item["rel"] for item in others)
        )

    return {
        "source": source,
        "source_info": source_info,
        "target_rel": target_rel,
        "target": dash_dir / target_rel,
        "target_parent_rel": target_parent_rel,
        "remove_rels": remove_rels,
        "expected_platform": expect_platform,
        "other_openresty_bundles": [item["rel"] for item in others],
    }


def _patch_platform(staged_docset: Path, platform: str) -> None:
    info_path = staged_docset / "Contents" / "Info.plist"
    info = _load_plist(info_path)
    info["DocSetPlatformFamily"] = platform
    info.setdefault("DashDocSetKeyword", KEYWORD)
    info.setdefault("DashDocSetPluginKeyword", KEYWORD)
    info.setdefault("DashWebSearchKeyword", KEYWORD)
    with open(info_path, "wb") as handle:
        plistlib.dump(info, handle)


def install(
    docset: Path | str,
    dash_dir: Optional[Path | str] = None,
    version: Optional[str] = None,
    *,
    mode: str = MODE_LOCAL,
    backup_root: Optional[Path | str] = None,
    quit_dash_first: bool = True,
    relaunch: bool = True,
    dry_run: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """Install docset into Dash.  Returns a result dict (target, backup_dir, manifest)."""
    source = Path(docset).expanduser().resolve()
    dash = resolve_dash_dir(dash_dir)
    real = is_real_dash_dir(dash)
    if not dash.is_dir():
        raise InstallError("Dash application-support directory not found: %s" % dash)

    plan = _plan(source, dash, mode, force)
    source_info = plan["source_info"]
    plist_version = source_info.get("version")
    if version and plist_version and str(version) != str(plist_version):
        log(
            "WARNING: requested version %r differs from Info.plist CFBundleShortVersionString %r"
            % (version, plist_version)
        )
    effective_version = str(version or plist_version or "unknown")

    log("Planned install:")
    log("  source docset : %s (%d index entries, %d documents)"
        % (source, source_info["index_entries"], source_info["html_files"]))
    log("  dash dir      : %s%s" % (dash, " (real Dash)" if real else " (custom/isolated)"))
    log("  mode          : %s -> platform %s" % (mode, plan["expected_platform"]))
    log("  target        : %s" % plan["target"])
    for rel in plan["remove_rels"]:
        log("  will back up and remove: %s" % (dash / rel))
    if plan["other_openresty_bundles"]:
        log("  WARNING: other OpenResty-looking bundles (force): %s"
            % ", ".join(plan["other_openresty_bundles"]))
    if real and dash_running():
        log("  Dash is running: %s"
            % ("will quit and relaunch" if quit_dash_first else "ABORT (--no-quit)"))

    if dry_run:
        log("Dry run only; nothing changed, Dash not touched.")
        return {"target": plan["target"], "backup_dir": None, "manifest": plan, "dry_run": True}

    was_running = dash_running() if real else False
    if real and was_running:
        if not quit_dash_first:
            raise InstallError(
                "Dash is currently running. Quit Dash first (Cmd+Q), then rerun with --no-quit, "
                "or omit --no-quit to let this script quit/relaunch it."
            )
        quit_dash()

    backup_root_path = (
        Path(backup_root).expanduser().resolve() if backup_root else DEFAULT_BACKUP_ROOT
    )
    backup_dir = _make_backup_dir(backup_root_path)
    manifest: Dict[str, Any] = {
        "schema": 1,
        "tool": "pretty-openresty-docs/dash/install.py",
        "created_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "state": "in_progress",
        "mode": mode,
        "dash_dir": str(dash),
        "real_dash": real,
        "source_docset": str(source),
        "version": effective_version,
        "bundle_name": BUNDLE_NAME,
        "keyword": KEYWORD,
        "target": str(plan["target"]),
        "target_rel": str(plan["target_rel"]),
        "expected_platform": plan["expected_platform"],
        "removed": [],
        "installed": {},
        "prefs_backup": None,
        "library_backup": None,
        "dash": {"was_running": was_running, "quit": False, "relaunched": False},
    }

    # 1. Back up prefs / library (best effort, for manual recovery only).
    if real:
        prefs_dest = backup_dir / "prefs" / "com.kapeli.dashdoc.plist"
        if _export_prefs(prefs_dest):
            manifest["prefs_backup"] = str(prefs_dest.relative_to(backup_dir))
            log("Backed up preferences: %s" % prefs_dest)
        else:
            log("WARNING: could not export com.kapeli.dashdoc preferences (continuing; prefs are not modified)")
        lib = dash / "library.dash"
        if lib.is_file():
            try:
                lib_dest = backup_dir / "library.dash"
                shutil.copy2(lib, lib_dest)
                manifest["library_backup"] = str(lib_dest.relative_to(backup_dir))
            except OSError as exc:
                log("WARNING: could not copy library.dash: %s" % exc)

    moved: List[Dict[str, str]] = []
    target = plan["target"]
    staging: Optional[Path] = None
    created_target_parent = False
    success = False
    try:
        # 2. Move old/replaced directories into the backup.
        for rel in plan["remove_rels"]:
            src = dash / rel
            if not (src.exists() or src.is_symlink()):
                continue
            dst = backup_dir / "removed" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append({"path": str(rel), "backup": str(dst.relative_to(backup_dir))})
            log("Moved %s -> %s" % (src, dst))
        manifest["removed"] = moved
        _write_manifest(backup_dir, manifest)

        # 3. Stage a complete copy next to the final location, verify, then rename.
        if not target.parent.exists():
            target.parent.mkdir(parents=True)
            created_target_parent = True
        staging = target.parent / ("." + target.name + ".installing")
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(source, staging, symlinks=True)

        # Verify the staged copy against the source BEFORE any plist patch, so
        # file count / byte totals still match exactly.
        staged_dsidx = staging / "Contents" / "Resources" / "docSet.dsidx"
        if _sha256(staged_dsidx) != source_info["dsidx_sha256"]:
            raise InstallError("Staged docSet.dsidx hash differs from source")
        src_files, src_bytes = _tree_stats(source)
        stg_files, stg_bytes = _tree_stats(staging)
        if (src_files, src_bytes) != (stg_files, stg_bytes):
            raise InstallError(
                "Staged copy differs from source: %s vs %s files/bytes"
                % ((stg_files, stg_bytes), (src_files, src_bytes))
            )
        if mode == MODE_USERCONTRIB:
            _patch_platform(staging, plan["expected_platform"])
        staged_info = _load_plist(staging / "Contents" / "Info.plist")
        if staged_info.get("DocSetPlatformFamily") != plan["expected_platform"]:
            raise InstallError("Staged Info.plist has wrong platform: %r" % staged_info.get("DocSetPlatformFamily"))
        if target.exists():
            raise InstallError("Target unexpectedly appeared before activation: %s" % target)
        os.replace(staging, target)
        staging = None

        manifest["installed"] = {
            "path": str(plan["target_rel"]),
            "docset": str(target),
            "version": effective_version,
            "platform": plan["expected_platform"],
            "index_entries": source_info["index_entries"],
            "html_files": source_info["html_files"],
            "file_count": src_files,
            "total_bytes": src_bytes,
            "dsidx_sha256": source_info["dsidx_sha256"],
            "plist_sha256": _sha256(target / "Contents" / "Info.plist"),
        }
        manifest["state"] = "installed"
        manifest["installed_at"] = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        _write_manifest(backup_dir, manifest)
        success = True
    except BaseException as exc:
        log("ERROR during install: %s" % exc)
        # Best-effort automatic rollback of everything this run changed.
        try:
            if staging is not None and staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            if created_target_parent and target.parent.exists():
                try:
                    target.parent.rmdir()
                except OSError:
                    pass
            for entry in reversed(moved):
                src = backup_dir / entry["backup"]
                dst = dash / entry["path"]
                if src.exists() and not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    log("Restored %s" % dst)
            manifest["state"] = "failed_rolled_back"
            manifest["error"] = str(exc)
            _write_manifest(backup_dir, manifest)
        except Exception as rollback_exc:  # noqa: BLE001
            log("WARNING: automatic rollback encountered an error: %s" % rollback_exc)
            log("Backup is intact at %s; run: install.py rollback --backup-dir %s" % (backup_dir, backup_dir))
        finally:
            if real and was_running and relaunch:
                try:
                    relaunch_dash()
                except Exception as relaunch_exc:  # noqa: BLE001
                    log("WARNING: could not relaunch Dash: %s" % relaunch_exc)
        if isinstance(exc, InstallError):
            raise
        raise InstallError("Install failed: %s" % exc) from exc

    if success:
        manifest["dash"]["quit"] = bool(real and was_running and quit_dash_first)
        if real and relaunch:
            try:
                relaunch_dash()
                manifest["dash"]["relaunched"] = True
            except InstallError as exc:
                log("WARNING: installed, but could not relaunch Dash: %s" % exc)
            _write_manifest(backup_dir, manifest)
        log("Installed %s" % target)
        log("Backup: %s" % backup_dir)
        log("Manifest: %s" % (backup_dir / "manifest.json"))

    return {"target": target, "backup_dir": backup_dir, "manifest": manifest, "dry_run": False}


def install_docset(
    docset: Path | str,
    dash_dir: Optional[Path | str] = None,
    version: Optional[str] = None,
    **kwargs: Any,
) -> Path:
    """Import-compatible entry point for openresty.py --install."""
    result = install(docset, dash_dir, version, **kwargs)
    return Path(result["target"])


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


def _latest_backup(backup_root: Path) -> Path:
    if not backup_root.is_dir():
        raise InstallError("Backup root not found: %s" % backup_root)
    candidates = sorted(
        (p for p in backup_root.iterdir() if p.is_dir() and (p / "manifest.json").is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise InstallError("No backup with manifest.json under %s" % backup_root)
    return candidates[0]


def rollback(
    backup_dir: Optional[Path | str] = None,
    *,
    manifest_path: Optional[Path | str] = None,
    backup_root: Optional[Path | str] = None,
    quit_dash_first: bool = True,
    relaunch: bool = True,
    force: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    if manifest_path:
        manifest_file = Path(manifest_path).expanduser().resolve()
        backup = manifest_file.parent
    else:
        if backup_dir:
            backup = Path(backup_dir).expanduser().resolve()
        else:
            root = Path(backup_root).expanduser().resolve() if backup_root else DEFAULT_BACKUP_ROOT
            backup = _latest_backup(root)
        manifest_file = backup / "manifest.json"
    if not manifest_file.is_file():
        raise InstallError("Manifest not found: %s" % manifest_file)
    with open(manifest_file, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    state = manifest.get("state")
    if state != "installed":
        raise InstallError(
            "Backup manifest state is %r (not 'installed'); automatic rollback is meant for a "
            "completed install. Inspect %s and restore manually if needed." % (state, backup)
        )

    dash = Path(manifest["dash_dir"]).expanduser()
    real = is_real_dash_dir(dash)
    target = dash / manifest["target_rel"]
    installed = manifest.get("installed") or {}
    expected_hash = installed.get("dsidx_sha256")
    current_dsidx = target / "Contents" / "Resources" / "docSet.dsidx"

    log("Planned rollback:")
    log("  backup        : %s" % backup)
    log("  dash dir      : %s%s" % (dash, " (real Dash)" if real else " (custom/isolated)"))
    log("  remove target : %s" % target)
    for entry in manifest.get("removed", []):
        log("  restore       : %s" % (dash / entry["path"]))

    if dry_run:
        log("Dry run only; nothing changed, Dash not touched.")
        return {"backup_dir": backup, "dry_run": True, "manifest": manifest}

    if target.exists():
        if expected_hash and current_dsidx.is_file():
            current_hash = _sha256(current_dsidx)
            if current_hash != expected_hash and not force:
                raise InstallError(
                    "Installed docset at %s has changed since it was installed "
                    "(docSet.dsidx hash mismatch). Refusing to rollback without --force."
                    % target
                )
        elif not force:
            raise InstallError(
                "Installed target %s is missing docSet.dsidx; pass --force to replace it anyway." % target
            )
    else:
        log("WARNING: target %s is already absent; will still restore the old entry." % target)
        if not force and not any((backup / entry["backup"]).exists() for entry in manifest.get("removed", [])):
            raise InstallError(
                "Nothing to roll back: target is absent and no backed-up docset exists under %s." % backup
            )

    for entry in manifest.get("removed", []):
        src = backup / entry["backup"]
        if not src.exists():
            raise InstallError("Backup is missing %s; cannot restore %s" % (src, entry["path"]))
        dst = dash / entry["path"]
        if dst.exists() and not force:
            # In usercontrib mode the restore destination IS the parent folder of
            # the current target; that target is moved out before restoring, so
            # this is not a conflict.
            same_as_target_parent = (
                target.exists()
                and norm_path(dst) == norm_path(target.parent)
            )
            if not same_as_target_parent:
                raise InstallError(
                    "Restore destination already exists: %s. Refusing to overwrite without --force." % dst
                )

    was_running = dash_running() if real else False
    if real and was_running:
        if not quit_dash_first:
            raise InstallError(
                "Dash is currently running. Quit Dash first (Cmd+Q), then rerun with --no-quit."
            )
        quit_dash()

    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    rolled_back_to = backup / ("rolled-back-" + ts)
    report: Dict[str, Any] = {
        "schema": 1,
        "rolled_back_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "backup_dir": str(backup),
        "removed_current": [],
        "restored": [],
    }
    try:
        # Move the currently installed docset out of the way (keep it, never delete).
        if target.exists():
            saved = rolled_back_to / manifest["target_rel"]
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(saved))
            report["removed_current"].append({"path": str(manifest["target_rel"]), "saved_to": str(saved)})
            log("Saved current install to %s" % saved)
            # Remove our now-empty target parent directory (e.g. DocSets/OpenResty).
            try:
                target.parent.rmdir()
            except OSError:
                pass

        # Restore old directories in reverse order.
        for entry in reversed(manifest.get("removed", [])):
            src = backup / entry["backup"]
            dst = dash / entry["path"]
            if dst.exists():
                if dst.is_dir() and not any(dst.iterdir()):
                    # Empty folder left behind after moving the current target out.
                    dst.rmdir()
                elif not force:
                    raise InstallError("Restore destination already exists and is not empty: %s" % dst)
                else:
                    conflict = rolled_back_to / "conflicts" / entry["path"]
                    conflict.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(conflict))
                    log("Moved conflicting %s -> %s" % (dst, conflict))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            report["restored"].append({"path": str(entry["path"]), "from": str(src)})
            log("Restored %s" % dst)

        report["success"] = True
        report_file = backup / ("rollback-report-%s.json" % ts)
        with open(report_file, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        log("Rollback complete. Report: %s" % report_file)
    except BaseException as exc:
        report["success"] = False
        report["error"] = str(exc)
        report_file = backup / ("rollback-report-%s.json" % ts)
        try:
            with open(report_file, "w", encoding="utf-8") as handle:
                json.dump(report, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
        except OSError:
            pass
        if real and was_running and relaunch:
            try:
                relaunch_dash()
            except Exception:  # noqa: BLE001
                pass
        if isinstance(exc, InstallError):
            raise
        raise InstallError("Rollback failed: %s" % exc) from exc

    if real and relaunch:
        try:
            relaunch_dash()
        except InstallError as exc:
            log("WARNING: restored, but could not relaunch Dash: %s" % exc)
    return {"backup_dir": backup, "report": report, "dry_run": False}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def collect_status(dash_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    dash = resolve_dash_dir(dash_dir)
    app_version = None
    info_path = DASH_APP / "Contents" / "Info.plist"
    if info_path.is_file():
        try:
            app_version = _load_plist(info_path).get("CFBundleShortVersionString")
        except InstallError:
            pass
    bundles = []
    for item in discover_openresty_bundles(dash):
        bundle = item["path"]
        resources = bundle / "Contents" / "Resources"
        dsidx = resources / "docSet.dsidx"
        entry: Dict[str, Any] = {
            "path": str(bundle),
            "rel": item["rel"],
            "name": item["name"],
            "platform": item["platform"],
            "keyword": item["keyword"],
            "has_dsidx": dsidx.is_file(),
            "has_tarix": (resources / "tarix.tgz").exists(),
            "has_documents": (resources / "Documents").is_dir(),
            "has_optimized_index": (resources / "optimizedIndex.dsidx").is_file(),
        }
        if dsidx.is_file():
            try:
                connection = sqlite3.connect(dsidx.resolve().as_uri() + "?mode=ro", uri=True)
                try:
                    entry["index_entries"] = connection.execute(
                        "SELECT COUNT(*) FROM searchIndex"
                    ).fetchone()[0]
                finally:
                    connection.close()
            except sqlite3.Error as exc:
                entry["error"] = str(exc)
        bundles.append(entry)

    backups = []
    if DEFAULT_BACKUP_ROOT.is_dir():
        for b in sorted(DEFAULT_BACKUP_ROOT.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            mf = b / "manifest.json"
            if b.is_dir() and mf.is_file():
                try:
                    with open(mf, "r", encoding="utf-8") as handle:
                        m = json.load(handle)
                    backups.append(
                        {
                            "backup_dir": str(b),
                            "state": m.get("state"),
                            "created_at": m.get("created_at"),
                            "mode": m.get("mode"),
                            "version": m.get("version"),
                        }
                    )
                except (OSError, ValueError):
                    pass
    return {
        "dash_dir": str(dash),
        "dash_app_version": app_version,
        "dash_running": dash_running(),
        "dash_pids": dash_pids(),
        "openresty_bundles": bundles,
        "backups": backups,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Install or roll back OpenResty.docset for Dash 7.2.1 on macOS.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  # preview\n"
            "  python3 install.py install --docset dash/OpenResty.docset --dry-run\n"
            "  # recommended local install (auto quit/relaunch Dash)\n"
            "  python3 install.py install --docset dash/OpenResty.docset --mode local\n"
            "  # rollback the latest backup\n"
            "  python3 install.py rollback --backup-dir backups/<timestamp>\n"
            "  # current state\n"
            "  python3 install.py status\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser("install", help="install OpenResty.docset")
    p_install.add_argument("--docset", required=True, help="path to the generated OpenResty.docset")
    p_install.add_argument("--dash-dir", default=None, help="Dash application-support dir (default: ~/Library/Application Support/Dash)")
    p_install.add_argument("--mode", choices=[MODE_LOCAL, MODE_USERCONTRIB], default=MODE_LOCAL,
                           help="local = new DocSets/OpenResty install (recommended); usercontrib = replace old entry in place")
    p_install.add_argument("--backup-root", default=None, help="backup root dir (default: <script dir>/backups)")
    p_install.add_argument("--version", default=None, help="expected docset version (default: Info.plist CFBundleShortVersionString)")
    p_install.add_argument("--no-quit", action="store_true", help="do not quit Dash; abort if Dash is running")
    p_install.add_argument("--no-relaunch", action="store_true", help="do not relaunch Dash after install")
    p_install.add_argument("--dry-run", action="store_true", help="show plan, change nothing, do not touch Dash")
    p_install.add_argument("--force", action="store_true", help="proceed despite unexpected OpenResty-like docsets")

    p_rollback = sub.add_parser("rollback", help="restore the previous OpenResty docset from a backup")
    p_rollback.add_argument("--backup-dir", default=None, help="specific backup directory (contains manifest.json)")
    p_rollback.add_argument("--manifest", default=None, help="path to manifest.json (overrides --backup-dir)")
    p_rollback.add_argument("--backup-root", default=None, help="backup root; used with no --backup-dir to pick the latest")
    p_rollback.add_argument("--no-quit", action="store_true", help="do not quit Dash; abort if Dash is running")
    p_rollback.add_argument("--no-relaunch", action="store_true", help="do not relaunch Dash after rollback")
    p_rollback.add_argument("--dry-run", action="store_true", help="show plan, change nothing, do not touch Dash")
    p_rollback.add_argument("--force", action="store_true", help="override change/conflict checks")

    p_status = sub.add_parser("status", help="show installed OpenResty docsets, Dash process and backups")
    p_status.add_argument("--dash-dir", default=None, help="Dash application-support dir")
    p_status.add_argument("--json", action="store_true", help="print JSON")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            result = install(
                args.docset,
                args.dash_dir,
                args.version,
                mode=args.mode,
                backup_root=args.backup_root,
                quit_dash_first=not args.no_quit,
                relaunch=not args.no_relaunch,
                dry_run=args.dry_run,
                force=args.force,
            )
            if not result["dry_run"]:
                log("Done.")
            return 0
        if args.command == "rollback":
            result = rollback(
                args.backup_dir,
                manifest_path=args.manifest,
                backup_root=args.backup_root,
                quit_dash_first=not args.no_quit,
                relaunch=not args.no_relaunch,
                force=args.force,
                dry_run=args.dry_run,
            )
            if not result["dry_run"]:
                log("Done.")
            return 0
        if args.command == "status":
            status = collect_status(args.dash_dir)
            if args.json:
                print(json.dumps(status, ensure_ascii=False, indent=2))
            else:
                print("Dash app version: %s" % status["dash_app_version"])
                print("Dash running: %s (pids: %s)" % (status["dash_running"], status["dash_pids"] or "-"))
                print("OpenResty-like docsets:")
                for item in status["openresty_bundles"] or []:
                    print("  - %s" % item["path"])
                    print("      name=%r platform=%r keyword=%r entries=%r tarix=%s documents=%s optimized=%s"
                          % (item["name"], item["platform"], item["keyword"], item.get("index_entries"),
                             item["has_tarix"], item["has_documents"], item["has_optimized_index"]))
                if not status["openresty_bundles"]:
                    print("  (none)")
                print("Backups:")
                for b in status["backups"] or []:
                    print("  - %s [%s] mode=%s version=%s" % (b["backup_dir"], b["state"], b["mode"], b["version"]))
                if not status["backups"]:
                    print("  (none)")
            return 0
    except InstallError as exc:
        print("[install] ERROR: %s" % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("[install] Interrupted.", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
