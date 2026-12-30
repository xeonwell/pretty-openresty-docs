#!/usr/bin/env python3
# coding: utf-8
"""Read-only verification for the locally installed OpenResty.docset in Dash 7.2.1.

Default checks (do not modify any Dash data):
  * installed bundle layout / Info.plist / Documents / docSet.dsidx integrity
  * optional byte-level comparison against the generated source docset
  * no stale tarix archive, no duplicate OpenResty-like docset
  * backup manifest + old-vs-new index comparison (backup/User Contributed/OpenResty)
  * running Dash actually opened the NEW docSet.dsidx (lsof) and generated its
    optimizedIndex.dsidx
  * optional --trigger-search QUERY: opens dash://openresty:QUERY to make Dash
    search the docset (this DOES change Dash's current search UI; use only while
    verifying, then confirm visually with the computer-use/cua skill).

Exit code 0 = all checks PASS/WARN/SKIP; 1 = at least one FAIL.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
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
DOCSET_ROOTS = ("DocSets", "User Contributed", "GitHub", "Versioned DocSets")
EXPECTED_LAUNCH_VERSION = "7.2.1"
IGNORED_FILES = {
    "optimizedIndex.dsidx",
    "tarix.tgz",
    "tarixIndex.db",
    "searchKitIndex.dsidx",
    "docSet.dsidx-wal",
    "docSet.dsidx-shm",
    "optimizedIndex.dsidx-wal",
    "optimizedIndex.dsidx-shm",
    ".DS_Store",
}


class Report:
    def __init__(self) -> None:
        self.items: List[Dict[str, str]] = []

    def add(self, status: str, name: str, detail: str = "") -> None:
        self.items.append({"status": status, "name": name, "detail": detail})
        line = "[%s] %s" % (status, name)
        if detail:
            line += " — " + detail
        print(line, flush=True)

    def passed(self, name: str, detail: str = "") -> None:
        self.add("PASS", name, detail)

    def warn(self, name: str, detail: str = "") -> None:
        self.add("WARN", name, detail)

    def fail(self, name: str, detail: str = "") -> None:
        self.add("FAIL", name, detail)

    def skip(self, name: str, detail: str = "") -> None:
        self.add("SKIP", name, detail)

    def note(self, name: str, detail: str = "") -> None:
        self.add("NOTE", name, detail)

    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for item in self.items:
            out[item["status"]] = out.get(item["status"], 0) + 1
        return out

    def failed(self) -> bool:
        return any(item["status"] == "FAIL" for item in self.items)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def load_plist(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sqlite_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def dash_pids() -> List[int]:
    for pattern in (["pgrep", "-x", "Dash"], ["pgrep", "-f", "^/Applications/Dash.app/Contents/MacOS/Dash$"]):
        try:
            result = subprocess.run(pattern, capture_output=True, text=True, timeout=10)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        pids = sorted({int(part) for part in result.stdout.split() if part.isdigit()})
        if pids:
            return pids
    return []


def lsof_paths(pid: int) -> List[str]:
    try:
        result = subprocess.run(
            ["lsof", "-p", str(pid), "-Fn"], capture_output=True, text=True, timeout=20
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    paths: List[str] = []
    for line in result.stdout.splitlines():
        if line.startswith("n"):
            paths.append(line[1:])
    return paths


def norm_path(value: os.PathLike | str) -> str:
    return os.path.normpath(os.path.expanduser(str(value)))


def discover_openresty(dash_dir: Path) -> List[Dict[str, Any]]:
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
            info = load_plist(bundle / "Contents" / "Info.plist")
            if not info:
                continue
            platform = info.get("DocSetPlatformFamily")
            name = info.get("CFBundleName")
            keyword = info.get("DashDocSetKeyword")
            if name == BUNDLE_NAME or platform in ("openresty", "usercontribOpenResty") or keyword == KEYWORD:
                found.append(
                    {
                        "path": bundle,
                        "rel": str(bundle.relative_to(dash_dir)),
                        "name": name,
                        "platform": platform,
                        "keyword": keyword,
                        "version": info.get("CFBundleShortVersionString"),
                    }
                )
    return found


def tree_manifest(root: Path, ignore: Iterable[str] = IGNORED_FILES) -> Dict[str, str]:
    ignore_set = set(ignore)
    out: Dict[str, str] = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            if name in ignore_set or rel in ignore_set or name.endswith(("-wal", "-shm")):
                continue
            if not path.is_file() or path.is_symlink():
                continue
            out[rel] = sha256_file(path)
    return out


def latest_backup(root: Path) -> Optional[Path]:
    if not root.is_dir():
        return None
    candidates = []
    for p in root.iterdir():
        if p.is_dir() and (p / "manifest.json").is_file():
            try:
                candidates.append((p.stat().st_mtime, p))
            except OSError:
                continue
    if not candidates:
        return None
    return sorted(candidates, key=lambda item: item[0], reverse=True)[0][1]


def find_old_index(backup: Optional[Path]) -> Tuple[Optional[Path], str]:
    if backup is not None:
        for rel in (
            Path("removed") / "User Contributed" / "OpenResty" / "OpenResty.docset" / "Contents" / "Resources" / "docSet.dsidx",
            Path("removed") / "DocSets" / "OpenResty" / "OpenResty.docset" / "Contents" / "Resources" / "docSet.dsidx",
        ):
            cand = backup / rel
            if cand.is_file():
                return cand, "backup:%s" % rel
    fallback = SCRIPT_DIR.parent / "old_docset" / "OpenResty.docset" / "Contents" / "Resources" / "docSet.dsidx"
    if fallback.is_file():
        return fallback, "extracted old reference:%s" % fallback
    return None, ""


def prefs_user_repo_entries() -> Optional[List[Dict[str, Any]]]:
    try:
        result = subprocess.run(
            ["defaults", "export", "com.kapeli.dashdoc", "-"],
            capture_output=True,
            timeout=20,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    try:
        data = plistlib.loads(result.stdout)
    except Exception:  # noqa: BLE001
        return None
    entries = data.get("DHUserRepo") if isinstance(data, dict) else None
    return entries if isinstance(entries, list) else None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def run_checks(args: argparse.Namespace) -> Report:
    report = Report()
    dash_dir = (
        Path(args.dash_dir).expanduser().resolve()
        if args.dash_dir
        else DEFAULT_DASH_DIR
    )
    real = norm_path(dash_dir) == norm_path(DEFAULT_DASH_DIR)

    # --- Environment -------------------------------------------------------
    app_version = None
    app_info = load_plist(DASH_APP / "Contents" / "Info.plist")
    if app_info:
        app_version = app_info.get("CFBundleShortVersionString")
    if app_version == EXPECTED_LAUNCH_VERSION:
        report.passed("Dash app version", "%s (%s)" % (app_version, DASH_APP))
    elif app_version:
        report.warn("Dash app version", "%s (investigation was on %s)" % (app_version, EXPECTED_LAUNCH_VERSION))
    else:
        report.fail("Dash app", "cannot read %s" % (DASH_APP / "Contents" / "Info.plist"))

    if not dash_dir.is_dir():
        report.fail("Dash application-support dir", "not found: %s" % dash_dir)
        return report

    # --- Locate installed docset ------------------------------------------
    candidates: List[Path] = []
    if args.docset:
        explicit = Path(args.docset).expanduser().resolve()
        if explicit.is_dir():
            candidates.append(explicit)
        else:
            report.fail("Installed docset", "explicit --docset not found: %s" % explicit)
    else:
        for rel in (
            Path("DocSets") / "OpenResty" / "OpenResty.docset",
            Path("User Contributed") / "OpenResty" / "OpenResty.docset",
        ):
            cand = dash_dir / rel
            if (cand / "Contents" / "Info.plist").is_file():
                candidates.append(cand)
        if not candidates:
            report.fail(
                "Installed docset",
                "no OpenResty.docset under DocSets/OpenResty or User Contributed/OpenResty in %s" % dash_dir,
            )
            return report

    if len(candidates) > 1:
        report.fail(
            "Duplicate installed OpenResty locations",
            ", ".join(str(c) for c in candidates),
        )
    target = candidates[0]
    report.passed("Installed docset path", str(target))

    try:
        rel = target.relative_to(dash_dir)
        mode = "local" if rel.parts and rel.parts[0] == "DocSets" else (
            "usercontrib" if rel.parts and rel.parts[0] == "User Contributed" else "other"
        )
    except ValueError:
        mode = "other"
    expected_platform = {"local": "openresty", "usercontrib": "usercontribOpenResty"}.get(mode)
    if mode == "other":
        report.warn("Install layout", "docset is not under DocSets/ or User Contributed/: %s" % target)

    info = load_plist(target / "Contents" / "Info.plist")
    if not info:
        report.fail("Info.plist", "missing or unreadable: %s" % (target / "Contents" / "Info.plist"))
        return report
    keys = ["CFBundleName", "DocSetPlatformFamily", "isDashDocset", "dashIndexFilePath"]
    missing = [k for k in keys if k not in info]
    if missing:
        report.fail("Info.plist required keys", "missing: %s" % ", ".join(missing))
    else:
        report.passed("Info.plist required keys", "CFBundleName=%r platform=%r version=%r"
                      % (info.get("CFBundleName"), info.get("DocSetPlatformFamily"),
                         info.get("CFBundleShortVersionString")))
    if info.get("CFBundleName") != BUNDLE_NAME:
        report.fail("CFBundleName", "%r (expected %r)" % (info.get("CFBundleName"), BUNDLE_NAME))
    if expected_platform:
        if info.get("DocSetPlatformFamily") == expected_platform:
            report.passed("DocSetPlatformFamily", "%r matches %s layout" % (expected_platform, mode))
        else:
            report.fail(
                "DocSetPlatformFamily",
                "%r does not match %s layout expectation %r"
                % (info.get("DocSetPlatformFamily"), mode, expected_platform),
            )
    if info.get("DashDocSetKeyword") == KEYWORD and info.get("DashDocSetPluginKeyword") == KEYWORD:
        report.passed("Docset keyword", "DashDocSetKeyword/DashDocSetPluginKeyword = %r" % KEYWORD)
    else:
        report.fail(
            "Docset keyword",
            "keyword keys are %r / %r, expected %r"
            % (info.get("DashDocSetKeyword"), info.get("DashDocSetPluginKeyword"), KEYWORD),
        )
    if info.get("isDashDocset") is True:
        report.passed("isDashDocset", "true")
    else:
        report.fail("isDashDocset", "expected boolean true, got %r" % (info.get("isDashDocset"),))

    version = info.get("CFBundleShortVersionString")
    if args.expect_version:
        if str(version) == str(args.expect_version):
            report.passed("Docset version", "%s" % version)
        else:
            report.fail("Docset version", "%r != expected %r" % (version, args.expect_version))
    elif version:
        report.passed("Docset version", str(version))
    else:
        report.warn("Docset version", "Info.plist has no CFBundleShortVersionString")

    icons = [target / "icon.png", target / "icon@2x.png"]
    if all(p.is_file() for p in icons):
        report.passed("Docset icons", "icon.png, icon@2x.png present")
    else:
        report.warn("Docset icons", "missing: %s" % ", ".join(str(p) for p in icons if not p.is_file()))

    resources = target / "Contents" / "Resources"
    documents = resources / "Documents"
    index_file = info.get("dashIndexFilePath") or ""
    index_rel = urllib.parse.unquote(index_file.split("#", 1)[0])
    index_target = documents / index_rel if index_rel else documents / "__missing__"
    if index_file and index_target.is_file():
        report.passed("dashIndexFilePath", "%s -> Documents/%s" % (index_file, index_rel))
    else:
        report.fail("dashIndexFilePath", "%r target missing under %s" % (index_file, documents))

    if documents.is_dir():
        html_files = sorted(p for p in documents.rglob("*.html") if p.is_file())
        html_bytes = sum(p.stat().st_size for p in html_files)
        report.passed("Documents directory", "%d HTML files, %.1f KiB" % (len(html_files), html_bytes / 1024.0))
        if len(html_files) < 2:
            report.fail("Documents content", "too few HTML files: %d" % len(html_files))
        try:
            css = documents / "docset.css"
            if css.is_file():
                report.passed("Stylesheet", "docset.css present (%d bytes)" % css.stat().st_size)
            else:
                report.warn("Stylesheet", "docset.css not present")
        except OSError:
            pass
    else:
        report.fail("Documents directory", "missing: %s" % documents)
        html_files = []

    # --- Stale tarix archive check ----------------------------------------
    dsidx = resources / "docSet.dsidx"
    tarix_tgz = resources / "tarix.tgz"
    tarix_db = resources / "tarixIndex.db"
    if tarix_tgz.exists() or tarix_db.exists():
        dsidx_mtime = dsidx.stat().st_mtime if dsidx.is_file() else 0
        oldish = []
        for p in (tarix_tgz, tarix_db):
            if p.exists() and p.stat().st_mtime < dsidx_mtime - 1:
                oldish.append(p.name)
        if oldish:
            report.fail(
                "Stale tarix archive",
                "%s older than new docSet.dsidx; old pages may be served" % ", ".join(oldish),
            )
        else:
            report.warn(
                "tarix archive present",
                "Dash created/kept tarix.tgz/tarixIndex.db newer than the index; inspect pages",
            )
    else:
        report.passed("Plain docset layout", "no tarix.tgz/tarixIndex.db; pages are in Documents/")

    # --- docSet.dsidx integrity / paths ------------------------------------
    entry_rows: List[Tuple[str, str, str]] = []
    entry_count = 0
    if not dsidx.is_file():
        report.fail("docSet.dsidx", "missing: %s" % dsidx)
    else:
        try:
            conn = sqlite_ro(dsidx)
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()
                if integrity and integrity[0] == "ok":
                    report.passed("docSet.dsidx integrity_check", "ok")
                else:
                    report.fail("docSet.dsidx integrity_check", repr(integrity))
                entry_rows = conn.execute("SELECT name, type, path FROM searchIndex").fetchall()
                entry_count = len(entry_rows)
            finally:
                conn.close()
            if entry_count > 0:
                report.passed("docSet.dsidx entries", "%d rows" % entry_count)
            else:
                report.fail("docSet.dsidx entries", "searchIndex is empty")
            bad: List[str] = []
            for _name, _kind, rel_path in entry_rows:
                if not isinstance(rel_path, str) or not rel_path:
                    bad.append(repr(rel_path))
                    continue
                file_part = urllib.parse.unquote(rel_path.split("#", 1)[0])
                if file_part.startswith("/") or ".." in Path(file_part).parts:
                    bad.append(rel_path)
                    continue
                if not (documents / file_part).is_file():
                    bad.append(rel_path)
            if bad:
                report.fail("Index targets", "%d index path(s) missing/unsafe, e.g. %s" % (len(bad), ", ".join(bad[:5])))
            else:
                report.passed("Index targets", "all %d rows resolve to files under Documents/" % entry_count)
            types: Dict[str, int] = {}
            for _name, kind, _path in entry_rows:
                types[kind] = types.get(kind, 0) + 1
            if types:
                report.note("Index entry types", ", ".join("%s=%d" % (k, types[k]) for k in sorted(types)))
        except sqlite3.Error as exc:
            report.fail("docSet.dsidx read", str(exc))

    # --- Byte-level comparison against the generated source ----------------
    if args.source_docset:
        source = Path(args.source_docset).expanduser().resolve()
        if not source.is_dir():
            report.warn("Source comparison", "--source-docset not found: %s" % source)
        else:
            src_info = load_plist(source / "Contents" / "Info.plist") or {}
            expected_info = dict(src_info)
            if mode == "usercontrib":
                expected_info["DocSetPlatformFamily"] = "usercontribOpenResty"
                expected_info.setdefault("DashDocSetKeyword", KEYWORD)
                expected_info.setdefault("DashDocSetPluginKeyword", KEYWORD)
                expected_info.setdefault("DashWebSearchKeyword", KEYWORD)
            if expected_info == info:
                report.passed("Source Info.plist match", "installed Info.plist equals source%s"
                              % (" (platform patched for usercontrib)" if mode == "usercontrib" else ""))
            else:
                diff_keys = sorted(
                    k for k in set(expected_info) | set(info) if expected_info.get(k) != info.get(k)
                )
                report.fail("Source Info.plist match", "differing keys: %s" % ", ".join(diff_keys))
            src_dsidx = source / "Contents" / "Resources" / "docSet.dsidx"
            if src_dsidx.is_file() and dsidx.is_file():
                if sha256_file(src_dsidx) == sha256_file(dsidx):
                    report.passed("Source docSet.dsidx hash", "identical to generated source")
                else:
                    report.fail("Source docSet.dsidx hash", "differs from generated source")
            ignored_for_tree = set(IGNORED_FILES)
            if mode == "usercontrib":
                # Info.plist is expected to differ: platform is patched on install.
                ignored_for_tree.add("Contents/Info.plist")
            src_manifest = tree_manifest(source, ignored_for_tree)
            inst_manifest = tree_manifest(target, ignored_for_tree)
            missing_files = sorted(set(src_manifest) - set(inst_manifest))
            extra_files = sorted(set(inst_manifest) - set(src_manifest))
            changed = sorted(
                p for p in set(src_manifest) & set(inst_manifest) if src_manifest[p] != inst_manifest[p]
            )
            if not missing_files and not extra_files and not changed:
                report.passed("Source file tree match", "%d files byte-identical (Dash-generated indexes ignored)"
                              % len(src_manifest))
            else:
                details = []
                for label, items in (("missing", missing_files), ("extra", extra_files), ("changed", changed)):
                    if items:
                        details.append("%s: %s" % (label, ", ".join(items[:5]) + (" ..." if len(items) > 5 else "")))
                report.fail("Source file tree match", "; ".join(details))
    else:
        report.skip("Source comparison", "no --source-docset supplied")

    # --- Duplicate / old-usercontrib status --------------------------------
    bundles = discover_openresty(dash_dir)
    target_norm = norm_path(target)
    if len(bundles) == 1 and norm_path(bundles[0]["path"]) == target_norm:
        report.passed("Single OpenResty docset", "only %s" % bundles[0]["rel"])
    else:
        report.fail(
            "Single OpenResty docset",
            "found %d: %s" % (len(bundles), "; ".join("%s (platform=%r)" % (b["rel"], b["platform"]) for b in bundles)),
        )

    old_usercontrib_dir = dash_dir / "User Contributed" / "OpenResty"
    if mode == "local":
        if old_usercontrib_dir.exists():
            report.fail("Old user-contributed entry removed", "still present: %s" % old_usercontrib_dir)
        else:
            report.passed("Old user-contributed entry removed", "User Contributed/OpenResty is absent")
    elif mode == "usercontrib":
        report.passed("Old entry layout", "target is under User Contributed/OpenResty (in-place replacement mode)")

    # --- Backup + new-vs-old index comparison ------------------------------
    backup: Optional[Path] = None
    if args.backup_dir:
        backup = Path(args.backup_dir).expanduser().resolve()
        if not (backup / "manifest.json").is_file():
            report.warn("Backup manifest", "not found in --backup-dir: %s" % backup)
    else:
        backup = latest_backup(DEFAULT_BACKUP_ROOT)
    if backup is not None and (backup / "manifest.json").is_file():
        try:
            with open(backup / "manifest.json", "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            report.passed(
                "Backup manifest",
                "%s (state=%s, mode=%s, version=%s, created=%s)"
                % (backup, manifest.get("state"), manifest.get("mode"), manifest.get("version"), manifest.get("created_at")),
            )
            if manifest.get("state") != "installed":
                report.warn("Backup manifest state", "state is %r, expected 'installed'" % manifest.get("state"))
        except (OSError, ValueError) as exc:
            report.warn("Backup manifest", "unreadable: %s" % exc)
            manifest = None
        old_index, origin = find_old_index(backup)
        if old_index is None:
            report.warn("Old index comparison", "no old docSet.dsidx found in backup")
        elif entry_rows:
            try:
                conn = sqlite_ro(old_index)
                try:
                    old_rows = set(conn.execute("SELECT name, type, path FROM searchIndex").fetchall())
                finally:
                    conn.close()
                new_rows = set(entry_rows)
                new_only = new_rows - old_rows
                old_only = old_rows - new_rows
                report.note(
                    "Old index",
                    "%s (%d rows; expected old OpenResty 1.15.8.1 = 617)" % (origin, len(old_rows)),
                )
                if new_only:
                    sample = sorted(new_only, key=lambda r: r[0].lower())[:8]
                    report.passed(
                        "Index is newer than old docset",
                        "%d new entries, %d removed; new-only samples: %s"
                        % (len(new_only), len(old_only), ", ".join(r[0] for r in sample)),
                    )
                else:
                    report.fail("Index is newer than old docset", "no entries beyond the old 2019 index; replacement may not have happened")
                if len(old_rows) != 617:
                    report.warn("Old index row count", "%d (reference old docset had 617)" % len(old_rows))
            except sqlite3.Error as exc:
                report.warn("Old index comparison", "cannot read old index: %s" % exc)
    else:
        report.warn("Backup manifest", "no backup manifest found; pass --backup-dir to verify old/new comparison")

    # --- Running Dash checks ------------------------------------------------
    target_dsidx = norm_path(target / "Contents" / "Resources" / "docSet.dsidx")
    old_dsidx_norm = None
    if mode == "local":
        old_dsidx_norm = norm_path(dash_dir / "User Contributed" / "OpenResty" / "OpenResty.docset" / "Contents" / "Resources" / "docSet.dsidx")

    if not real:
        report.skip("Dash process checks", "custom --dash-dir (%s) is isolated; not checking the real Dash app" % dash_dir)
    elif args.no_process:
        report.skip("Dash process checks", "--no-process")
    else:
        if args.trigger_search:
            query = args.trigger_search
            url = "dash://openresty:" + urllib.parse.quote(query, safe="")
            try:
                result = subprocess.run(["open", url], capture_output=True, text=True, timeout=20)
                if result.returncode == 0:
                    report.note(
                        "Triggered Dash search",
                        "open %s (changes Dash's current search UI; confirm results visually with computer-use)" % url,
                    )
                else:
                    report.warn("Triggered Dash search", "open failed: %s" % (result.stderr or result.stdout).strip())
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                report.warn("Triggered Dash search", str(exc))
            time.sleep(2.0)

        wait = max(0.0, float(args.wait))
        poll = max(0.5, float(args.poll_interval))
        start = time.monotonic()
        deadline = start + wait
        loaded_elapsed: Optional[float] = None
        old_open = False
        opt_count: Optional[int] = None
        opt_elapsed: Optional[float] = None
        last_pids: List[int] = []
        while True:
            pids = dash_pids()
            last_pids = pids
            if pids:
                paths = lsof_paths(pids[0])
                normalized = {norm_path(p) for p in paths}
                if target_dsidx in normalized and loaded_elapsed is None:
                    loaded_elapsed = time.monotonic() - start
                if old_dsidx_norm and old_dsidx_norm in normalized:
                    old_open = True
            opt_path = resources / "optimizedIndex.dsidx"
            if opt_path.is_file():
                try:
                    conn = sqlite_ro(opt_path)
                    try:
                        opt_count = conn.execute("SELECT COUNT(*) FROM searchIndex").fetchone()[0]
                    finally:
                        conn.close()
                    if opt_elapsed is None:
                        opt_elapsed = time.monotonic() - start
                except sqlite3.Error:
                    opt_count = None
            if loaded_elapsed is not None and opt_count is not None:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(poll)

        if last_pids:
            report.passed("Dash process running", "pid %s" % ", ".join(str(p) for p in last_pids))
        else:
            report.fail(
                "Dash process running",
                "no Dash process found; launch Dash (open -a /Applications/Dash.app) or pass --trigger-search, then rerun",
            )
        if loaded_elapsed is not None:
            report.passed(
                "Dash opened new docSet.dsidx",
                "lsof showed %s after %.1fs" % (target_dsidx, loaded_elapsed),
            )
        elif last_pids:
            report.fail(
                "Dash opened new docSet.dsidx",
                "not seen in lsof within %.0fs; Dash may not have auto-added the docset "
                "(check doNotAutomaticallyAddNewDocsets; try Add Local Docset or relaunch)" % wait,
            )
        if mode == "local":
            if old_open:
                report.fail("Old docSet.dsidx still open", "Dash still has the old user-contributed index open; restart Dash")
            elif last_pids:
                report.passed("Old docSet.dsidx not open", "no old User Contributed/OpenResty fd in lsof")

        opt_path = resources / "optimizedIndex.dsidx"
        if opt_count is not None:
            if entry_count and opt_count == entry_count:
                report.passed(
                    "optimizedIndex.dsidx",
                    "%d rows == docSet.dsidx rows (seen after %.1fs; Dash-generated cache)"
                    % (opt_count, opt_elapsed or 0.0),
                )
            elif opt_count > 0:
                report.warn(
                    "optimizedIndex.dsidx",
                    "%d rows vs docSet.dsidx %d rows (may still be building)" % (opt_count, entry_count),
                )
            else:
                report.warn("optimizedIndex.dsidx", "exists but searchIndex count=0")
        else:
            report.warn(
                "optimizedIndex.dsidx",
                "not generated within %.0fs; this cache is created by Dash (often on first search). "
                "Use --trigger-search and/or open a search in Dash, then rerun." % wait,
            )

        # DHUserRepo bookkeeping is informational only; prefs are not modified by install.py.
        entries = prefs_user_repo_entries()
        if entries is None:
            report.warn("DHUserRepo prefs", "could not read com.kapeli.dashdoc DHUserRepo")
        else:
            old_entries = [
                e for e in entries
                if isinstance(e, dict) and (e.get("name") == BUNDLE_NAME or e.get("platform") == "usercontribOpenResty")
            ]
            if mode == "local":
                if old_entries:
                    report.warn(
                        "DHUserRepo prefs",
                        "stale user-contributed metadata still lists %r (expected after moving the folder; "
                        "only affects Downloads tab state, not the loaded docset list. Do not hand-edit prefs.)"
                        % [e.get("docsetPath") for e in old_entries],
                    )
                else:
                    report.passed("DHUserRepo prefs", "no stale OpenResty user-contributed entry")
            else:
                if old_entries:
                    report.passed("DHUserRepo prefs", "user-contributed entry present (in-place replacement)")
                else:
                    report.warn("DHUserRepo prefs", "no OpenResty entry in DHUserRepo (usercontrib mode)")

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only verification for OpenResty.docset in Dash 7.2.1.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 verify.py --source-docset dash/OpenResty.docset --expect-version 1.31.9.1 --wait 60\n"
            "  python3 verify.py --trigger-search ngx.req.get_headers --wait 60\n"
            "  python3 verify.py --source-docset OpenResty.docset --expect-version 1.31.9.1\n"
        ),
    )
    parser.add_argument("--dash-dir", default=None, help="Dash application-support dir (default: ~/Library/Application Support/Dash)")
    parser.add_argument("--docset", default=None, help="installed docset path (default: auto-detect DocSets/ or User Contributed/)")
    parser.add_argument("--source-docset", default=None, help="generated source docset to compare against byte-for-byte")
    parser.add_argument("--backup-dir", default=None, help="backup dir with manifest.json (default: latest under <script dir>/backups)")
    parser.add_argument("--expect-version", default=None, help="expected Info.plist CFBundleShortVersionString")
    parser.add_argument("--wait", type=float, default=60.0, help="seconds to wait for Dash to open the index / build optimizedIndex (default 60)")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="poll interval in seconds (default 1)")
    parser.add_argument("--no-process", action="store_true", help="skip Dash process/lsof/optimizedIndex/prefs checks")
    parser.add_argument("--trigger-search", default=None, metavar="QUERY",
                        help="open dash://openresty:QUERY to make Dash search the docset (changes Dash search UI; GUI verification)")
    parser.add_argument("--report-json", default=None, help="write the check results as JSON to this path")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    report = run_checks(args)
    counts = report.counts()
    print("", flush=True)
    print("Summary: " + ", ".join("%s=%d" % (k, counts[k]) for k in sorted(counts)), flush=True)
    if args.report_json:
        path = Path(args.report_json).expanduser()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                        "args": {k: v for k, v in vars(args).items()},
                        "counts": counts,
                        "failed": report.failed(),
                        "items": report.items,
                    },
                    handle,
                    ensure_ascii=False,
                    indent=2,
                )
                handle.write("\n")
            print("Report written: %s" % path, flush=True)
        except OSError as exc:
            print("[verify] WARNING: could not write report JSON: %s" % exc, file=sys.stderr)
    if report.failed():
        print("RESULT: FAIL", flush=True)
        return 1
    print("RESULT: OK (no FAIL; see WARN/SKIP above)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
