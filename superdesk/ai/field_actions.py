"""The request of a rewrite or a translation, one tagged section per field, and how its answer is read

A translation also sends each caption as a section of its own:

* ``<field>.associations.<key>.description_text`` and ``.alt_text`` for an image or a video. They are read
  from the block, not from ``associations``, which lag behind unsaved edits. The editor numbers keys per
  field, so the field is part of the name. Only the body's are returned, for the client to patch
  ``associations``.
* ``<field>.caption.<n>`` for a block with no key, where ``n`` is its placeholder number.
"""

from dataclasses import dataclass, field
from typing import Mapping, NamedTuple

from quart_babel import gettext

from .article_html import (
    ProtectedBlock,
    UnreadableHTMLError,
    clean_html,
    has_markup,
    no_answer_error,
    parse_fields,
    protect_blocks,
    restore_blocks,
    read_plain_text,
)
from .errors import AIAnswerError

#: The field whose media keys are the item's ``associations``, and whose length ``max_characters`` limits
BODY_FIELD = "body_html"

#: Enough for a short but markup-heavy article (tables, quotes, embeds), which can take more than one
#: token per character. Only a ceiling: the model stops when it is done.
MIN_OUTPUT_TOKENS = 4096

#: A translation grows by up to a third, and a token is about four characters of English prose but as
#: little as one of other scripts or of markup
OUTPUT_TOKENS_PER_CHAR = 1

#: What most models can write in one answer. A longer article fails as cut off.
MAX_OUTPUT_TOKENS = 16384


class AnsweredField(NamedTuple):
    text: str

    #: Without markup and blocks, as a content profile ``maxlength`` counts it
    length: int


class FieldsAnswer(NamedTuple):
    fields: dict[str, AnsweredField]

    #: Translated ``description_text`` and ``alt_text`` by association key
    associations: dict[str, dict[str, str]]


def has_alt_text(value: str) -> bool:
    """Whether a media block of the field has an alt text, which a translation sends even with no other text"""

    if not has_markup(value):
        return False

    try:
        _, blocks = protect_blocks(value)
    except UnreadableHTMLError:
        # Kept, so the run refuses it as unreadable instead of as empty
        return True

    return any(block.association_key and block.alt and block.alt.strip() for block in blocks)


@dataclass
class _SentField:
    is_html: bool

    #: Whether the field has text besides its blocks, an answer that loses it all would erase it
    has_text: bool = True
    blocks: list[ProtectedBlock] = field(default_factory=list)

    first_number: int = 0

    #: Section names of the caption and alt text of each block, by placeholder number
    captions: dict[int, str] = field(default_factory=dict)
    alts: dict[int, str] = field(default_factory=dict)


class FieldsRequest:
    """The sections of one request, with what is needed to read the answer to it"""

    def __init__(self, values: Mapping[str, str], translate_captions: bool = False) -> None:
        self.sections: dict[str, str] = {}
        self._fields: dict[str, _SentField] = {}
        self._associations: dict[str, tuple[str, str]] = {}
        block_count = 0

        for name, value in values.items():
            if not has_markup(value):
                self.sections[name] = value.strip()
                self._fields[name] = _SentField(is_html=False)
                continue

            protected, blocks = protect_blocks(value, first_number=block_count)
            self.sections[name] = clean_html(protected)
            self._fields[name] = _SentField(
                is_html=True,
                has_text=bool(read_plain_text(self.sections[name]).strip()),
                blocks=blocks,
                first_number=block_count,
            )
            block_count += len(blocks)

            if translate_captions:
                self._add_captions(name)

    @property
    def input_chars(self) -> int:
        return sum(len(text) for text in self.sections.values())

    @property
    def max_tokens(self) -> int:
        return min(MAX_OUTPUT_TOKENS, MIN_OUTPUT_TOKENS + int(self.input_chars * OUTPUT_TOKENS_PER_CHAR))

    def _add_captions(self, field_name: str) -> None:
        sent = self._fields[field_name]

        for number, block in enumerate(sent.blocks, start=sent.first_number):
            key = block.association_key

            if block.caption:
                if key:
                    sent.captions[number] = self._add_media_section(field_name, key, "description_text", block.caption)
                else:
                    sent.captions[number] = f"{field_name}.caption.{number}"
                    self.sections[sent.captions[number]] = block.caption

            if key and block.alt and block.alt.strip():
                sent.alts[number] = self._add_media_section(field_name, key, "alt_text", block.alt.strip())

    def _add_media_section(self, field_name: str, key: str, attribute: str, text: str) -> str:
        name = f"{field_name}.associations.{key}.{attribute}"
        self.sections[name] = text

        # The item's keys are the body's, another field can reuse the same key
        if field_name == BODY_FIELD:
            self._associations[name] = (key, attribute)

        return name

    def read_answer(self, answer: str) -> FieldsAnswer:
        """:raises AIAnswerError: If a section or a block is missing, repeated, blank or unknown"""

        parsed = parse_fields(answer, self.sections)
        # Sections that are not fields are captions, always plain text
        plain = {name: read_plain_text(text) for name, text in parsed.items() if name not in self._fields}

        for name, text in plain.items():
            if not text.strip():
                raise no_answer_error()

        fields: dict[str, AnsweredField] = {}

        for name, sent in self._fields.items():
            if sent.is_html:
                try:
                    cleaned = clean_html(parsed[name])
                except UnreadableHTMLError:
                    raise AIAnswerError(gettext("The AI provider answered with HTML that could not be read."))

                text = read_plain_text(cleaned)
                if not cleaned.strip() or (sent.has_text and not text.strip()):
                    raise no_answer_error()

                captions = {number: plain[section] for number, section in sent.captions.items()}
                alts = {number: plain[section] for number, section in sent.alts.items()}
                restored = restore_blocks(cleaned, sent.blocks, captions, alts, sent.first_number)
                fields[name] = AnsweredField(restored, len(text))
            else:
                text = read_plain_text(parsed[name])
                if not text.strip():
                    raise no_answer_error()

                fields[name] = AnsweredField(text, len(text))

        associations: dict[str, dict[str, str]] = {}
        for section, (key, attribute) in self._associations.items():
            associations.setdefault(key, {})[attribute] = plain[section]

        return FieldsAnswer(fields, associations)
