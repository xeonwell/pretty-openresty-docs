"""Markdown -> embeddable HTML fragment rendering for the OpenResty docset.

The public API is intentionally small and stable:

* :class:`Heading` -- ``level``, ``text`` (plain text), ``slug`` (final ``id``).
* :class:`Rendered` -- ``html`` (body-level fragment) and ``headings``.
* :func:`render_markdown` -- CommonMark + GFM tables/strikethrough/autolinks,
  raw HTML passthrough, Pygments-highlighted fenced code, and GitHub-style
  heading anchors (``<h1 id="name">``).
* :func:`slugify` -- the base GitHub-compatible slug (no de-duplication).

Design notes
------------
* Headings are assigned ``id`` attributes using the same algorithm as
  GitHub's ``github-slugger``: lowercase, strip punctuation/symbols/control
  characters, keep unicode letters/marks/numbers (``Nd``/``Nl``) and connector
  punctuation (``_`` and friends), turn spaces into hyphens.  Duplicate
  headings are de-duplicated with ``-1``, ``-2``, ... in document order.
  Slugs are emitted verbatim (no ``user-content-`` prefix).
* ``Heading.text`` is the plain text of the rendered heading: inline code,
  link labels, image alt text and decoded entities are included; HTML tags and
  emphasis markers are not.  The slug is computed from that plain text.
* Raw HTML in the Markdown source (``<a name>``, ``<img>``, ``<details>``,
  comments, ...) is passed through untouched.
* Fenced code blocks with a language known to Pygments are highlighted with
  inline token colours (no stylesheet required, no line numbers).  Unknown
  languages, and ``highlight=False``, fall back to markdown-it's plain
  ``<pre><code class="language-...">`` output.
"""

from __future__ import annotations

import html as _html
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

from markdown_it import MarkdownIt
from pygments import highlight as _pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

__all__ = ["Heading", "Rendered", "render_markdown", "slugify"]


@dataclass
class Heading:
    """A rendered heading.

    Attributes:
        level: Heading level, 1-6.
        text: Plain text of the heading (no markup).
        slug: Final ``id`` attribute emitted on the heading element; unique
            within the document (duplicates get ``-1``, ``-2``, ...).
    """

    level: int
    text: str
    slug: str


@dataclass
class Rendered:
    """Result of :func:`render_markdown`.

    Attributes:
        html: Body-level HTML fragment (no ``<html>``/``<head>``/``<body>``).
        headings: Headings in document order, with their final slugs.
    """

    html: str
    headings: list[Heading] = field(default_factory=list)


# Alphabetic symbols kept by github-slugger (Unicode "Other_Alphabetic"
# circled/squared Latin letters), which are category ``So`` rather than ``L*``.
_EXTRA_KEPT_RANGES = (
    (0x24B6, 0x24E9),
    (0x1F130, 0x1F149),
    (0x1F150, 0x1F169),
    (0x1F170, 0x1F189),
)


def _is_kept_symbol(ch: str) -> bool:
    code = ord(ch)
    return any(start <= code <= end for start, end in _EXTRA_KEPT_RANGES)


def slugify(text: str) -> str:
    """Return the base GitHub-compatible slug for ``text``.

    This mirrors GitHub's ``github-slugger`` algorithm closely:

    * lower-case the text;
    * drop everything except unicode letters (``L*``), marks (``M*``),
      decimal/letter numbers (``Nd``, ``Nl``), connector punctuation
      (``_`` and peers), the ASCII hyphen ``-``, and the ASCII space;
    * keep the four Unicode blocks of circled/squared Latin letters
      (``U+24B6..U+24E9``, ``U+1F130..U+1F149``, ``U+1F150..U+1F169``,
      ``U+1F170..U+1F189``) which ``github-slugger`` also keeps;
    * replace every ASCII space with ``-``.

    No de-duplication is performed here; :func:`render_markdown` appends
    ``-1``, ``-2``, ... for repeated headings.  Examples::

        >>> slugify("Nginx API for Lua")
        'nginx-api-for-lua'
        >>> slugify("ngx.var.VARIABLE")
        'ngxvarvariable'
        >>> slugify("x509:get_*, x509:set_*")
        'x509get_-x509set_'
        >>> slugify("中文 标题")
        '中文-标题'
    """
    if not isinstance(text, str):
        raise TypeError(f"slugify() expects str, got {type(text).__name__}")
    out: list[str] = []
    for ch in text.lower():
        if ch == " ":
            out.append("-")
        elif ch == "-":
            out.append(ch)
        else:
            category = unicodedata.category(ch)
            if (
                category[0] in "LM"
                or category in ("Nd", "Nl", "Pc")
                or _is_kept_symbol(ch)
            ):
                out.append(ch)
    return "".join(out)


class _Slugger:
    """Per-document slug de-duplicator, same behaviour as github-slugger."""

    def __init__(self) -> None:
        self._occurrences: dict[str, int] = {}

    def slug(self, text: str) -> str:
        base = slugify(text)
        result = base
        while result in self._occurrences:
            self._occurrences[base] += 1
            result = f"{base}-{self._occurrences[base]}"
        self._occurrences[result] = 0
        return result


# ---------------------------------------------------------------------------
# Token handling
# ---------------------------------------------------------------------------

_ENV_HEADINGS = "_mdrender_headings"
_ENV_SLUGGER = "_mdrender_slugger"
_ENV_HIGHLIGHT = "_mdrender_highlight"

# Inline token types whose text content contributes to the heading plain text.
_TEXT_TOKENS = frozenset(("text", "text_special", "code_inline"))


def _append_inline_text(children, parts: list[str]) -> None:
    """Collect the visible plain text of inline tokens into ``parts``."""
    for child in children:
        token_type = child.type
        if token_type in _TEXT_TOKENS:
            parts.append(child.content)
        elif token_type == "image":
            # The alt text is what a reader sees if the image is unavailable;
            # use it for both Heading.text and the slug.
            if child.children:
                _append_inline_text(child.children, parts)
            elif child.content:
                parts.append(child.content)
        elif token_type in ("softbreak", "hardbreak"):
            # A line break in a setext heading behaves like a space.
            parts.append(" ")
        # link_open/link_close, emphasis markers and html_inline tags carry no
        # text; html_inline *content* is tags only (text around them is separate
        # text tokens), so they are ignored.


def _heading_text(inline_token) -> str:
    parts: list[str] = []
    _append_inline_text(inline_token.children or (), parts)
    return "".join(parts).strip()


def _assign_heading_ids(state) -> None:
    """Core rule: give every heading a GitHub-style ``id`` and record it."""
    env = state.env
    headings = env.get(_ENV_HEADINGS)
    slugger = env.get(_ENV_SLUGGER)
    if headings is None or slugger is None:
        # Rendering was started with a caller-owned environment that lacks our
        # state (e.g. someone reused the module-level parser directly); do
        # nothing rather than fail.
        return
    tokens = state.tokens
    for index, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        inline = tokens[index + 1] if index + 1 < len(tokens) else None
        text = _heading_text(inline) if inline is not None and inline.type == "inline" else ""
        slug = slugger.slug(text)
        token.attrSet("id", slug)
        headings.append(Heading(level=int(token.tag[1:]), text=text, slug=slug))


# ---------------------------------------------------------------------------
# Fenced code highlighting
# ---------------------------------------------------------------------------

@lru_cache(maxsize=64)
def _get_lexer(language: str):
    """Return a Pygments lexer for ``language`` or ``None`` if unknown."""
    try:
        return get_lexer_by_name(language, stripnl=False, ensurenl=False)
    except ClassNotFound:
        return None


# ``nowrap`` avoids Pygments' own <div><pre> wrapper so the surrounding
# <pre><code> structure stays identical to markdown-it's default fence output.
# ``noclasses=True`` inlines the token colours, so the fragment renders
# correctly without shipping a Pygments stylesheet.
_PYGMENTS_FORMATTER = HtmlFormatter(nowrap=True, noclasses=True, style="default")


def _build_markdown() -> MarkdownIt:
    # "gfm-like" = CommonMark + tables + strikethrough + linkify autolinks,
    # with raw HTML enabled.
    md = MarkdownIt(
        "gfm-like",
        {
            "html": True,
            "linkify": True,
            "typographer": False,
            "breaks": False,
        },
    )
    md.core.ruler.after("inline", "mdrender_heading_ids", _assign_heading_ids)

    default_fence = md.renderer.fence

    def render_fence(tokens, idx, options, env):
        token = tokens[idx]
        if not env.get(_ENV_HIGHLIGHT, True):
            return default_fence(tokens, idx, options, env)
        info = token.info.strip() if token.info else ""
        if not info:
            return default_fence(tokens, idx, options, env)
        language = info.split(None, 1)[0]
        lexer = _get_lexer(language)
        if lexer is None:
            # Unknown language: plain escaped <pre><code class="language-X">.
            return default_fence(tokens, idx, options, env)
        highlighted = _pygments_highlight(token.content, lexer, _PYGMENTS_FORMATTER)
        lang_attr = _html.escape(language, quote=True)
        return (
            f'<pre><code class="language-{lang_attr}">{highlighted}</code></pre>\n'
        )

    md.renderer.rules["fence"] = render_fence
    return md


_MARKDOWN = _build_markdown()


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def render_markdown(text: str, *, highlight: bool = True) -> Rendered:
    """Render Markdown ``text`` to an embeddable HTML fragment.

    Args:
        text: Markdown source.  ``\r\n`` and ``\r`` line endings are
            normalised by the parser; a leading BOM is ignored.
        highlight: When true (default), fenced code blocks whose info string
            names a language known to Pygments are syntax-highlighted with
            inline colours.  When false, all code blocks use the plain
            ``<pre><code>`` output.

    Returns:
        A :class:`Rendered` with the body-level HTML fragment and the list of
        :class:`Heading` objects in document order.  The HTML never contains
        ``<html>``, ``<head>`` or ``<body>`` tags and is safe to insert into
        a page body.

    Raises:
        TypeError: If ``text`` is not a string.
    """
    if not isinstance(text, str):
        raise TypeError(
            f"render_markdown() expects str, got {type(text).__name__}"
        )
    if text.startswith("\ufeff"):
        text = text[1:]
    env = {
        _ENV_HEADINGS: [],
        _ENV_SLUGGER: _Slugger(),
        _ENV_HIGHLIGHT: bool(highlight),
    }
    html = _MARKDOWN.render(text, env)
    return Rendered(html=html, headings=list(env[_ENV_HEADINGS]))
