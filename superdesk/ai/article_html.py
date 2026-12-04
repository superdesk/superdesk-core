"""Send the HTML fields of an article to a provider and read the answer back

Media, embeds and custom blocks are swapped for placeholders before sending and put back after. Protect
before cleaning and clean before restoring: the cleaner drops comments, and the ``EMBED START`` and
``EMBED END`` comments are part of the blocks.
"""

import re
from collections import Counter
from dataclasses import dataclass
from html import escape, unescape
from html.parser import HTMLParser
from typing import Collection, Mapping, Sequence

from lxml import etree
from lxml import html as lxml_html
from lxml.html import clean
from quart_babel import gettext

from superdesk.text_utils import get_text

from .errors import AIAnswerError

#: Placeholders are ``<hr>`` because a void element cannot swallow the text after it, however the
#: provider closes it. A custom element could.
PLACEHOLDER_ATTR = "data-sd-block"

MULTI_LINE_QUOTE_CLASS = "multi-line-quote"

CUSTOM_EDITOR_TAG_ATTR = "custom-editor-tag-id"

#: Tags the editor reads back from the HTML of a field. Anything else is removed, keeping its text.
ALLOWED_TAGS = frozenset(
    {
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "b",
        "strong",
        "i",
        "em",
        "u",
        "s",
        "sub",
        "sup",
        "code",
        "span",
        "a",
        "br",
        "ul",
        "ol",
        "li",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
        "blockquote",
        "pre",
        "div",
        "hr",
    }
)

_KILLED_TAGS = frozenset({"script", "style", "head"})

#: ``data-attachment`` is how the editor links to an attachment, such a link has no ``href``. A span
#: is kept only as a custom editor tag.
_ALLOWED_ATTRS: Mapping[str, frozenset[str]] = {
    "a": frozenset({"href", "target", "data-attachment"}),
    "div": frozenset({"class"}),
    "hr": frozenset({PLACEHOLDER_ATTR}),
    "span": frozenset({CUSTOM_EDITOR_TAG_ATTR}),
    "td": frozenset({"rowspan", "colspan"}),
    "th": frozenset({"rowspan", "colspan"}),
}

_ALL_ALLOWED_ATTRS = frozenset().union(*_ALLOWED_ATTRS.values())

# Besides ``EMBED START`` comments, media and embeds come as these divs or, when pasted, as bare tags
_BARE_EMBED_TAGS = frozenset({"figure", "iframe", "script", "img", "video", "audio"})
_EMBED_CLASSES = frozenset({"embed-block", "article-embed-block"})
_BLOCK_ATTRS = frozenset({"data-association-key", "data-custom-block-type"})

_VOID_TAGS = frozenset({"img"})

_MEDIA_TAGS = frozenset({"img", "video", "audio"})

_CODE_EMBED_CLASS = "embed-block"
_DESCRIPTION_CLASS = "embed-block__description"

# The editor builds a block from its association only for these two types, others are plain embeds
_MEDIA_COMMENT_RE = re.compile(r'^\s*EMBED START (?:Image|Video) \{id: "(?P<key>[^"]*)"\}')

# A start tag as written by the editor. The HTML parser also accepts attributes with no space between
# them, which is how an alt text holding an unescaped quote reads (alt="12" vinyl" or alt="a "b>), so a
# tag that does not match is not trusted.
_WELL_FORMED_TAG_RE = re.compile(
    r"""
    <[a-zA-Z][^\s/>]*                                  # tag name
    (?:
        \s+[^\s"'=<>/]+                               # attribute name, after a space
        (?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?  # optional value
    )*
    \s*/?>
    """,
    re.VERBOSE,
)

# A placeholder as clean_html writes it, the value may be anything a provider put there
_PLACEHOLDER_RE = re.compile(rf'<hr {PLACEHOLDER_ATTR}(?:="(?P<number>[^"]*)")?>')

# Left outside the sections when a literal ``</field>`` closes one early
_STRAY_FIELD_TAG_RE = re.compile(r"<\s*/?\s*field\b", re.IGNORECASE)

# Escaped in the content, so it cannot close its section
_FIELD_TAG_RE = re.compile(r"<(?P<tag>\s*/?\s*field)", re.IGNORECASE)

_LINE_BREAKS_RE = re.compile(r"\s*\n\s*")

# Something shaped like a tag, a comment or a declaration
_MARKUP_RE = re.compile(r"<[a-zA-Z/!?][^<>]*>")

# A ``<`` that does not start one of those, which the HTML parser would still read as the start of a
# tag and drop the rest of the answer with ("Why A<B matters" would come back as "Why A")
_BARE_LESS_THAN_RE = re.compile(r"<(?![a-zA-Z/!?][^<>]*>)")

_FIELD_SECTION_RE = re.compile(
    r"""
    <field\s+name\s*=\s*(?P<quote>["'])(?P<name>.*?)(?P=quote)\s*>  # <field name="headline">
    (?P<content>.*?)
    </field\s*>
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


class UnreadableHTMLError(ValueError):
    pass


@dataclass(frozen=True)
class ProtectedBlock:
    """A block taken out of the text, to be put back byte for byte

    :param association_key: ``editor_0`` style key of an image or a video
    :param caption: Text of the figcaption, or of a code embed's description
    :param alt: ``alt`` text of the media element, for blocks with an ``association_key`` only
    """

    html: str
    association_key: str | None = None
    caption: str | None = None
    alt: str | None = None


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    has_caption: bool = False
    association_key: str | None = None

    #: A placeholder already in the text, removed so the text cannot pass for a block
    planted: bool = False


class _OffsetParser(HTMLParser):
    """An HTML parser that knows where in the text it is, so parts of the text can be cut out as they are"""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=False)
        self._text = text
        self._line_starts = [0] + [match.end() for match in re.finditer("\n", text)]

    def _offset(self) -> int:
        line, column = self.getpos()

        return self._line_starts[line - 1] + column

    def _start_tag_end(self) -> int:
        return self._offset() + len(self.get_starttag_text() or "")


class _BlockScanner(_OffsetParser):
    """Finds block offsets, so a block goes back byte for byte, which a parse and rewrite would not"""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self._spans: list[_Span] = []
        self._open_tag: str | None = None
        self._open_start = 0
        self._open_has_caption = False
        self._depth = 0
        self._embed_start: tuple[int, str | None] | None = None

    def scan(self) -> list[_Span]:
        """Return the outermost blocks in order"""

        self.feed(self._text)
        self.close()

        if self._open_tag is not None:
            self._spans.append(_Span(self._open_start, len(self._text), self._open_has_caption))

        outermost: list[_Span] = []
        for span in sorted(self._spans, key=lambda span: span.start):
            if not outermost or span.start >= outermost[-1].end:
                outermost.append(span)

        return outermost

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._open_tag is not None:
            if tag == self._open_tag:
                self._depth += 1
            return

        if tag == "hr" and PLACEHOLDER_ATTR in dict(attrs):
            self._spans.append(_Span(self._offset(), self._start_tag_end(), planted=True))
            return

        if not _is_block_start(tag, dict(attrs)):
            return

        start = self._offset()

        if tag in _VOID_TAGS:
            self._spans.append(_Span(start, self._start_tag_end()))
            return

        self._open_tag = tag
        self._open_start = start
        self._open_has_caption = tag == "figure" or _CODE_EMBED_CLASS in _classes(attrs)
        self._depth = 1

    def handle_endtag(self, tag: str) -> None:
        if tag != self._open_tag:
            return

        self._depth -= 1
        if self._depth == 0:
            start = self._offset()
            end = self._text.find(">", start) + 1 or len(self._text)
            self._spans.append(_Span(self._open_start, end, self._open_has_caption))
            self._open_tag = None

    def handle_comment(self, data: str) -> None:
        stripped = data.strip()

        if stripped.startswith("EMBED START"):
            if self._embed_start is None:
                match = _MEDIA_COMMENT_RE.match(data)
                self._embed_start = (self._offset(), match.group("key") if match else None)
        elif stripped.startswith("EMBED END") and self._embed_start is not None:
            start, key = self._embed_start
            end = self._text.find("-->", self._offset()) + len("-->")
            self._spans.append(_Span(start, end, has_caption=True, association_key=key))
            self._embed_start = None


def _is_block_start(tag: str, attrs: Mapping[str, str | None]) -> bool:
    if tag in _BARE_EMBED_TAGS:
        return True

    if tag != "div":
        return False

    classes = set((attrs.get("class") or "").split())

    return bool(_BLOCK_ATTRS & attrs.keys()) or bool(_EMBED_CLASSES & classes)


def _placeholder(number: int) -> str:
    return f'<hr {PLACEHOLDER_ATTR}="{number}">'


@dataclass(frozen=True)
class _StartTag:
    start: int
    end: int
    name: str
    attrs: list[tuple[str, str | None]]
    well_formed: bool
    self_closing: bool

    def render(self, **values: str) -> str:
        """The tag with some attribute values replaced, the others in their order"""

        attrs = [(name, values.get(name, value)) for name, value in self.attrs]
        rendered = "".join(f" {name}" if value is None else f' {name}="{escape(value)}"' for name, value in attrs)

        return f"<{self.name}{rendered}{' /' if self.self_closing else ''}>"


class _BlockParts(_OffsetParser):
    """Finds the caption and the media element of a block

    The caption of a code embed is its description paragraph, never a figcaption of the embed code.
    Any other block's caption is its first figcaption.
    """

    def __init__(self, block_html: str) -> None:
        super().__init__(block_html)
        self.media: _StartTag | None = None
        self._is_code_embed = False
        self._caption_spans: dict[str, tuple[int, int]] = {}
        self._open_caption: tuple[str, int] | None = None

        self.feed(block_html)
        self.close()

    @property
    def caption_span(self) -> tuple[int, int] | None:
        """Where the text of the caption starts and ends"""

        return self._caption_spans.get("p" if self._is_code_embed else "figcaption")

    @property
    def alt(self) -> str | None:
        if self.media is None or not self.media.well_formed:
            return None

        return dict(self.media.attrs).get("alt")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = _classes(attrs)

        if tag == "div" and _CODE_EMBED_CLASS in classes:
            self._is_code_embed = True

        if tag in _MEDIA_TAGS and self.media is None:
            text = self.get_starttag_text() or ""
            self.media = _StartTag(
                start=self._offset(),
                end=self._start_tag_end(),
                name=tag,
                attrs=attrs,
                well_formed=_WELL_FORMED_TAG_RE.fullmatch(text) is not None,
                self_closing=text.endswith("/>"),
            )

        is_caption = tag == "figcaption" or (tag == "p" and _DESCRIPTION_CLASS in classes)
        if is_caption and tag not in self._caption_spans and self._open_caption is None:
            self._open_caption = (tag, self._start_tag_end())

    def handle_endtag(self, tag: str) -> None:
        if self._open_caption is not None and tag == self._open_caption[0]:
            self._caption_spans[tag] = (self._open_caption[1], self._offset())
            self._open_caption = None


def _classes(attrs: list[tuple[str, str | None]]) -> list[str]:
    return (dict(attrs).get("class") or "").split()


def _caption_text(block_html: str) -> str | None:
    span = _BlockParts(block_html).caption_span

    return read_plain_text(block_html[span[0] : span[1]]).strip() if span else None


def protect_blocks(html: str, first_number: int = 0) -> tuple[str, list[ProtectedBlock]]:
    """Swap every block the provider must not see or change for a numbered placeholder

    Tables and multi-line quotes are not blocks, their text is worked on. A placeholder already in the
    text is removed, so the text cannot pass for a block.

    :param first_number: Number of the first placeholder, so the fields of one request do not repeat numbers
    """

    parts: list[str] = []
    blocks: list[ProtectedBlock] = []
    cursor = 0

    for span in _BlockScanner(html).scan():
        parts.append(html[cursor : span.start])
        cursor = span.end
        if span.planted:
            continue

        block_html = html[span.start : span.end]
        parts.append(_placeholder(first_number + len(blocks)))
        blocks.append(
            ProtectedBlock(
                html=block_html,
                association_key=span.association_key,
                caption=_caption_text(block_html) if span.has_caption else None,
                alt=_BlockParts(block_html).alt if span.association_key else None,
            )
        )

    parts.append(html[cursor:])

    return "".join(parts), blocks


def restore_blocks(
    html: str,
    blocks: Sequence[ProtectedBlock],
    captions: Mapping[int, str] | None = None,
    alts: Mapping[int, str] | None = None,
    first_number: int = 0,
) -> str:
    """Put the blocks back where their placeholders are

    :param html: Text as :func:`clean_html` returns it, which writes every placeholder the same way
    :param captions: Plain caption text, by placeholder number
    :param alts: Plain ``alt`` text, by placeholder number
    :raises AIAnswerError: If a placeholder is missing, repeated, unknown or out of order, so a block is
        never moved or dropped silently
    :raises ValueError: If a caption or alt text is given for a block that has none
    """

    numbers = range(first_number, first_number + len(blocks))
    captions = captions or {}
    alts = alts or {}
    unmatched = sorted((set(captions) | set(alts)) - set(numbers))
    if unmatched:
        raise ValueError(f"No block at the numbers {unmatched}")

    by_value = {str(number): number for number in numbers}
    values = [match.group("number") for match in _PLACEHOLDER_RE.finditer(html)]

    if any(value not in by_value for value in values):
        raise AIAnswerError(
            gettext("The AI provider added an item that is not part of the article. Nothing was changed."),
        )

    appearing = [by_value[value] for value in values]
    found = Counter(appearing)

    missing = [number for number in numbers if found[number] == 0]
    if missing:
        raise AIAnswerError(
            gettext(
                "The AI provider left out {count} of the images, videos or embeds of the article. "
                "Nothing was changed."
            ).format(count=len(missing)),
        )

    repeated = [number for number, count in found.items() if count > 1]
    if repeated:
        raise AIAnswerError(
            gettext(
                "The AI provider repeated {count} of the images, videos or embeds of the article. "
                "Nothing was changed."
            ).format(count=len(repeated)),
        )

    if appearing != list(numbers):
        raise AIAnswerError(
            gettext(
                "The AI provider changed the order of the images, videos or embeds of the article. "
                "Nothing was changed."
            ),
        )

    texts = [_with_texts(block, captions.get(number), alts.get(number)) for number, block in zip(numbers, blocks)]

    return _PLACEHOLDER_RE.sub(lambda match: texts[by_value[match.group("number")] - first_number], html)


def _with_texts(block: ProtectedBlock, caption: str | None, alt: str | None) -> str:
    html = block.html
    parts = _BlockParts(html)
    edits: list[tuple[int, int, str]] = []

    if caption is not None:
        if parts.caption_span is None:
            raise ValueError("The block has no caption to write the caption in")

        edits.append((*parts.caption_span, escape(caption, quote=False)))

    if alt is not None:
        if parts.media is None or parts.alt is None:
            raise ValueError("The block has no alt attribute to write the alt text in")

        edits.append((parts.media.start, parts.media.end, parts.media.render(alt=alt)))

    # From the end, so the offsets of the edits still to make stay right
    for start, end, text in sorted(edits, reverse=True):
        html = html[:start] + text + html[end:]

    return html


def clean_html(html: str) -> str:
    """Reduce HTML to what the editor can read back, also dropping comments and unsafe links"""

    if not html.strip():
        return ""

    try:
        root = lxml_html.fragment_fromstring(html, create_parent="div")
    except (AssertionError, ValueError, etree.LxmlError) as error:
        # lxml asserts on a document with a head and no body, and refuses an encoding declaration
        raise UnreadableHTMLError() from error
    cleaner = clean.Cleaner(
        allow_tags=ALLOWED_TAGS,
        remove_unknown_tags=False,
        kill_tags=_KILLED_TAGS,
        safe_attrs_only=True,
        safe_attrs=_ALL_ALLOWED_ATTRS,
        add_nofollow=False,
    )
    cleaner(root)

    _narrow(root)

    return escape(root.text or "", quote=False) + "".join(
        etree.tostring(child, encoding="unicode", method="html") for child in root
    )


def _narrow(root: lxml_html.HtmlElement) -> None:
    """Narrow the attributes per tag, the cleaner allows the same ones on every tag"""

    for element in list(root.iterdescendants()):
        tag = element.tag
        allowed = _ALLOWED_ATTRS.get(tag, frozenset())

        for name in set(element.attrib) - allowed:
            del element.attrib[name]

        if tag == "div" and element.get("class") != MULTI_LINE_QUOTE_CLASS:
            element.drop_tag()
        elif tag == "span" and CUSTOM_EDITOR_TAG_ATTR not in element.attrib:
            element.drop_tag()
        elif tag == "hr" and PLACEHOLDER_ATTR not in element.attrib:
            element.drop_tree()
        elif tag == "p" and not element.text and len(element) == 0:
            element.drop_tree()


def render_fields(fields: Mapping[str, str]) -> str:
    """Build one tagged section per field"""

    return "\n".join(f'<field name="{name}">{_escape_field_tags(value)}</field>' for name, value in fields.items())


def _escape_field_tags(text: str) -> str:
    return _FIELD_TAG_RE.sub(r"&lt;\g<tag>", text)


def parse_fields(answer: str, expected: Collection[str]) -> dict[str, str]:
    """Read each expected section exactly once

    Sections are cut out before any HTML parsing, and text around them (a code fence, an intro) is
    ignored. A blank section is refused, as it would erase a field that had text.

    :raises AIAnswerError: If a section is missing, repeated, blank or unexpected, or a field tag is
        left outside or inside the sections
    """

    if not answer.strip():
        raise AIAnswerError(gettext("The AI provider answered with nothing."))

    fields: dict[str, str] = {}

    for match in _FIELD_SECTION_RE.finditer(answer):
        name = match.group("name")

        # A field tag inside a section is a section left open or one nested in another
        if name not in expected or name in fields or _STRAY_FIELD_TAG_RE.search(match.group("content")):
            raise AIAnswerError(gettext("The AI provider answered with a section that could not be read."))

        fields[name] = match.group("content").strip()

    if _STRAY_FIELD_TAG_RE.search(_FIELD_SECTION_RE.sub("", answer)):
        raise AIAnswerError(gettext("The AI provider answered with a section that could not be read."))

    for name in expected:
        if not fields.get(name):
            raise no_answer_error()

    return fields


def no_answer_error() -> AIAnswerError:
    """The field is not named, section names (``body_html.caption.0``) mean nothing to an editor"""

    return AIAnswerError(gettext("The AI provider left part of the article unanswered. Nothing was changed."))


def has_markup(text: str) -> bool:
    return _MARKUP_RE.search(text) is not None


def to_plain_text(text: str) -> str:
    """Drop any markup from a text meant to be plain, keeping the lines apart"""

    if not has_markup(text):
        return text

    # The <div> keeps a whole document a fragment: `get_text` drops the text directly inside <body>,
    # and lxml refuses a string that opens with an XML declaration naming an encoding.
    # Blocks and line breaks become a space, so the text on either side of them does not run together
    markup = "<div>" + _BARE_LESS_THAN_RE.sub("&lt;", text) + "</div>"

    return _LINE_BREAKS_RE.sub(" ", get_text(markup, content="html", lf_on_block=True)).strip()


def read_plain_text(text: str) -> str:
    """Plain text of an answer, with entities unescaped as the text is escaped again where it is written"""

    return to_plain_text(text) if has_markup(text) else unescape(text)
