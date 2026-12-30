#!/usr/bin/env python3
# coding: utf-8
"""Build the OpenResty docset for Dash/Zeal from an official OpenResty release.

The docset is generated from the README/Markdown files bundled in the official
OpenResty source release, so the documentation matches the release exactly.
See https://kapeli.com/docsets for the docset format.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import logging
import os
import plistlib
import posixpath
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError as exc:  # pragma: no cover
    sys.exit(
        "Missing third-party libraries (%s). Run "
        "`pip install -r requirements.txt` first." % exc
    )

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # imported as a package (tests) or run directly as a script
    from . import specs  # type: ignore[no-redef]
except ImportError:
    import specs  # type: ignore[no-redef]

try:
    from .mdrender import render_markdown  # type: ignore[no-redef]
except ImportError:
    from mdrender import render_markdown  # type: ignore[no-redef]

LOG = logging.getLogger("openresty-docset")
USER_AGENT = "pretty-openresty-docs/2.0 (+https://github.com/xeonwell/pretty-openresty-docs)"
DOCSET_FAMILY = "openresty"


class BuildError(RuntimeError):
    """A fatal problem while building the docset."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _split_names(text: str, split: bool) -> list[str]:
    text = _norm(text)
    if not split:
        return [text]
    return [part.strip() for part in re.split(r",\s+", text) if part.strip()]


def _is_readme(relpath: str) -> bool:
    name = posixpath.basename(relpath).lower()
    return name in ("readme", "readme.md", "readme.markdown", "readme.rst", "readme.txt")


def _quote_path(path: str) -> str:
    return "/".join(urllib.parse.quote(part) for part in path.split("/"))


def _sha1(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()


def _anchor_key(value: str) -> str:
    """Normalise an anchor/fragment to letters and digits only."""
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _configure_logging(verbose: bool) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    LOG.handlers[:] = [handler]
    LOG.setLevel(logging.DEBUG if verbose else logging.INFO)
    LOG.propagate = False


# ---------------------------------------------------------------------------
# Release source handling
# ---------------------------------------------------------------------------

TARBALL_URL_TEMPLATES = (
    "https://openresty.org/download/openresty-{version}.tar.gz",
    "https://github.com/openresty/openresty/releases/download/v{version}/openresty-{version}.tar.gz",
)


def download_file(url: str, dest: Path, timeout: int = 180) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    LOG.info("Downloading %s", url)
    with requests.get(
        url, stream=True, timeout=timeout, headers={"User-Agent": USER_AGENT}
    ) as response:
        response.raise_for_status()
        fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), suffix=".part")
        try:
            with open(fd, "wb") as handle:
                for chunk in response.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        handle.write(chunk)
            Path(tmp_name).replace(dest)
        except BaseException:
            try:
                Path(tmp_name).unlink()
            except OSError:
                pass
            raise


def extract_tarball(tar_path: Path, dest: Path) -> None:
    LOG.info("Extracting %s to %s", tar_path.name, dest)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path, "r:*") as archive:
        try:
            archive.extractall(dest, filter="data")
        except TypeError:  # Python < 3.12 has no extraction filter
            base = dest.resolve()
            for member in archive.getmembers():
                target = (dest / member.name).resolve()
                if target != base and base not in target.parents:
                    raise BuildError("Refusing to extract unsafe path %r" % member.name)
            archive.extractall(dest)


def find_bundle_dir(path: Path) -> Path:
    """Locate the bundle/ directory inside an extracted release or a checkout."""
    path = path.resolve()
    if path.is_dir() and (path / "bundle").is_dir():
        return (path / "bundle").resolve()
    if path.is_dir() and path.name == "bundle":
        return path
    if path.is_dir():
        candidates = [
            child / "bundle"
            for child in path.iterdir()
            if child.is_dir() and (child / "bundle").is_dir()
        ]
        if len(candidates) == 1:
            return candidates[0].resolve()
        if any(path.glob("ngx_lua-*")):
            return path
    raise BuildError("Could not find an OpenResty bundle/ directory under %s" % path)


def fetch_tarball(version: str, cache_dir: Path, refresh: bool = False) -> Path:
    tarball = cache_dir / ("openresty-%s.tar.gz" % version)
    if tarball.is_file() and not refresh:
        LOG.info("Using cached release archive %s", tarball)
        return tarball
    errors = []
    for template in TARBALL_URL_TEMPLATES:
        url = template.format(version=version)
        try:
            download_file(url, tarball)
            return tarball
        except Exception as exc:  # try the next mirror
            LOG.warning("Download failed from %s: %s", url, exc)
            errors.append("%s: %s" % (url, exc))
    raise BuildError("Could not download OpenResty %s:\n  %s" % (version, "\n  ".join(errors)))


def prepare_bundle(version: str, source: Optional[str], cache_dir: Path,
                   refresh: bool = False) -> Path:
    """Return the path to a bundle/ directory for the requested release."""
    if source:
        src = Path(source).expanduser().resolve()
        if not src.exists():
            raise BuildError("Source path does not exist: %s" % src)
        if src.is_dir():
            return find_bundle_dir(src)
        extract_dir = cache_dir / ("source-%s" % src.stem)
        marker = extract_dir / ".extracted"
        if refresh and extract_dir.exists():
            shutil.rmtree(extract_dir)
        if not marker.exists():
            extract_tarball(src, extract_dir)
            marker.write_text("ok\n", encoding="utf-8")
        return find_bundle_dir(extract_dir)

    cache_dir.mkdir(parents=True, exist_ok=True)
    tarball = fetch_tarball(version, cache_dir, refresh=refresh)
    extract_dir = cache_dir / ("openresty-%s" % version)
    marker = extract_dir / ".extracted"
    if refresh and extract_dir.exists():
        shutil.rmtree(extract_dir)
    if not marker.exists():
        extract_tarball(tarball, extract_dir)
        marker.write_text("ok\n", encoding="utf-8")
    return find_bundle_dir(extract_dir)


def find_component_dir(bundle: Path, name: str) -> tuple[Path, str]:
    """Find <name>-<version> in the bundle (or an exact <name> directory)."""
    exact = bundle / name
    if exact.is_dir():
        return exact, ""
    matches: list[tuple[Path, str]] = []
    for child in sorted(bundle.iterdir()):
        if not child.is_dir() or not child.name.startswith(name + "-"):
            continue
        rest = child.name[len(name) + 1:]
        if rest and rest[0].isdigit():
            matches.append((child, rest))
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise BuildError("Component %r was not found in %s" % (name, bundle))
    raise BuildError(
        "Component %r is ambiguous in %s: %s"
        % (name, bundle, ", ".join(d.name for d, _ in matches)),
    )


# ---------------------------------------------------------------------------
# Index construction
# ---------------------------------------------------------------------------


@dataclass
class IndexHit:
    name: str
    type: str
    anchor: Optional[str]  # heading slug; None means document top


@dataclass
class DocContext:
    spec: dict
    bundle_dir: Path
    component_version: str
    source_rel: str
    output: str
    title: str
    headings: list
    hits: list[IndexHit]
    soup: Any = None
    anchors: set[str] = field(default_factory=set)
    anchor_order: list[str] = field(default_factory=list)
    source_url: str = ""


def find_heading(headings, text: str, start: int = 0, end: Optional[int] = None):
    end = len(headings) if end is None else end
    target = _norm(text)
    for index in range(start, end):
        if _norm(headings[index].text) == target:
            return index
    lowered = target.lower()
    for index in range(start, end):
        if _norm(headings[index].text).lower() == lowered:
            return index
    return None


def section_end(headings, index: int) -> int:
    level = headings[index].level
    end = index + 1
    while end < len(headings) and headings[end].level > level:
        end += 1
    return end


def _section_slice(headings, section_name: str):
    index = find_heading(headings, section_name)
    if index is None:
        raise BuildError("Section heading %r was not found" % section_name)
    return index, section_end(headings, index)


def _entry_name(raw: str, kind: str, module: Optional[str]) -> str:
    raw = _norm(raw)
    if kind.lower() == "method" and module:
        return "%s:%s" % (module, raw)
    return raw


def _hits_for_section(headings, rule: dict, module: Optional[str]) -> list[IndexHit]:
    index, end = _section_slice(headings, rule["section"])
    level = headings[index].level
    levels = set(rule["levels"]) if rule.get("levels") else {level + 1}
    excluded = {_norm(text) for text in rule.get("exclude", [])}
    kind = rule["type"]
    used_module = rule.get("module", module)
    hits = []
    for heading in headings[index + 1:end]:
        if heading.level not in levels:
            continue
        if _norm(heading.text) in excluded:
            continue
        for name in _split_names(heading.text, rule.get("split", False)):
            hits.append(IndexHit(_entry_name(name, kind, used_module), kind, heading.slug))
    return hits


def _hits_for_siblings(headings, rule: dict, module: Optional[str]) -> list[IndexHit]:
    """Sections whose entry headings sit at the same level as the section marker.

    stream-lua-nginx-module styles its "Directives" and "Nginx API for Lua"
    sections this way: the section titles and their entries are all h2.
    """
    mapping = {_norm(key): value for key, value in rule["siblings"].items()}
    hits: list[IndexHit] = []
    index = 0
    while index < len(headings):
        heading = headings[index]
        kind = mapping.get(_norm(heading.text))
        if kind is None:
            index += 1
            continue
        level = heading.level
        cursor = index + 1
        while cursor < len(headings):
            candidate = headings[cursor]
            if candidate.level < level:
                break
            if candidate.level == level:
                if _norm(candidate.text) in mapping:
                    break
                for name in _split_names(candidate.text, rule.get("split", False)):
                    used_module = rule.get("module", module)
                    hits.append(
                        IndexHit(_entry_name(name, kind, used_module), kind, candidate.slug)
                    )
            cursor += 1
        index = cursor
    return hits


def _qualify_class_method(prefix: str, cls: str, raw: str) -> str:
    raw = _norm(raw)
    if raw.startswith(cls + ":"):
        return "%s:%s" % (prefix, raw)
    if raw.startswith(cls + "."):
        return "%s:%s:%s" % (prefix, cls, raw[len(cls) + 1:])
    return "%s:%s:%s" % (prefix, cls, raw)


def _hits_for_modules(headings, rule: dict, module: Optional[str]) -> list[IndexHit]:
    """Index modules (classes) and their methods, e.g. lua-resty-websocket."""
    index, end = _section_slice(headings, rule["section"])
    class_level = rule.get("class_level", 2)
    method_level = rule.get("method_level", 4)
    prefix = rule.get("prefix", "websocket")
    hits: list[IndexHit] = []
    cursor = index + 1
    while cursor < end:
        heading = headings[cursor]
        if heading.level != class_level:
            cursor += 1
            continue
        class_name = _norm(heading.text)
        hits.append(IndexHit(class_name, rule.get("class_type", "Class"), heading.slug))
        cls = class_name.rsplit(".", 1)[-1]
        inner = cursor + 1
        while inner < end and headings[inner].level > class_level:
            method = headings[inner]
            if method.level == method_level:
                hits.append(
                    IndexHit(
                        _qualify_class_method(prefix, cls, method.text),
                        rule.get("method_type", "Method"),
                        method.slug,
                    )
                )
            inner += 1
        cursor = inner
    return hits


def _hits_for_openssl(headings, rule: dict, module: Optional[str]) -> list[IndexHit]:
    """lua-resty-openssl documents h2 modules and h3 methods under Synopsis."""
    index, end = _section_slice(headings, rule.get("section", "Synopsis"))
    class_prefix = rule.get("class_prefix", "resty.openssl")
    do_split = rule.get("split", True)
    class_type = rule.get("class_type", "Class")
    method_type = rule.get("method_type", "Method")
    hits: list[IndexHit] = []
    cursor = index + 1
    while cursor < end:
        heading = headings[cursor]
        if heading.level != 2:
            cursor += 1
            continue
        inner = cursor + 1
        children = []
        while inner < end and headings[inner].level > 2:
            if headings[inner].level == 3:
                children.append(headings[inner])
            inner += 1
        text = _norm(heading.text)
        if text.startswith(class_prefix):
            hits.append(IndexHit(text, class_type, heading.slug))
        elif ":" in text or "," in text:
            for name in _split_names(text, do_split):
                hits.append(IndexHit(name, method_type, heading.slug))
        for child in children:
            child_text = _norm(child.text)
            child_type = (
                rule.get("constant_type", "Constant")
                if child_text in set(rule.get("constants", []))
                else method_type
            )
            for name in _split_names(child.text, do_split):
                hits.append(IndexHit(name, child_type, child.slug))
        cursor = inner
    return hits


def _hits_for_entries(headings, entries: Iterable[dict]) -> list[IndexHit]:
    hits = []
    for entry in entries:
        anchor = entry.get("anchor")
        slug = None
        if anchor is not None:
            index = find_heading(headings, anchor)
            if index is None:
                raise BuildError("Anchor heading %r was not found" % anchor)
            slug = headings[index].slug
        hits.append(IndexHit(entry["name"], entry["type"], slug))
    return hits


def _dedupe_hits(hits: Iterable[IndexHit]) -> list[IndexHit]:
    seen = set()
    result = []
    for hit in hits:
        key = (hit.name, hit.type, hit.anchor)
        if not hit.name or key in seen:
            continue
        seen.add(key)
        result.append(hit)
    return result


def build_hits(spec: dict, headings) -> list[IndexHit]:
    module = spec.get("module")
    hits: list[IndexHit] = []
    for rule in spec.get("index", []):
        if "section" in rule:
            hits.extend(_hits_for_section(headings, rule, module))
        elif "siblings" in rule:
            hits.extend(_hits_for_siblings(headings, rule, module))
        elif "modules" in rule:
            hits.extend(_hits_for_modules(headings, rule["modules"], module))
        elif "openssl" in rule:
            hits.extend(_hits_for_openssl(headings, rule["openssl"], module))
        elif "entries" in rule:
            hits.extend(_hits_for_entries(headings, rule["entries"]))
        else:
            raise BuildError("Unknown index rule: %r" % (rule,))
    for entry in spec.get("doc_entries", []):
        hits.append(IndexHit(entry["name"], entry["type"], None))
    return _dedupe_hits(hits)


# ---------------------------------------------------------------------------
# Rendering, links and assets
# ---------------------------------------------------------------------------


def _collect_anchors(soup) -> tuple[set[str], list[str]]:
    anchors: set[str] = set()
    order: list[str] = []

    def add(value: Optional[str]) -> None:
        if value and value not in anchors:
            anchors.add(value)
            order.append(value)

    for tag in soup.find_all(True):
        add(tag.get("id"))
        if tag.name == "a" and tag.get("name"):
            add(tag["name"])
    return anchors, order


def _dash_anchor_name(hit: IndexHit) -> str:
    return "//apple_ref/cpp/%s/%s" % (hit.type, urllib.parse.quote(hit.name, safe=""))


class Site:
    """All rendered documents plus cross-document link resolution."""

    def __init__(self, docs: list[DocContext], version: str):
        self.docs = docs
        self.version = version
        self.by_output = {doc.output: doc for doc in docs}
        self.repo_readme: dict[str, DocContext] = {}
        self.repo_sources: dict[tuple[str, str], DocContext] = {}
        self.component_sources: dict[tuple[str, str], DocContext] = {}
        for doc in docs:
            bundle = doc.spec["bundle"]
            source = posixpath.normpath(doc.source_rel)
            self.component_sources[(bundle, source)] = doc
            repo = doc.spec.get("repo")
            if not repo:
                continue
            self.repo_sources[(repo, source)] = doc
            if _is_readme(source):
                self.repo_readme.setdefault(repo, doc)
                for alias in ("README", "README.md", "README.markdown", "readme", "readme.md"):
                    self.repo_sources[(repo, alias)] = doc
        self.warnings: list[str] = []
        self._anchor_maps: dict[str, dict[str, list[str]]] = {}

    # -- link helpers ------------------------------------------------------

    def _warn(self, doc: DocContext, message: str) -> None:
        self.warnings.append("%s: %s" % (doc.output, message))

    def _anchor_map(self, doc: DocContext) -> dict[str, list[str]]:
        mapping = self._anchor_maps.get(doc.output)
        if mapping is None:
            mapping = {}
            for anchor in doc.anchor_order:
                mapping.setdefault(_anchor_key(anchor), []).append(anchor)
            self._anchor_maps[doc.output] = mapping
        return mapping

    def _match_anchor(self, doc: DocContext, fragment: str):
        """Find an anchor that differs from the fragment only in punctuation/case."""
        key = _anchor_key(fragment)
        if len(key) < 3:
            return None
        candidates = self._anchor_map(doc).get(key)
        if candidates:
            return candidates[0], "normalized"
        fuzzy = []
        for anchor in doc.anchor_order:
            akey = _anchor_key(anchor)
            if len(akey) < 3:
                continue
            if (
                akey.endswith(key)
                or akey.startswith(key)
                or key.endswith(akey)
                or key.startswith(akey)
            ):
                fuzzy.append(anchor)
        if fuzzy:
            # Prefer the most specific (longest) match; ties keep document order.
            best = max(len(_anchor_key(anchor)) for anchor in fuzzy)
            for anchor in fuzzy:
                if len(_anchor_key(anchor)) == best:
                    return anchor, "fuzzy"
        return None

    def _locate_anchor(self, doc: DocContext, fragment: str):
        decoded = urllib.parse.unquote(fragment)
        if fragment in doc.anchors:
            return fragment, "exact"
        if decoded in doc.anchors:
            return decoded, "exact"
        match = self._match_anchor(doc, decoded)
        if match:
            return match
        aliases = getattr(specs, "ANCHOR_ALIASES", {})
        alias = aliases.get(fragment) or aliases.get(decoded)
        if alias and alias in doc.anchors:
            return alias, "alias"
        return None

    def _locate_cross_doc(self, fragment: str):
        """Resolve a stale same-page anchor to the only document that has it."""
        key = _anchor_key(urllib.parse.unquote(fragment))
        if len(key) < 3:
            return None
        matches = []
        for other in self.docs:
            for anchor in self._anchor_map(other).get(key, []):
                matches.append((other, anchor))
        if len(matches) == 1:
            return matches[0]
        return None

    def _local_link(self, doc: DocContext, target: DocContext, fragment: str) -> str:
        url = target.output + ".html"
        if not fragment:
            return url
        if urllib.parse.unquote(fragment).lower() in ("readme", "top"):
            return url
        located = self._locate_anchor(target, fragment)
        if located is None:
            self._warn(
                doc,
                "anchor #%s not found in %s; linking to the top of the document"
                % (fragment, target.output),
            )
            return url
        anchor, how = located
        if how != "exact":
            self._warn(
                doc,
                "repaired anchor #%s -> %s.html#%s (%s)"
                % (fragment, target.output, anchor, how),
            )
        return url + "#" + anchor

    def _resolve_github(self, doc: DocContext, parsed) -> Optional[str]:
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2:
            return None
        repo = parts[1]
        rest = parts[2:]
        path = ""
        if rest and rest[0] in ("blob", "tree"):
            if len(rest) >= 2:
                path = "/".join(rest[2:])
        elif rest:
            path = "/".join(rest)
        path = posixpath.normpath(path) if path else ""
        target: Optional[DocContext] = None
        if not path:
            target = self.repo_readme.get(repo)
        elif _is_readme(path):
            target = self.repo_readme.get(repo) if "/" not in path else None
            if target is None:
                target = self.repo_sources.get((repo, path))
        else:
            target = self.repo_sources.get((repo, path))
        if target is None:
            return None
        return self._local_link(doc, target, parsed.fragment)

    def _external_url(self, doc: DocContext, relpath: str, fragment: str) -> Optional[str]:
        repo = doc.spec.get("repo")
        if not repo:
            return None
        base = doc.spec.get("repo_url") or ("https://github.com/openresty/%s" % repo)
        tag = doc.spec.get("tag") or ("v" + doc.component_version)
        url = "%s/blob/%s/%s" % (base, tag, _quote_path(relpath))
        if fragment:
            url += "#" + fragment
        return url

    def resolve_href(self, doc: DocContext, href: str) -> str:
        raw = (href or "").strip()
        if not raw or raw.startswith(("mailto:", "javascript:", "data:", "tel:")):
            return href
        if raw.startswith("#"):
            fragment = raw[1:]
            if not fragment:
                return raw
            if fragment.startswith(("http://", "https://")):
                self._warn(doc, "repaired malformed link #%s" % fragment)
                return fragment
            located = self._locate_anchor(doc, fragment)
            if located is not None:
                anchor, how = located
                if how != "exact":
                    self._warn(
                        doc,
                        "repaired anchor #%s -> #%s (%s)" % (fragment, anchor, how),
                    )
                return "#" + anchor
            if fragment.lower() in ("readme", "top"):
                return "#" + doc.headings[0].slug if doc.headings else "#"
            cross = self._locate_cross_doc(fragment)
            if cross is not None:
                other, anchor = cross
                self._warn(
                    doc,
                    "repaired anchor #%s -> %s.html#%s (cross-document)"
                    % (fragment, other.output, anchor),
                )
                return other.output + ".html#" + anchor
            self._warn(doc, "anchor #%s not found in this document" % fragment)
            return raw
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme in ("http", "https"):
            if parsed.netloc.lower() in ("github.com", "www.github.com"):
                resolved = self._resolve_github(doc, parsed)
                if resolved is not None:
                    return resolved
            return href
        if parsed.scheme:
            return href
        if raw.startswith("//"):
            return "https:" + raw
        if raw.startswith("github.com/"):
            resolved = self._resolve_github(doc, urllib.parse.urlsplit("https://" + raw))
            if resolved is not None:
                return resolved
            return "https://" + raw
        path, _, fragment = raw.partition("#")
        path = urllib.parse.unquote(path)
        if not path:
            return href
        base_dir = posixpath.dirname(posixpath.normpath(doc.source_rel))
        relpath = posixpath.normpath(posixpath.join(base_dir, path))
        root_rel = posixpath.normpath(path)
        candidates = [relpath]
        if root_rel != relpath and not root_rel.startswith("../"):
            # A few READMEs write repository-root-relative paths even from
            # sub-directory documents (e.g. lua-resty-limit-traffic).
            candidates.append(root_rel)
        for candidate in candidates:
            target = self.component_sources.get((doc.spec["bundle"], candidate))
            if target is not None:
                return self._local_link(doc, target, fragment)
        external_path = root_rel if not root_rel.startswith("../") else relpath
        if external_path.startswith("../"):
            self._warn(doc, "relative link escapes the bundle: %s" % href)
            return href
        external = self._external_url(doc, external_path, fragment)
        if external is not None:
            self._warn(doc, "relative link %s -> %s" % (href, external))
            return external
        self._warn(doc, "relative link could not be resolved: %s" % href)
        return href

    def rewrite_links(self, doc: DocContext) -> None:
        for link in doc.soup.find_all("a", href=True):
            link["href"] = self.resolve_href(doc, link["href"])

    # -- images ------------------------------------------------------------

    def _download_image(self, url: str, cache_dir: Path, images_dir: Path) -> Optional[str]:
        cache = cache_dir / "remote-images"
        cache.mkdir(parents=True, exist_ok=True)
        parsed = urllib.parse.urlsplit(url)
        suffix = posixpath.splitext(parsed.path)[1].lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,6}", suffix):
            suffix = ""
        stem = _sha1(url)
        cached = cache / (stem + suffix)
        if not cached.is_file():
            try:
                response = requests.get(
                    url, timeout=45, headers={"User-Agent": USER_AGENT}
                )
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if not suffix:
                    suffix = {
                        "image/png": ".png",
                        "image/jpeg": ".jpg",
                        "image/gif": ".gif",
                        "image/svg+xml": ".svg",
                        "image/webp": ".webp",
                        "image/x-icon": ".ico",
                    }.get(content_type, ".img")
                    cached = cache / (stem + suffix)
                cached.write_bytes(response.content)
            except Exception as exc:
                self.warnings.append("image download failed %s: %s" % (url, exc))
                return None
        dest = images_dir / "remote" / (stem + suffix)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(cached, dest)
        return "assets/remote/" + stem + suffix

    def _local_image(self, doc: DocContext, src: str, images_dir: Path) -> Optional[str]:
        parsed = urllib.parse.urlsplit(src)
        path = urllib.parse.unquote(parsed.path)
        base_dir = posixpath.dirname(posixpath.normpath(doc.source_rel))
        relpath = posixpath.normpath(posixpath.join(base_dir, path))
        if relpath.startswith("../"):
            return None
        source_file = doc.bundle_dir / relpath
        if not source_file.is_file():
            return None
        dest = images_dir / doc.spec["bundle"] / relpath
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(source_file, dest)
        return _quote_path("assets/%s/%s" % (doc.spec["bundle"], relpath))

    def resolve_image(self, doc: DocContext, src: str, documents_dir: Path,
                      cache_dir: Path, download_remote: bool) -> str:
        raw = (src or "").strip()
        if not raw or raw.startswith(("data:", "#")):
            return src
        images_dir = documents_dir / "assets"
        if raw.startswith("//"):
            raw = "https:" + raw
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme in ("http", "https"):
            if not download_remote:
                return src
            downloaded = self._download_image(raw, cache_dir, images_dir)
            if downloaded is None:
                return src
            return downloaded
        if parsed.scheme:
            return src
        local = self._local_image(doc, raw, images_dir)
        if local is not None:
            return local
        if raw.startswith("github.com/"):
            return "https://" + raw
        self._warn(doc, "image not found locally: %s" % raw)
        return src

    def rewrite_images(self, doc: DocContext, documents_dir: Path, cache_dir: Path,
                       download_remote: bool) -> None:
        for image in doc.soup.find_all("img"):
            src = image.get("src")
            if src:
                image["src"] = self.resolve_image(
                    doc, src, documents_dir, cache_dir, download_remote
                )

    # -- dash anchors ------------------------------------------------------

    def add_dash_anchors(self, doc: DocContext) -> None:
        soup = doc.soup
        for hit in doc.hits:
            if hit.anchor is not None:
                continue
            anchor = soup.new_tag("a")
            anchor["name"] = _dash_anchor_name(hit)
            anchor["class"] = "dashAnchor"
            soup.insert(0, anchor)
        for hit in doc.hits:
            if hit.anchor is None:
                continue
            heading = soup.find(id=hit.anchor)
            if heading is None:
                raise BuildError(
                    "%s: heading anchor %r for %r is missing"
                    % (doc.output, hit.anchor, hit.name)
                )
            anchor = soup.new_tag("a")
            anchor["name"] = _dash_anchor_name(hit)
            anchor["class"] = "dashAnchor"
            heading.insert(0, anchor)


def load_documents(bundle: Path, version: str) -> list[DocContext]:
    docs: list[DocContext] = []
    outputs = set()
    for spec in specs.DOCS:
        component_dir, component_version = find_component_dir(bundle, spec["bundle"])
        source_rel = posixpath.normpath(spec["source"])
        source_path = component_dir / source_rel
        if not source_path.is_file():
            raise BuildError(
                "Source %s was not found in %s" % (spec["source"], component_dir.name)
            )
        output = spec["output"]
        if output in outputs:
            raise BuildError("Duplicate output document name: %s" % output)
        outputs.add(output)
        text = source_path.read_text(encoding="utf-8-sig", errors="replace")
        for old, new in spec.get("source_replacements", []):
            text = text.replace(old, new)
        if spec.get("preformatted"):
            fragment = '<pre class="plain-readme">%s</pre>' % html.escape(text)
            headings = []
        else:
            try:
                rendered = render_markdown(text)
            except Exception as exc:
                raise BuildError("Failed to render %s: %s" % (source_path, exc)) from exc
            fragment = rendered.html
            headings = rendered.headings
        try:
            hits = build_hits(spec, headings)
        except BuildError as exc:
            raise BuildError("%s (%s): %s" % (spec["output"], component_dir.name, exc)) from exc
        soup = BeautifulSoup(fragment, "html.parser")
        anchors, anchor_order = _collect_anchors(soup)
        repo = spec.get("repo")
        source_url = ""
        if repo:
            base = spec.get("repo_url") or ("https://github.com/openresty/%s" % repo)
            tag = spec.get("tag") or ("v" + component_version)
            source_url = "%s/blob/%s/%s" % (base, tag, _quote_path(source_rel))
        doc = DocContext(
            spec=spec,
            bundle_dir=component_dir,
            component_version=component_version,
            source_rel=source_rel,
            output=output,
            title=spec.get("title", output),
            headings=headings,
            hits=hits,
            soup=soup,
            anchors=anchors,
            anchor_order=anchor_order,
            source_url=source_url,
        )
        docs.append(doc)
        LOG.info("Rendered %-44s %4d entries", output, len(hits))
    return docs


# ---------------------------------------------------------------------------
# Page templates
# ---------------------------------------------------------------------------

PAGE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} - OpenResty {version}</title>
<link rel="stylesheet" href="docset.css">
</head>
<body class="doc-page">
<header class="doc-header"><div class="doc-header-inner">
<a class="brand" href="index.html">OpenResty <span class="version">{version}</span></a>
<span class="crumb">{crumb}</span>
{source_link}
</div></header>
<main class="markdown-body">
{body}
</main>
<footer class="doc-footer">Generated from OpenResty {version} sources &middot; <a href="index.html">All documents</a></footer>
</body>
</html>
"""


def _doc_source_label(doc: DocContext) -> str:
    version = doc.component_version
    return "%s %s" % (doc.spec["bundle"], version) if version else doc.spec["bundle"]


def render_doc_page(doc: DocContext, version: str) -> str:
    source_link = ""
    if doc.source_url:
        source_link = (
            '<a class="source-link" href="%s">View source</a>'
            % html.escape(doc.source_url, quote=True)
        )
    return PAGE_TEMPLATE.format(
        title=html.escape(doc.title),
        crumb=html.escape(doc.title + "  ·  " + _doc_source_label(doc)),
        version=html.escape(version),
        source_link=source_link,
        body=str(doc.soup),
    )


def render_index_page(docs: list[DocContext], version: str) -> str:
    groups_order = list(getattr(specs, "GROUPS", []))
    grouped: dict[str, list[DocContext]] = {}
    for doc in docs:
        group = doc.spec.get("group", "Other")
        grouped.setdefault(group, []).append(doc)
    for group in grouped:
        if group not in groups_order:
            groups_order.append(group)
    sections = []
    for group in groups_order:
        members = grouped.get(group)
        if not members:
            continue
        items = []
        for doc in members:
            label = html.escape(doc.spec.get("index_title", doc.title))
            component = html.escape(_doc_source_label(doc))
            items.append(
                '<li><a href="%s.html">%s</a> <span class="doc-version">%s</span> '
                '<span class="doc-count">%d entries</span></li>'
                % (urllib.parse.quote(doc.output), label, component, len(doc.hits))
            )
        sections.append(
            '<section><h2>%s</h2><ul class="doc-list">%s</ul></section>'
            % (html.escape(group), "".join(items))
        )
    guide_anchor = (
        '<a name="//apple_ref/cpp/Guide/OpenResty%%20Documentation" class="dashAnchor"></a>'
    )
    body = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenResty {version} Documentation</title>
<link rel="stylesheet" href="docset.css">
</head>
<body class="doc-page index-page">
{guide_anchor}
<header class="doc-header"><div class="doc-header-inner">
<a class="brand" href="index.html">OpenResty <span class="version">{version}</span></a>
<a class="source-link" href="https://openresty.org/en/download.html">Release downloads</a>
</div></header>
<main class="markdown-body">
<h1>OpenResty {version} Documentation</h1>
<p>Reference documentation for OpenResty {version}, generated from the Markdown files bundled in the official release archive. Use the search field in Dash to jump to directives, Nginx Lua APIs, and Lua library methods.</p>
{sections}
</main>
<footer class="doc-footer">Generated from OpenResty {version} sources &middot; <a href="https://openresty.org/en/">openresty.org</a></footer>
</body>
</html>
""".format(version=html.escape(version), sections="".join(sections), guide_anchor=guide_anchor)
    return body


# ---------------------------------------------------------------------------
# Docset writing
# ---------------------------------------------------------------------------


def write_plist(docset: Path, version: str) -> None:
    info = {
        "CFBundleIdentifier": DOCSET_FAMILY,
        "CFBundleName": "OpenResty",
        "CFBundleShortVersionString": version,
        "DocSetPlatformFamily": DOCSET_FAMILY,
        "isDashDocset": True,
        "DashDocSetFamily": "dashtoc",
        "dashIndexFilePath": "index.html",
        "DashDocSetKeyword": "openresty",
        "DashDocSetPluginKeyword": "openresty",
        "DashWebSearchKeyword": "openresty",
    }
    path = docset / "Contents" / "Info.plist"
    with open(path, "wb") as handle:
        plistlib.dump(info, handle)


def write_search_index(db_path: Path, rows: list[tuple[str, str, str]]) -> None:
    if db_path.exists():
        db_path.unlink()
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "CREATE TABLE searchIndex(id INTEGER PRIMARY KEY, name TEXT, type TEXT, path TEXT)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX anchor ON searchIndex (name, type, path)"
        )
        connection.executemany(
            "INSERT OR IGNORE INTO searchIndex(name, type, path) VALUES (?, ?, ?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()


def _copy_static_assets(documents_dir: Path) -> None:
    css = ROOT / "docset.css"
    if css.is_file():
        shutil.copy2(css, documents_dir / "docset.css")
    else:
        LOG.warning("docset.css not found next to the generator; pages will be unstyled")


def build_docset(docs: list[DocContext], site: Site, output: Path, version: str,
                 cache_dir: Path, download_remote: bool = True) -> list[tuple[str, str, str]]:
    output = output.resolve()
    if output.exists():
        shutil.rmtree(output)
    resources = output / "Contents" / "Resources"
    documents_dir = resources / "Documents"
    documents_dir.mkdir(parents=True, exist_ok=True)
    write_plist(output, version)
    _copy_static_assets(documents_dir)
    for icon in ("icon.png", "icon@2x.png"):
        source = ROOT / icon
        if source.is_file():
            shutil.copy2(source, output / icon)

    for doc in docs:
        site.add_dash_anchors(doc)
        site.rewrite_links(doc)
        site.rewrite_images(doc, documents_dir, cache_dir, download_remote)
        page = render_doc_page(doc, version)
        (documents_dir / (doc.output + ".html")).write_text(page, encoding="utf-8")
    (documents_dir / "index.html").write_text(
        render_index_page(docs, version), encoding="utf-8"
    )

    rows: list[tuple[str, str, str]] = []
    seen = set()
    for doc in docs:
        for hit in doc.hits:
            path = doc.output + ".html"
            if hit.anchor:
                path += "#" + hit.anchor
            row = (hit.name, hit.type, path)
            if row in seen:
                continue
            seen.add(row)
            rows.append(row)
    rows.append(("OpenResty Documentation", "Guide", "index.html"))
    write_search_index(resources / "docSet.dsidx", rows)
    return rows


def install_docset(docset: Path, dash_dir: Path, version: str) -> Path:
    """Install the docset into Dash (implemented in install.py)."""
    try:
        from . import install  # type: ignore[no-redef]
    except ImportError as exc:
        try:
            import install  # type: ignore[no-redef]
        except ImportError:
            raise BuildError("Could not import install.py: %s" % exc) from exc
    return install.install_docset(docset, dash_dir, version)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _parse_html_anchors(path: Path) -> tuple[set[str], set[str], list[str]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(text, "html.parser")
    ids = {tag["id"] for tag in soup.find_all(id=True)}
    names = {tag["name"] for tag in soup.find_all("a", attrs={"name": True})}
    hrefs = [a["href"] for a in soup.find_all("a", href=True)]
    return ids, names, hrefs


def validate_docset(
    docset: Path, docs: list[DocContext], rows: list[tuple[str, str, str]]
) -> tuple[list[str], list[str]]:
    """Return (structural errors, unresolved link warnings)."""
    errors: list[str] = []
    link_issues: list[str] = []
    documents = docset / "Contents" / "Resources" / "Documents"
    if not (docset / "Contents" / "Info.plist").is_file():
        errors.append("missing Info.plist")
    if not (docset / "Contents" / "Resources" / "docSet.dsidx").is_file():
        errors.append("missing docSet.dsidx")
    if not documents.is_dir():
        errors.append("missing Documents directory")
        return errors, link_issues

    cache: dict[str, tuple[set[str], set[str], list[str]]] = {}
    for doc in docs:
        html_path = documents / (doc.output + ".html")
        if not html_path.is_file():
            errors.append("missing document %s" % html_path.name)
            continue
        cache[html_path.name] = _parse_html_anchors(html_path)
    if (documents / "index.html").is_file():
        cache["index.html"] = _parse_html_anchors(documents / "index.html")
    else:
        errors.append("missing index.html")

    dash_names: dict[str, set[str]] = {}
    for name, (ids, names, hrefs) in cache.items():
        dash_names[name] = {n for n in names if n.startswith("//apple_ref/")}

    for name, kind, path in rows:
        file_part, _, fragment = path.partition("#")
        if file_part not in cache:
            errors.append("index entry points to missing file: %s" % path)
            continue
        ids, names, _ = cache[file_part]
        if fragment and fragment not in ids and fragment not in names:
            errors.append("index entry anchor missing: %s (%s)" % (path, name))
    for doc in docs:
        for hit in doc.hits:
            anchor = _dash_anchor_name(hit)
            if anchor not in dash_names.get(doc.output + ".html", set()):
                errors.append("dashAnchor missing for %s in %s" % (hit.name, doc.output))

    for file_name, (ids, names, hrefs) in cache.items():
        local_anchors = ids | names
        for href in hrefs:
            if href.startswith(("http://", "https://", "mailto:", "javascript:", "data:", "tel:")):
                continue
            if href.startswith("#"):
                fragment = href[1:]
                if fragment and fragment not in local_anchors and urllib.parse.unquote(fragment) not in local_anchors:
                    link_issues.append("%s: broken local link %s" % (file_name, href))
                continue
            target_file, _, fragment = href.partition("#")
            if not target_file:
                continue
            target_file = os.path.basename(urllib.parse.unquote(target_file))
            if target_file.endswith(".html") and target_file not in cache:
                errors.append("%s: link to missing document %s" % (file_name, href))
                continue
            if fragment and target_file in cache:
                tids, tnames, _ = cache[target_file]
                if fragment not in tids and fragment not in tnames and urllib.parse.unquote(fragment) not in (tids | tnames):
                    link_issues.append("%s: broken fragment link %s" % (file_name, href))
    return errors, link_issues


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=("Generate the OpenResty Dash/Zeal docset from an official "
                     "OpenResty release archive."),
    )
    parser.add_argument(
        "--version", default=specs.OPENRESTY_VERSION,
        help="OpenResty release version (default: %(default)s)",
    )
    parser.add_argument(
        "--source", default=None,
        help="Path to a release .tar.gz, an extracted release directory, or a bundle/ directory",
    )
    parser.add_argument(
        "--output", default="OpenResty.docset",
        help="Output docset path (default: ./OpenResty.docset)",
    )
    parser.add_argument(
        "--work-dir", default=str(ROOT / ".build"),
        help="Cache/extraction directory (default: dash/.build)",
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Re-download and re-extract the release archive",
    )
    parser.add_argument(
        "--skip-remote-images", action="store_true",
        help="Do not download images hosted on third-party sites",
    )
    parser.add_argument(
        "--install", action="store_true",
        help="Install the generated docset into the local Dash application",
    )
    parser.add_argument(
        "--dash-dir", default=None,
        help="Override the Dash application-support directory used with --install",
    )
    parser.add_argument("--verbose", action="store_true", help="Verbose logging")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    _configure_logging(args.verbose)
    version = args.version
    started = time.time()
    try:
        cache_dir = Path(args.work_dir).expanduser().resolve()
        bundle = prepare_bundle(version, args.source, cache_dir, refresh=args.refresh)
        LOG.info("Using bundle at %s", bundle)
        docs = load_documents(bundle, version)
        site = Site(docs, version)
        output = Path(args.output).expanduser()
        rows = build_docset(
            docs, site, output, version, cache_dir,
            download_remote=not args.skip_remote_images,
        )
        errors, link_issues = validate_docset(output.resolve(), docs, rows)
        counts: dict[str, int] = {}
        for _, kind, _ in rows:
            counts[kind] = counts.get(kind, 0) + 1
        LOG.info("Created %s", output.resolve())
        LOG.info("Documents: %d, index entries: %d", len(docs), len(rows))
        LOG.info("Entries by type: %s", ", ".join(
            "%s=%d" % (kind, counts[kind]) for kind in sorted(counts)
        ))
        if site.warnings:
            LOG.warning("%d build warning(s):", len(site.warnings))
            for warning in site.warnings:
                LOG.warning("  %s", warning)
        if link_issues:
            LOG.warning(
                "%d unresolved link(s) come from the upstream Markdown itself:",
                len(link_issues),
            )
            for issue in link_issues:
                LOG.warning("  %s", issue)
        if errors:
            LOG.error("Validation failed with %d error(s):", len(errors))
            for error in errors:
                LOG.error("  %s", error)
            return 1
        LOG.info("Validation passed in %.1fs", time.time() - started)
        if args.install:
            dash_dir = Path(args.dash_dir).expanduser() if args.dash_dir else None
            installed = install_docset(output.resolve(), dash_dir, version)
            LOG.info("Installed docset to %s", installed)
        return 0
    except BuildError as exc:
        LOG.error("%s", exc)
        return 1
    except requests.RequestException as exc:
        LOG.error("Network error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
