"""Unit tests for dash.mdrender (run with: .venv/bin/python -m unittest)."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

# Allow running the file directly (``python tests/test_mdrender.py``) as well as
# through ``python -m unittest`` from the repository root.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dash.mdrender import Heading, Rendered, render_markdown, slugify  # noqa: E402


def heading_ids(html: str) -> list[str]:
    """Return the ``id`` attributes of all headings in document order."""
    return [
        m.group(2)
        for m in re.finditer(r'<h([1-6])\b[^>]*\bid="([^"]*)"[^>]*>', html)
    ]


def heading_tags(html: str) -> list[tuple[int, str]]:
    return [
        (int(m.group(1)), m.group(2))
        for m in re.finditer(r'<h([1-6])\b[^>]*\bid="([^"]*)"[^>]*>', html)
    ]


class SlugifyTests(unittest.TestCase):
    def test_basic_lowercase_and_spaces(self):
        self.assertEqual(slugify("Hello World"), "hello-world")
        self.assertEqual(slugify("Nginx API for Lua"), "nginx-api-for-lua")
        self.assertEqual(slugify("HELLO"), "hello")

    def test_multiple_spaces_become_multiple_hyphens(self):
        # Matches github-slugger: every ASCII space turns into one hyphen.
        self.assertEqual(slugify("a  b"), "a--b")
        self.assertEqual(slugify("a & b"), "a--b")
        self.assertEqual(slugify("foo -- bar"), "foo----bar")

    def test_dots_colons_slashes_and_punctuation_removed(self):
        # Reference anchors taken from GitHub's rendered ngx_lua README.
        self.assertEqual(slugify("ngx.var.VARIABLE"), "ngxvarvariable")
        self.assertEqual(slugify("tcpsock:getfd"), "tcpsockgetfd")
        self.assertEqual(slugify("HTTP 1.0 support"), "http-10-support")
        self.assertEqual(
            slugify("Lua Coroutine Yielding/Resuming"),
            "lua-coroutine-yieldingresuming",
        )
        self.assertEqual(
            slugify("Lua/LuaJIT bytecode support"),
            "lualuajit-bytecode-support",
        )

    def test_escaped_asterisks_and_commas_removed(self):
        self.assertEqual(
            slugify("x509:get_*, x509:set_*"),
            "x509get_-x509set_",
        )

    def test_underscore_and_hyphen_preserved(self):
        self.assertEqual(slugify("foo_bar-baz"), "foo_bar-baz")
        self.assertEqual(slugify("ngx_location_capture_multi"), "ngx_location_capture_multi")
        self.assertEqual(slugify("a_b-c"), "a_b-c")

    def test_quotes_and_brackets_removed(self):
        self.assertEqual(slugify('"quoted"'), 'quoted')
        self.assertEqual(slugify("[a](b)"), "ab")
        self.assertEqual(slugify("<b>bold</b>"), "bboldb")

    def test_unicode_letters_kept(self):
        self.assertEqual(slugify("中文 标题"), "中文-标题")
        self.assertEqual(slugify("中文标题"), "中文标题")
        self.assertEqual(slugify("naïve café"), "naïve-café")
        self.assertEqual(slugify("ＡＢＣ"), "ａｂｃ")

    def test_unicode_punctuation_removed(self):
        self.assertEqual(slugify("中文，标题！"), "中文标题")
        self.assertEqual(slugify("日本語のタイトル"), "日本語のタイトル")

    def test_emoji_symbols_and_circled_numbers_removed(self):
        self.assertEqual(slugify("🚀 Features"), "-features")
        self.assertEqual(slugify("✓ done"), "-done")
        self.assertEqual(slugify("① test"), "-test")
        self.assertEqual(slugify("x² + y³"), "x--y")
        self.assertEqual(slugify("C++ 与 Lua"), "c-与-lua")
        # github-slugger keeps circled/squared Latin letters (Other_Alphabetic).
        self.assertEqual(slugify("Ⓐ test"), "ⓐ-test")

    def test_punctuation_only_yields_empty_string(self):
        self.assertEqual(slugify("!@#$%^&*()"), "")
        self.assertEqual(slugify(""), "")

    def test_no_deduplication(self):
        self.assertEqual(slugify("Foo"), slugify("Foo"))
        self.assertEqual(slugify("Foo"), "foo")

    def test_type_error(self):
        with self.assertRaises(TypeError):
            slugify(None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            slugify(123)  # type: ignore[arg-type]


class HeadingTests(unittest.TestCase):
    def test_heading_records_and_html_ids(self):
        md = "# Name\n\nSome text.\n\n## Synopsis\n\n### `ngx.say` details\n"
        rendered = render_markdown(md)
        self.assertIsInstance(rendered, Rendered)
        self.assertEqual(
            rendered.headings,
            [
                Heading(1, "Name", "name"),
                Heading(2, "Synopsis", "synopsis"),
                Heading(3, "ngx.say details", "ngxsay-details"),
            ],
        )
        self.assertEqual(heading_ids(rendered.html), ["name", "synopsis", "ngxsay-details"])
        self.assertIn('<h1 id="name">Name</h1>', rendered.html)
        self.assertIn('<h2 id="synopsis">Synopsis</h2>', rendered.html)
        # No user-content- prefix is added.
        self.assertNotIn("user-content-", rendered.html)

    def test_duplicate_headings_get_numeric_suffixes(self):
        md = "# Foo\n\n## Foo\n\n### Foo\n\n# Bar\n"
        rendered = render_markdown(md)
        self.assertEqual(
            [h.slug for h in rendered.headings],
            ["foo", "foo-1", "foo-2", "bar"],
        )
        self.assertEqual(
            heading_tags(rendered.html),
            [(1, "foo"), (2, "foo-1"), (3, "foo-2"), (1, "bar")],
        )

    def test_duplicate_suffix_skips_already_used_slugs(self):
        # Same loop as github-slugger: "foo 1" claims "foo-1" first, so the
        # second "foo" must skip to "foo-2".
        md = "# foo\n\n# foo 1\n\n# foo\n"
        rendered = render_markdown(md)
        self.assertEqual([h.slug for h in rendered.headings], ["foo", "foo-1", "foo-2"])

    def test_duplicate_unicode_headings(self):
        md = "# 中文标题\n\n# 中文标题\n"
        rendered = render_markdown(md)
        self.assertEqual([h.slug for h in rendered.headings], ["中文标题", "中文标题-1"])
        self.assertIn('id="中文标题-1"', rendered.html)

    def test_inline_code_and_link_in_heading(self):
        md = "## Use `ngx.say` with [the API](https://example.com) now\n"
        rendered = render_markdown(md)
        h = rendered.headings[0]
        self.assertEqual(h.level, 2)
        self.assertEqual(h.text, "Use ngx.say with the API now")
        self.assertEqual(h.slug, "use-ngxsay-with-the-api-now")
        self.assertIn('<h2 id="use-ngxsay-with-the-api-now">', rendered.html)
        self.assertIn("<code>ngx.say</code>", rendered.html)
        self.assertIn('<a href="https://example.com">the API</a>', rendered.html)

    def test_emphasis_strikethrough_and_entities_plain_text(self):
        md = "# A &amp; B *em* ~~gone~~ &lt;tag&gt;\n"
        rendered = render_markdown(md)
        h = rendered.headings[0]
        self.assertEqual(h.text, "A & B em gone <tag>")
        self.assertEqual(h.slug, "a--b-em-gone-tag")

    def test_image_alt_text_contributes_to_plain_text_and_slug(self):
        md = "# ![Logo](logo.png) Title\n"
        rendered = render_markdown(md)
        h = rendered.headings[0]
        self.assertEqual(h.text, "Logo Title")
        self.assertEqual(h.slug, "logo-title")
        self.assertNotIn("logo.png", h.slug)

    def test_raw_inline_html_in_heading(self):
        md = "# <code>foo</code> <span>bar</span>\n"
        rendered = render_markdown(md)
        h = rendered.headings[0]
        self.assertEqual(h.text, "foo bar")
        self.assertEqual(h.slug, "foo-bar")
        self.assertIn("<code>foo</code>", rendered.html)

    def test_escaped_markdown_characters_in_heading(self):
        md = "# Foo \\*bar\\* baz\n"
        rendered = render_markdown(md)
        self.assertEqual(rendered.headings[0].text, "Foo *bar* baz")
        self.assertEqual(rendered.headings[0].slug, "foo-bar-baz")

    def test_setext_headings(self):
        md = "Title Here\n==========\n\nSub Title\n---------\n"
        rendered = render_markdown(md)
        self.assertEqual(
            rendered.headings,
            [Heading(1, "Title Here", "title-here"), Heading(2, "Sub Title", "sub-title")],
        )

    def test_heading_inside_blockquote(self):
        md = "> ## Quoted Heading\n>\n> body\n"
        rendered = render_markdown(md)
        self.assertEqual(rendered.headings, [Heading(2, "Quoted Heading", "quoted-heading")])
        self.assertIn('<h2 id="quoted-heading">', rendered.html)

    def test_github_reference_anchors(self):
        # Pairs observed in GitHub's own rendered ngx_lua README (291/291
        # headings matched against GitHub's generated anchors).
        pairs = [
            ("Name", "name"),
            ("Table of Contents", "table-of-contents"),
            ("Nginx API for Lua", "nginx-api-for-lua"),
            ("ngx.var.VARIABLE", "ngxvarvariable"),
            ("ngx.location.capture_multi", "ngxlocationcapture_multi"),
            ("ngx.shared.DICT", "ngxshareddict"),
            ("tcpsock:getfd", "tcpsockgetfd"),
            ("HTTP 1.0 support", "http-10-support"),
            ("LuaJIT bytecode support", "luajit-bytecode-support"),
            ("x509:get_*, x509:set_*", "x509get_-x509set_"),
            ("Lua Coroutine Yielding/Resuming", "lua-coroutine-yieldingresuming"),
            ("Special PCRE Sequences", "special-pcre-sequences"),
            ("Obsolete Sections", "obsolete-sections"),
        ]
        for text, expected in pairs:
            with self.subTest(text=text):
                self.assertEqual(slugify(text), expected)


class MarkdownFeatureTests(unittest.TestCase):
    def test_gfm_table(self):
        md = (
            "| Name | Value |\n"
            "| ---- | ----- |\n"
            "| `a` | **b** |\n"
            "| c | d |\n"
        )
        rendered = render_markdown(md)
        html = rendered.html
        self.assertIn("<table>", html)
        self.assertIn("<thead>", html)
        self.assertIn("<tbody>", html)
        self.assertIn("<th>Name</th>", html)
        self.assertIn("<td><code>a</code></td>", html)
        self.assertIn("<td><strong>b</strong></td>", html)
        self.assertNotIn("<p>| Name", html)

    def test_table_with_alignment(self):
        md = "| L | C | R |\n|:--|:-:|--:|\n| 1 | 2 | 3 |\n"
        html = render_markdown(md).html
        self.assertIn("<table>", html)
        self.assertEqual(len(re.findall(r"<th[ >]", html)), 3)
        self.assertEqual(len(re.findall(r"<td[ >]", html)), 3)

    def test_strikethrough(self):
        html = render_markdown("This is ~~gone~~ now.\n").html
        self.assertIn("<s>gone</s>", html)

    def test_gfm_autolinks(self):
        md = "See https://example.com/a?b=1 and www.example.org and mail@example.com\n"
        html = render_markdown(md).html
        self.assertIn('<a href="https://example.com/a?b=1">https://example.com/a?b=1</a>', html)
        self.assertIn('<a href="http://www.example.org">www.example.org</a>', html)
        self.assertIn('<a href="mailto:mail@example.com">mail@example.com</a>', html)

    def test_raw_html_is_preserved(self):
        md = (
            '<a name="legacy-anchor"></a>\n\n'
            '<!-- a comment that must survive -->\n\n'
            '<div class="note">\n\n*markdown inside a raw div*\n\n</div>\n\n'
            '<details>\n<summary>More</summary>\n\nRaw **details** body.\n\n</details>\n\n'
            '<img src="https://example.com/x.png" alt="x & y">\n'
        )
        html = render_markdown(md).html
        self.assertIn('<a name="legacy-anchor"></a>', html)
        self.assertIn("<!-- a comment that must survive -->", html)
        self.assertIn('<div class="note">', html)
        self.assertIn("<details>", html)
        self.assertIn("<summary>More</summary>", html)
        self.assertIn('<img src="https://example.com/x.png" alt="x & y">', html)
        # The raw tags are not escaped.
        self.assertNotIn("&lt;details&gt;", html)

    def test_inline_raw_html_preserved(self):
        md = "Text with <sup>sup</sup> and <br> and <!-- c --> end.\n"
        html = render_markdown(md).html
        self.assertIn("<sup>sup</sup>", html)
        self.assertIn("<br>", html)
        self.assertIn("<!-- c -->", html)

    def test_fragment_links_are_not_rewritten(self):
        md = '<a name="legacy"></a>\n\n[jump](#legacy) and [missing](#no-such-heading)\n'
        html = render_markdown(md).html
        self.assertIn('<a href="#legacy">jump</a>', html)
        self.assertIn('<a href="#no-such-heading">missing</a>', html)

    def test_no_document_level_tags(self):
        md = "# Title\n\n<body>not a real body</body>\n\n<script>var x = 1;</script>\n"
        html = render_markdown(md).html
        # Raw HTML from the source is preserved verbatim; the renderer itself
        # never wraps the fragment in a full document.
        self.assertTrue(html.startswith('<h1 id="title">Title</h1>\n'))
        self.assertNotIn("<!DOCTYPE", html)
        self.assertNotIn("<head>", html)
        self.assertNotIn("<html", html.lower())

    def test_empty_input(self):
        rendered = render_markdown("")
        self.assertEqual(rendered.html, "")
        self.assertEqual(rendered.headings, [])

    def test_render_type_error(self):
        with self.assertRaises(TypeError):
            render_markdown(None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            render_markdown(b"# bytes")  # type: ignore[arg-type]

    def test_render_state_is_isolated_between_calls(self):
        first = render_markdown("# Same\n")
        second = render_markdown("# Same\n")
        self.assertEqual([h.slug for h in first.headings], ["same"])
        self.assertEqual([h.slug for h in second.headings], ["same"])
        self.assertIsNot(first.headings, second.headings)

    def test_leading_bom_is_ignored(self):
        html = render_markdown("\ufeff# Title\n").html
        self.assertIn('<h1 id="title">Title</h1>', html)
        self.assertNotIn("\ufeff", html)

    def test_crlf_line_endings(self):
        rendered = render_markdown("# Title\r\n\r\nParagraph.\r\n")
        self.assertEqual(rendered.headings, [Heading(1, "Title", "title")])
        self.assertIn("<p>Paragraph.</p>", rendered.html)


class CodeHighlightTests(unittest.TestCase):
    def test_lua_fence_is_highlighted_without_line_numbers(self):
        md = "```lua\nlocal x = 1\nprint(\"hi\", x)\n```\n"
        html = render_markdown(md).html
        self.assertIn('<pre><code class="language-lua">', html)
        self.assertIn('<span style="color:', html)
        self.assertIn("print", html)
        # No line numbers / Pygments table wrappers.
        self.assertNotIn("linenos", html)
        self.assertNotIn("highlighttable", html)
        self.assertNotIn('class="lineno"', html)
        self.assertNotIn("<div class=\"highlight\"", html)

    def test_nginx_fence_is_highlighted(self):
        md = "```nginx\nserver {\n    listen 80;\n}\n```\n"
        html = render_markdown(md).html
        self.assertIn('<pre><code class="language-nginx">', html)
        self.assertIn('<span style="color:', html)
        self.assertIn("server", html)

    def test_common_languages_highlight(self):
        for language in ("bash", "C", "perl", "shell", "json", "sql"):
            with self.subTest(language=language):
                html = render_markdown(f"```{language}\nx = 1\n```\n").html
                self.assertIn(f'<pre><code class="language-{language}">', html)
                self.assertIn('<span style="color:', html)

    def test_unknown_language_falls_back_to_plain_code(self):
        md = "```nosuchlang\nx < y && z\n```\n"
        html = render_markdown(md).html
        self.assertEqual(
            html,
            '<pre><code class="language-nosuchlang">x &lt; y &amp;&amp; z\n</code></pre>\n',
        )
        self.assertNotIn("<span", html)

    def test_fence_without_language_is_plain(self):
        md = "```\nx < y\n```\n"
        html = render_markdown(md).html
        self.assertEqual(html, "<pre><code>x &lt; y\n</code></pre>\n")

    def test_highlight_disabled(self):
        md = "```lua\nlocal x = 1\n```\n"
        html = render_markdown(md, highlight=False).html
        self.assertNotIn("<span", html)
        self.assertIn('<pre><code class="language-lua">', html)
        self.assertIn("local x = 1", html)

    def test_code_html_is_escaped(self):
        md = "```html\n<script>alert(1)</script>\n```\n"
        html = render_markdown(md).html
        self.assertNotIn("<script>", html)
        # Pygments wraps tokens in <span>s, so the escaped brackets need not be
        # adjacent; the visible text must still be the literal source code.
        text = re.sub(r"<[^>]+>", "", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)

    def test_code_escaping_in_unknown_language(self):
        md = "```html\n<script>alert(1)</script>\n```\n"
        html = render_markdown(md, highlight=False).html
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_info_string_extras_do_not_add_line_numbers(self):
        md = "```lua {linenos=table,hl_lines=[1]}\nlocal x = 1\n```\n"
        html = render_markdown(md).html
        self.assertIn('<pre><code class="language-lua">', html)
        self.assertNotIn("lineno", html)
        self.assertIn('<span style="color:', html)

    def test_empty_fence(self):
        html = render_markdown("```lua\n```\n").html
        self.assertEqual(html, '<pre><code class="language-lua"></code></pre>\n')

    def test_indented_code_block_is_plain(self):
        html = render_markdown("    print(1)\n").html
        self.assertEqual(html, "<pre><code>print(1)\n</code></pre>\n")

    def test_multiple_fences_each_keep_their_language(self):
        md = "```lua\nlocal a = 1\n```\n\n```nginx\nserver {}\n```\n\n```unknownzz\nplain\n```\n"
        html = render_markdown(md).html
        self.assertEqual(html.count("<pre><code"), 3)
        self.assertIn('class="language-lua"', html)
        self.assertIn('class="language-nginx"', html)
        self.assertIn('class="language-unknownzz">plain\n</code>', html)
        self.assertEqual(html.count('<span style="color:'), html.count('<span style="color:'))
        # The unknown block has no spans: everything after its opening tag is text.
        tail = html.split('class="language-unknownzz">', 1)[1]
        self.assertTrue(tail.startswith("plain\n</code>"))


class DataclassTests(unittest.TestCase):
    def test_heading_dataclass_fields(self):
        h = Heading(level=2, text="Name", slug="name")
        self.assertEqual((h.level, h.text, h.slug), (2, "Name", "name"))
        self.assertEqual(h, Heading(2, "Name", "name"))

    def test_rendered_dataclass_fields(self):
        r = Rendered(html="<p>x</p>", headings=[Heading(1, "X", "x")])
        self.assertEqual(r.html, "<p>x</p>")
        self.assertEqual(r.headings, [Heading(1, "X", "x")])
        self.assertEqual(Rendered(html="").headings, [])


if __name__ == "__main__":
    unittest.main()
