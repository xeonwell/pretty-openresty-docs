# OpenResty docset for Dash / Zeal

Generate reference documentation for the latest OpenResty release as a Dash/Zeal docset and install it into the local Dash app.

- **Supported OpenResty version:** `1.31.9.1` (latest stable release at the time of writing)
- **Generated docset:** 66 documents, 1157 search-index entries across 9 Dash entry types
- **Source of truth:** Markdown files bundled in the official `openresty-1.31.9.1.tar.gz` release archive, so the documentation matches the release exactly

## What is included

- **Core:** `lua-nginx-module` (ngx_http_lua directives + Nginx Lua API), `stream-lua-nginx-module`, `lua-resty-core` and its 17 library reference pages (`ngx.*`, `ngx.ssl.*`, `resty.core.time`), and the OpenResty LuaJIT 2.1 extensions
- **Nginx modules:** echo, headers-more, set-misc, srcache, memc, redis2, redis, ngx_postgres, drizzle, rds-json, rds-csv, encrypted-session, array-var, xss, iconv, form-input, ngx_coolkit, ngx_devel_kit, lua-upstream, lua-resty-openssl-aux-module
- **Lua libraries:** lua-resty-* (redis, mysql, memcached, dns, lock, lrucache, limit-traffic, websocket, openssl, rsa, shell, signal, string, upload, upstream-healthcheck), lua-cjson, lua-redis-parser, lua-rds-parser, lua-tablepool
- **Tools:** resty-cli, opm

The generic `nginx` README is intentionally excluded (it documents building NGINX, not the nginx directive reference; use the Nginx docset for that). LuaJIT's OpenResty-maintained README is included as `luajit.html` because its `table.*` / `thread.exdata*` extensions are OpenResty-specific.

## Docset features

- Every page is rendered locally from the release's Markdown: GitHub-compatible heading anchors, GFM tables, raw HTML details blocks, and Pygments syntax highlighting (inline colours, no external CSS needed).
- Search index with Dash types: Directive, Function, Method, Class, Module, Constant, Variable, Command, Guide.
- Method names follow the established conventions (`redis:new`, `dns:query`, `websocket:server:new`, `pkey:sign`, `ssl:clear_certs`), plus module/class entries (`resty.redis`, `ngx.re`, `resty.openssl.pkey`) so searching by module name finds the page.
- Cross-repository GitHub links and relative `*.md` links are rewritten to local pages; local and remote images are downloaded once and stored inside the docset for offline use.
- Stale upstream anchors are repaired conservatively (case/punctuation-insensitive, longest match, explicit aliases, cross-document fallback). The remaining ~24 dead anchors are genuine upstream README mistakes and are reported as warnings, not build failures.
- A generated `index.html` landing page lists all documents grouped by category, with component versions and entry counts.
- Manual index entries cover non-heading-based docs: `ngx_coolkit`, `form-input-nginx-module`, `redis-nginx-module`, and `lua-rds-parser`.

## Requirements

- Python 3.9+ (tested with Python 3.12)
- macOS with Dash 7 for the `--install` / `install.py` helpers (tested with Dash 7.2.1); the generator itself is plain Python and produces a standard `.docset` usable by Zeal or Dash elsewhere
- Network access to download the release archive and remote images (the archive is cached under `dash/.build/`); use `--source` for an offline build

## Install Python dependencies

```bash
cd dash
python3 -m venv ../.venv
source ../.venv/bin/activate
pip install -r requirements.txt
```

## Generate the docset

```bash
cd dash
./openresty.py                # downloads openresty-1.31.9.1.tar.gz (cached), writes ./OpenResty.docset
# or use an already downloaded archive / extracted release / bundle directory:
./openresty.py --source /path/to/openresty-1.31.9.1.tar.gz
./openresty.py --source /path/to/openresty-1.31.9.1/bundle
```

Useful options:

| Option | Description |
|---|---|
| `--version X.Y.Z.W` | Build for another OpenResty release (the component layout must match `specs.py`) |
| `--source PATH` | Release `.tar.gz`, extracted release directory, or `bundle/` directory; skips downloading |
| `--output PATH` | Output docset path (default `./OpenResty.docset`) |
| `--work-dir PATH` | Cache/extraction directory (default `dash/.build`) |
| `--refresh` | Re-download and re-extract the release archive |
| `--skip-remote-images` | Keep third-party image URLs instead of downloading them into the docset |
| `--install` | Install the generated docset into the local Dash after a successful build/validation |
| `--dash-dir PATH` | Override the Dash data directory used by `--install` |

The build ends with a validation pass that checks every document, every index path/anchor, every Dash anchor, and every local link. It exits non-zero on structural problems and prints warnings for unresolved upstream links.

## Install into local Dash

`--install` uses `install.py` in its recommended **local** mode:

1. Backs up the old User Contributed OpenResty docset (2019, OpenResty 1.15.8.1) to `dash/backups/<timestamp>/` and removes it from Dash's data directory so only one OpenResty docset is listed.
2. Installs the new docset atomically to `~/Library/Application Support/Dash/DocSets/OpenResty/OpenResty.docset`.
3. Quits and relaunches Dash so the new index is loaded; Dash generates its own `optimizedIndex.dsidx` cache (plain `Documents/` docsets are supported natively by Dash 7; no `tarix.tgz` is required).

```bash
cd dash
./openresty.py --install            # build + validate + install
# or, if OpenResty.docset was already built:
python3 install.py install --docset OpenResty.docset --mode local
```

The install helper can also be driven separately:

```bash
python3 install.py install --docset OpenResty.docset --mode local --dry-run   # preview only
python3 install.py status                                                    # installed OpenResty bundles + backups
python3 install.py rollback --backup-dir backups/<timestamp>                 # restore the old docset
python3 verify.py --source-docset OpenResty.docset --expect-version 1.31.9.1 # post-install verification
```

If macOS Automation permissions block `osascript` from quitting Dash, quit Dash with Cmd+Q yourself and rerun the installer with `--no-quit`.

Verification (`verify.py`) is read-only and checks the installed layout, index integrity, byte-equality with the generated source, removal of the stale 2019 docset, and whether the running Dash has opened the new index. Use `--trigger-search QUERY` to open `dash://openresty:QUERY` in Dash.

## Tests

```bash
python -m unittest discover -s tests -p 'test_*.py'
```

- `tests/test_mdrender.py` — 51 tests for Markdown rendering, GitHub slugging, Pygments fences, raw HTML and deduplication
- `tests/test_openresty.py` — index extraction rules (standard sections, stream-lua sibling headings, websocket modules, lua-resty-openssl hierarchy), manual entries and anchor repair

## Project layout

| File | Purpose |
|---|---|
| `openresty.py` | CLI + build pipeline: fetch/extract release, render docs, index, rewrite links/images, write docset, validate, optionally install |
| `specs.py` | Declarative list of the 66 documents, their source files, output names, groups and index rules |
| `mdrender.py` | Markdown → HTML fragment renderer with GitHub-compatible heading IDs |
| `docset.css` | Self-contained stylesheet copied into the docset |
| `install.py` | Safe Dash install / rollback / status helper with backups |
| `verify.py` | Read-only post-install verification |
| `diff_entries.py` | Compare entries between two `docSet.dsidx` databases |
| `icon.png`, `icon@2x.png` | Docset icons |

## Notes and known limitations

- The generated docs mirror the release bundle; where upstream READMEs contain dead anchors (mostly old release-note links in echo/headers-more, `drizzle_process`, and an OpenSSL compat TOC entry), those links remain as-is and are listed as build warnings. All other stale anchors are rewritten to the closest valid heading.
- `lua-rds-parser`'s README is plain indented text with no Markdown headings; it is rendered as a preformatted page with manual index entries.
- Raw-HTML glitches in a few upstream READMEs (`<key>`, e-mail-style `<... at ...>`, `<html><body>` examples) are escaped during rendering so text is not lost.
- Building for a different OpenResty release may require updating `specs.py` if component versions, README paths, or section headings changed.

## Reference

- [OpenResty 1.31.9.1 release](https://github.com/openresty/openresty/releases/tag/v1.31.9.1)
- [Dash docset format](https://kapeli.com/docsets)
