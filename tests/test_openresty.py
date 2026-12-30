"""Unit tests for the OpenResty docset generator (dash/openresty.py)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dash import openresty as gen  # noqa: E402
from dash import specs  # noqa: E402
from dash.mdrender import render_markdown  # noqa: E402


def headings(markdown: str):
    return render_markdown(markdown, highlight=False).headings


def triples(hits):
    return [(hit.name, hit.type, hit.anchor) for hit in hits]


class StandardSectionTests(unittest.TestCase):
    def test_direct_children_only(self):
        hs = headings(
            "# Directives\n\n## foo\n\nText\n\n### nested\n\n## bar\n\n# Other\n\n## baz\n"
        )
        hits = gen._hits_for_section(
            hs, {"section": "Directives", "type": "Directive"}, None
        )
        self.assertEqual(
            triples(hits),
            [("foo", "Directive", "foo"), ("bar", "Directive", "bar")],
        )

    def test_method_module_prefix(self):
        hs = headings("# Methods\n\n## new\n\n## get\n\n# Other\n\n## x\n")
        hits = gen._hits_for_section(
            hs, {"section": "Methods", "type": "Method"}, "redis"
        )
        self.assertEqual(
            triples(hits),
            [("redis:new", "Method", "new"), ("redis:get", "Method", "get")],
        )

    def test_non_method_types_are_not_prefixed(self):
        hs = headings("# Constants\n\n## BAD_REPLY\n")
        hits = gen._hits_for_section(
            hs, {"section": "Constants", "type": "Constant"}, "ignored"
        )
        self.assertEqual(triples(hits), [("BAD_REPLY", "Constant", "bad_reply")])

    def test_explicit_levels(self):
        hs = headings(
            "# GC\n\n## Generic\n\n### gettable_params\n\n### set_params\n\n# Next\n\n### other\n"
        )
        hits = gen._hits_for_section(
            hs, {"section": "GC", "type": "Method", "levels": [3]}, None
        )
        self.assertEqual([h.name for h in hits], ["gettable_params", "set_params"])

    def test_missing_section_is_an_error(self):
        hs = headings("# Name\n")
        with self.assertRaises(gen.BuildError):
            gen._hits_for_section(hs, {"section": "Missing", "type": "Function"}, None)


class SiblingSectionTests(unittest.TestCase):
    def test_stream_lua_style_sections(self):
        hs = headings(
            "# Description\n\n"
            "## Directives\n\n"
            "## a\n\n## b\n\n"
            "## Nginx API for Lua\n\n"
            "## c\n\n"
            "# TODO\n\n## d\n"
        )
        hits = gen._hits_for_siblings(
            hs,
            {"siblings": {"Directives": "Directive", "Nginx API for Lua": "Function"}},
            None,
        )
        self.assertEqual(
            triples(hits),
            [
                ("a", "Directive", "a"),
                ("b", "Directive", "b"),
                ("c", "Function", "c"),
            ],
        )


class ModuleSectionTests(unittest.TestCase):
    def test_websocket_style_modules(self):
        hs = headings(
            "# Modules\n\n"
            "## resty.websocket.server\n\n### Methods\n\n#### new\n\n#### send_text\n\n"
            "## resty.websocket.client\n\n### Methods\n\n#### client:new\n\n#### client:connect\n\n"
            "## resty.websocket.protocol\n\n### Methods\n\n#### protocol.recv_frame\n"
        )
        rule = {
            "modules": {
                "section": "Modules",
                "class_level": 2,
                "method_level": 4,
                "prefix": "websocket",
            }
        }
        self.assertEqual(
            triples(gen._hits_for_modules(hs, rule["modules"], None)),
            [
                ("resty.websocket.server", "Class", "restywebsocketserver"),
                ("websocket:server:new", "Method", "new"),
                ("websocket:server:send_text", "Method", "send_text"),
                ("resty.websocket.client", "Class", "restywebsocketclient"),
                ("websocket:client:new", "Method", "clientnew"),
                ("websocket:client:connect", "Method", "clientconnect"),
                ("resty.websocket.protocol", "Class", "restywebsocketprotocol"),
                ("websocket:protocol:recv_frame", "Method", "protocolrecv_frame"),
            ],
        )


class OpenSSLTests(unittest.TestCase):
    def test_modules_methods_constants_and_comma_groups(self):
        hs = headings(
            "# Synopsis\n\n"
            "## resty.openssl.version\n\n"
            "### version_num\n\n### version.OPENSSL_3X\n\n### version.info\n\n"
            "## resty.openssl.pkey\n\n"
            "### pkey.new\n\n### pkey:sign\n\n"
            "## pkey:gettable_params, pkey:settable_params\n\n"
            "### pkey:get_parameters\n\n"
            "# After\n"
        )
        rule = {
            "section": "Synopsis",
            "class_prefix": "resty.openssl",
            "split": True,
            "constants": ["version_num", "version.OPENSSL_3X"],
        }
        hits = gen._hits_for_openssl(hs, rule, None)
        self.assertEqual(
            triples(hits),
            [
                ("resty.openssl.version", "Class", "restyopensslversion"),
                ("version_num", "Constant", "version_num"),
                ("version.OPENSSL_3X", "Constant", "versionopenssl_3x"),
                ("version.info", "Method", "versioninfo"),
                ("resty.openssl.pkey", "Class", "restyopensslpkey"),
                ("pkey.new", "Method", "pkeynew"),
                ("pkey:sign", "Method", "pkeysign"),
                ("pkey:gettable_params", "Method", "pkeygettable_params-pkeysettable_params"),
                ("pkey:settable_params", "Method", "pkeygettable_params-pkeysettable_params"),
                ("pkey:get_parameters", "Method", "pkeyget_parameters"),
            ],
        )


class ManualEntryTests(unittest.TestCase):
    def test_explicit_entries_use_heading_anchor(self):
        hs = headings("# Name\n\n## Usage\n\ntext\n")
        hits = gen._hits_for_entries(
            hs,
            [
                {"name": "set_form_input", "type": "Directive", "anchor": "Usage"},
                {"name": "parse", "type": "Function"},
            ],
        )
        self.assertEqual(
            triples(hits),
            [("set_form_input", "Directive", "usage"), ("parse", "Function", None)],
        )

    def test_doc_entries_and_deduplication(self):
        hs = headings("# Directives\n\n## foo\n")
        spec = {
            "index": [{"section": "Directives", "type": "Directive"}],
            "doc_entries": [{"name": "demo", "type": "Module"}],
        }
        hits = gen.build_hits(spec, hs)
        self.assertEqual(
            triples(hits),
            [("foo", "Directive", "foo"), ("demo", "Module", None)],
        )


class AnchorRepairTests(unittest.TestCase):
    def make_doc(self, output, anchors):
        return gen.DocContext(
            spec={"bundle": "x"},
            bundle_dir=Path("."),
            component_version="",
            source_rel="README.md",
            output=output,
            title=output,
            headings=[],
            hits=[],
            anchors=set(anchors),
            anchor_order=list(anchors),
        )

    def test_normalized_fuzzy_and_longest_matches(self):
        site = gen.Site([], "test")
        doc = self.make_doc(
            "lua-nginx-module",
            [
                "rewrite_by_lua",
                "rewrite_by_lua_block",
                "rewrite_by_lua_file",
                "versionopenssl_3x",
                "tcpsockgetfd",
                "restyopensslbn",
                "author",
            ],
        )
        self.assertEqual(site._locate_anchor(doc, "versionOPENSSL_3X")[0], "versionopenssl_3x")
        self.assertEqual(site._locate_anchor(doc, "resty.openssl.bn")[0], "restyopensslbn")
        self.assertEqual(site._locate_anchor(doc, "getfd")[0], "tcpsockgetfd")
        self.assertEqual(
            site._locate_anchor(doc, "rewrite_by_lua_file_block")[0],
            "rewrite_by_lua_file",
        )
        self.assertEqual(site._locate_anchor(doc, "authors")[0], "author")

    def test_cross_document_fallback(self):
        core = self.make_doc("stream-lua-nginx-module", ["directives", "nginx-api-for-lua"])
        nginx = self.make_doc("lua-nginx-module", ["lua_code_cache", "directives"])
        site = gen.Site([core, nginx], "test")
        self.assertEqual(
            site._locate_cross_doc("lua_code_cache"),
            (nginx, "lua_code_cache"),
        )
        self.assertIsNone(site._locate_cross_doc("directives"))


class SpecsSanityTests(unittest.TestCase):
    def test_outputs_are_unique_and_complete(self):
        outputs = [doc["output"] for doc in specs.DOCS]
        self.assertEqual(len(outputs), len(set(outputs)))
        self.assertEqual(len(specs.DOCS), 66)
        for spec in specs.DOCS:
            self.assertIn("bundle", spec)
            self.assertIn("source", spec)
            self.assertIn("group", spec)
            self.assertIn(spec["group"], specs.GROUPS)

    def test_expected_dash_types(self):
        self.assertEqual(gen._entry_name("sign", "Method", "pkey"), "pkey:sign")
        self.assertEqual(gen._entry_name("foo", "Directive", "x"), "foo")
        self.assertEqual(gen._entry_name("foo", "Function", "x"), "foo")
        self.assertEqual(
            gen._entry_name("a, b", "Method", None),
            "a, b",
        )


if __name__ == "__main__":
    unittest.main()
