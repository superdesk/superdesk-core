# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013 to present Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import re
from unittest import IsolatedAsyncioTestCase

from superdesk.ai.article_html import render_fields
from superdesk.ai.errors import AIAnswerError
from superdesk.ai.field_actions import FieldsRequest, has_alt_text

from .article_html_test import (
    ARTICLE_EMBED,
    AUDIO,
    BARE_SCRIPT,
    CUSTOM_BLOCK,
    EMBED_BLOCK,
    IMAGE,
    MULTI_LINE_QUOTE,
    TABLE,
    VIDEO,
    every_block_body,
    placeholder,
)

CODE_EMBED = (
    '<!-- EMBED START Embed {id: "editor_5"} --><figure><iframe src="//cdn.example.com/e"></iframe>'
    '<figcaption>Watch the match</figcaption></figure><!-- EMBED END Embed {id: "editor_5"} -->'
)


def echo(request: FieldsRequest, **replacements: str) -> str:
    """The answer of a provider that sends every section back, with the text of some of them changed"""

    return render_fields({name: replacements.get(name, text) for name, text in request.sections.items()})


class SectionsTestCase(IsolatedAsyncioTestCase):
    async def test_a_field_with_no_markup_is_sent_as_plain_text(self):
        request = FieldsRequest({"headline": "  Tom & Jerry: 3 < 5  "})

        self.assertEqual(request.sections, {"headline": "Tom & Jerry: 3 < 5"})

    async def test_a_field_with_markup_is_sent_without_its_blocks_or_unwanted_tags(self):
        request = FieldsRequest({"body_html": f'<p class="x">Before</p>{IMAGE}<p>After</p>'})

        self.assertEqual(request.sections, {"body_html": f"<p>Before</p>{placeholder(0)}<p>After</p>"})

    async def test_the_fields_are_sent_in_the_order_given(self):
        request = FieldsRequest({"headline": "A", "abstract": "<p>B</p>", "body_html": "<p>C</p>"})

        self.assertEqual(list(request.sections), ["headline", "abstract", "body_html"])

    async def test_the_input_size_counts_every_section_sent(self):
        request = FieldsRequest({"headline": "abcd", "body_html": "<p>efgh</p>"})

        self.assertEqual(request.input_chars, len("abcd") + len("<p>efgh</p>"))


class ReadAnswerTestCase(IsolatedAsyncioTestCase):
    async def test_every_kind_of_block_comes_back_where_it_was(self):
        request = FieldsRequest({"body_html": every_block_body()})

        answered = request.read_answer(echo(request)).fields["body_html"].text

        blocks = (IMAGE, VIDEO, AUDIO, EMBED_BLOCK, ARTICLE_EMBED, CUSTOM_BLOCK, BARE_SCRIPT)
        for block in blocks:
            with self.subTest(block=block[:40]):
                self.assertEqual(answered.count(block), 1)

        self.assertEqual([answered.index(block) for block in blocks], sorted(answered.index(b) for b in blocks))
        self.assertEqual(answered, every_block_body())

    async def test_a_table_and_a_multi_line_quote_are_translated_in_place(self):
        request = FieldsRequest({"body_html": f"<p>Intro</p>{TABLE}{MULTI_LINE_QUOTE}"})

        answered = (
            request.read_answer(echo(request, body_html=request.sections["body_html"].replace("Pineapple", "Ananas")))
            .fields["body_html"]
            .text
        )

        self.assertIn("<td><p>Ananas</p></td>", answered)
        self.assertIn('<div class="multi-line-quote"><p>First line</p><p>Second line</p></div>', answered)

    async def test_tags_the_editor_cannot_read_are_removed_from_an_html_answer(self):
        request = FieldsRequest({"body_html": "<p>Text</p>"})

        answered = (
            request.read_answer(
                echo(request, body_html='<p style="color: red">New <span>text</span><script>alert(1)</script></p>')
            )
            .fields["body_html"]
            .text
        )

        self.assertEqual(answered, "<p>New text</p>")

    async def test_markup_in_the_answer_to_a_plain_field_is_dropped(self):
        request = FieldsRequest({"headline": "Council meets"})

        answered = request.read_answer(echo(request, headline="<b>Council</b> votes")).fields["headline"]

        self.assertEqual(answered.text, "Council votes")

    async def test_the_translated_caption_of_an_embed_goes_to_its_block(self):
        request = FieldsRequest({"body_html": CODE_EMBED}, True)

        answer = request.read_answer(echo(request, **{"body_html.caption.0": "Regardez le match"}))

        self.assertIn("<figcaption>Regardez le match</figcaption>", answer.fields["body_html"].text)
        self.assertEqual(answer.associations, {})

    async def test_a_translated_caption_is_escaped_in_the_block(self):
        request = FieldsRequest({"body_html": CODE_EMBED}, True)

        answer = request.read_answer(echo(request, **{"body_html.caption.0": "Chiens <&> chats"}))

        self.assertIn("<figcaption>Chiens &lt;&amp;&gt; chats</figcaption>", answer.fields["body_html"].text)

    async def test_the_caption_of_a_block_is_left_alone_when_no_caption_was_sent(self):
        request = FieldsRequest({"body_html": f"{IMAGE}{CODE_EMBED}"})

        answered = request.read_answer(echo(request)).fields["body_html"].text

        self.assertIn("<figcaption>Pineapple &amp; friends</figcaption>", answered)
        self.assertIn("<figcaption>Watch the match</figcaption>", answered)

    async def test_the_length_of_an_html_field_counts_its_text_only(self):
        request = FieldsRequest({"body_html": f"<p>One</p>{IMAGE}<p>Two <b>three</b></p>"})

        answered = request.read_answer(echo(request)).fields["body_html"]

        self.assertEqual(answered.length, len("One Two three"))
        self.assertGreater(len(answered.text), answered.length)

    async def test_a_section_the_provider_left_out_is_an_error(self):
        request = FieldsRequest({"headline": "A", "body_html": "<p>B</p>"})

        with self.assertRaises(AIAnswerError) as context:
            request.read_answer(render_fields({"headline": "A"}))

        self.assertIn("left part of the article unanswered", context.exception.message)

    async def test_a_section_that_was_not_sent_is_an_error(self):
        request = FieldsRequest({"headline": "A"})

        with self.assertRaises(AIAnswerError):
            request.read_answer(render_fields({"headline": "A", "abstract": "B"}))

    async def test_a_caption_section_the_provider_left_out_is_an_error(self):
        request = FieldsRequest({"body_html": IMAGE}, True)
        sections = {name: text for name, text in request.sections.items() if not name.endswith("alt_text")}

        with self.assertRaises(AIAnswerError) as context:
            request.read_answer(render_fields(sections))

        self.assertIn("left part of the article unanswered", context.exception.message)
        self.assertNotIn("editor_0", context.exception.message)

    async def test_a_field_that_is_empty_once_cleaned_is_an_error(self):
        request = FieldsRequest({"body_html": "<p>Text</p>"})

        with self.assertRaises(AIAnswerError):
            request.read_answer(echo(request, body_html="<script>alert(1)</script>"))

    async def test_a_field_whose_text_the_answer_dropped_is_an_error_even_with_markup_left(self):
        request = FieldsRequest({"body_html": "<p>Text</p>"})

        with self.assertRaises(AIAnswerError):
            request.read_answer(echo(request, body_html="<p><br></p>"))

    async def test_a_field_with_only_a_block_can_be_answered_with_only_the_block(self):
        request = FieldsRequest({"body_html": IMAGE})

        answer = request.read_answer(echo(request))

        self.assertIn("Pineapple alt", answer.fields["body_html"].text)

    async def test_a_plain_field_that_is_empty_once_its_markup_is_dropped_is_an_error(self):
        request = FieldsRequest({"headline": "Council meets"})

        with self.assertRaises(AIAnswerError):
            request.read_answer(echo(request, headline="<b></b>"))

    async def test_a_caption_that_is_empty_once_its_markup_is_dropped_is_an_error(self):
        request = FieldsRequest({"body_html": CODE_EMBED}, True)

        with self.assertRaises(AIAnswerError):
            request.read_answer(echo(request, **{"body_html.caption.0": "<i></i>"}))

    async def test_a_caption_answered_with_only_a_space_entity_is_an_error(self):
        request = FieldsRequest({"body_html": CODE_EMBED}, True)

        with self.assertRaises(AIAnswerError):
            request.read_answer(echo(request, **{"body_html.caption.0": "&nbsp;"}))

    async def test_an_html_answer_the_parser_cannot_read_is_an_error(self):
        request = FieldsRequest({"body_html": "<p>Body</p>"})

        with self.assertRaises(AIAnswerError):
            request.read_answer(echo(request, body_html="<html><head><title>Un</title></head></html>"))

    async def test_a_block_the_provider_dropped_is_an_error(self):
        request = FieldsRequest({"body_html": f"<p>Text</p>{IMAGE}"})

        with self.assertRaises(AIAnswerError) as context:
            request.read_answer(echo(request, body_html="<p>Texte</p>"))

        self.assertIn("left out", context.exception.message)


def media_block(key: str, caption: str, alt: str, kind: str = "Image") -> str:
    tag = "img" if kind == "Image" else "video"
    return (
        f'<!-- EMBED START {kind} {{id: "{key}"}} -->\n<figure>\n    <{tag} src="http://x/{key}" alt="{alt}" />\n'
        f'    <figcaption>{caption}</figcaption>\n</figure>\n<!-- EMBED END {kind} {{id: "{key}"}} -->'
    )


def blocks_of(text: str) -> list[str]:
    return re.findall(r"<!-- EMBED START.*?<!-- EMBED END[^>]*-->", text, re.DOTALL)


class CaptionsFromTheBlockTestCase(IsolatedAsyncioTestCase):
    async def test_the_caption_and_alt_text_are_read_from_the_block_under_its_key(self):
        request = FieldsRequest({"body_html": f"<p>x</p>{media_block('editor_0', 'Pineapple', 'A pineapple')}"}, True)

        self.assertEqual(
            request.sections,
            {
                "body_html": f"<p>x</p>{placeholder(0)}",
                "body_html.associations.editor_0.description_text": "Pineapple",
                "body_html.associations.editor_0.alt_text": "A pineapple",
            },
        )

    async def test_each_translated_text_is_written_to_its_own_block_and_returned_under_its_key(self):
        body = f"<p>x</p>{media_block('editor_0', 'One', 'alt one')}<p>y</p>{media_block('editor_1', 'Two', 'alt two', 'Video')}"
        request = FieldsRequest({"body_html": body}, True)

        answer = request.read_answer(
            echo(
                request,
                **{
                    "body_html.associations.editor_0.description_text": "Un",
                    "body_html.associations.editor_0.alt_text": "alt un",
                    "body_html.associations.editor_1.description_text": "Deux",
                    "body_html.associations.editor_1.alt_text": "alt deux",
                },
            )
        )

        first, second = blocks_of(answer.fields["body_html"].text)
        self.assertIn("<figcaption>Un</figcaption>", first)
        self.assertIn('alt="alt un"', first)
        self.assertNotIn("Deux", first)
        self.assertIn("<figcaption>Deux</figcaption>", second)
        self.assertIn('alt="alt deux"', second)
        self.assertEqual(
            answer.associations,
            {
                "editor_0": {"description_text": "Un", "alt_text": "alt un"},
                "editor_1": {"description_text": "Deux", "alt_text": "alt deux"},
            },
        )

    async def test_a_media_block_with_no_alt_text_sends_only_its_caption(self):
        request = FieldsRequest({"body_html": media_block("editor_0", "One", "")}, True)

        self.assertEqual(list(request.sections), ["body_html", "body_html.associations.editor_0.description_text"])

    async def test_the_description_of_a_code_embed_is_sent_and_written_like_a_caption(self):
        request = FieldsRequest({"body_html": f"<p>x</p>{EMBED_BLOCK}"}, True)

        self.assertEqual(request.sections["body_html.caption.0"], "Watch this")
        answer = request.read_answer(echo(request, **{"body_html.caption.0": "Regardez"}))

        self.assertIn('<p class="embed-block__description">Regardez</p>', answer.fields["body_html"].text)
        self.assertEqual(answer.associations, {})

    async def test_nothing_is_sent_for_captions_unless_asked(self):
        request = FieldsRequest({"body_html": f"{media_block('editor_0', 'One', 'alt')}{EMBED_BLOCK}"})

        self.assertEqual(list(request.sections), ["body_html"])


class PlaceholderNumbersTestCase(IsolatedAsyncioTestCase):
    async def test_the_placeholders_are_numbered_across_the_fields(self):
        request = FieldsRequest({"abstract": f"<p>a</p>{EMBED_BLOCK}", "body_html": f"<p>b</p>{IMAGE}<p>c</p>{VIDEO}"})

        self.assertEqual(request.sections["abstract"], f"<p>a</p>{placeholder(0)}")
        self.assertEqual(request.sections["body_html"], f"<p>b</p>{placeholder(1)}<p>c</p>{placeholder(2)}")

    async def test_the_blocks_come_back_each_in_its_field_and_in_order(self):
        body = f"<p>b</p>{IMAGE}<p>c</p>{VIDEO}<p>d</p>"
        request = FieldsRequest({"abstract": f"<p>a</p>{EMBED_BLOCK}", "body_html": body})

        answer = request.read_answer(echo(request))

        self.assertEqual(answer.fields["abstract"].text, f"<p>a</p>{EMBED_BLOCK}")
        self.assertEqual(answer.fields["body_html"].text, body)

    async def test_a_block_of_one_field_answered_in_another_is_refused(self):
        request = FieldsRequest({"abstract": f"<p>a</p>{EMBED_BLOCK}", "body_html": f"<p>b</p>{IMAGE}"})

        with self.assertRaises(AIAnswerError):
            request.read_answer(
                render_fields({"abstract": f"<p>a</p>{placeholder(1)}", "body_html": f"<p>b</p>{placeholder(0)}"})
            )

    async def test_blocks_the_provider_put_in_another_order_are_refused(self):
        request = FieldsRequest({"body_html": f"<p>b</p>{IMAGE}<p>c</p>{VIDEO}"})

        with self.assertRaises(AIAnswerError) as context:
            request.read_answer(render_fields({"body_html": f"<p>b</p>{placeholder(1)}<p>c</p>{placeholder(0)}"}))

        self.assertIn("order", context.exception.message)

    async def test_a_placeholder_planted_in_a_field_is_not_taken_for_a_block(self):
        request = FieldsRequest({"body_html": f'<p>a</p><hr data-sd-block="0"><p>b</p>{IMAGE}'})

        self.assertEqual(request.sections["body_html"], f"<p>a</p><p>b</p>{placeholder(0)}")


class MaxTokensTestCase(IsolatedAsyncioTestCase):
    async def test_the_budget_is_the_floor_plus_half_a_token_for_each_character_sent(self):
        self.assertEqual(FieldsRequest({"headline": "Hi"}).max_tokens, 513)
        self.assertEqual(FieldsRequest({"headline": "x" * 4000}).max_tokens, 2512)

    async def test_the_budget_stops_at_the_cap(self):
        self.assertEqual(FieldsRequest({"headline": "x" * 40_000}).max_tokens, 16384)
        self.assertEqual(FieldsRequest({"headline": "x" * 1_000_000}).max_tokens, 16384)


class SameKeyInTwoFieldsTestCase(IsolatedAsyncioTestCase):
    def request(self) -> FieldsRequest:
        return FieldsRequest(
            {
                "body_html": f"<p>x</p>{media_block('editor_0', 'Body caption', 'body alt')}",
                "extra_html": f"<p>y</p>{media_block('editor_0', 'Extra caption', 'extra alt')}",
            },
            True,
        )

    async def test_the_caption_sections_are_named_after_their_field(self):
        sections = self.request().sections

        self.assertEqual(sections["body_html.associations.editor_0.description_text"], "Body caption")
        self.assertEqual(sections["body_html.associations.editor_0.alt_text"], "body alt")
        self.assertEqual(sections["extra_html.associations.editor_0.description_text"], "Extra caption")
        self.assertEqual(sections["extra_html.associations.editor_0.alt_text"], "extra alt")

    async def test_each_block_gets_its_own_translation_and_only_the_body_is_returned_as_associations(self):
        request = self.request()

        answer = request.read_answer(
            echo(
                request,
                **{
                    "body_html.associations.editor_0.description_text": "Legende corps",
                    "extra_html.associations.editor_0.description_text": "Legende extra",
                },
            )
        )

        self.assertIn("<figcaption>Legende corps</figcaption>", answer.fields["body_html"].text)
        self.assertNotIn("extra", answer.fields["body_html"].text.replace("http://x/", ""))
        self.assertIn("<figcaption>Legende extra</figcaption>", answer.fields["extra_html"].text)
        self.assertEqual(
            answer.associations, {"editor_0": {"description_text": "Legende corps", "alt_text": "body alt"}}
        )


class CaptionPriorityAndEntitiesTestCase(IsolatedAsyncioTestCase):
    async def test_the_description_of_a_code_embed_wins_over_a_figcaption_in_its_embed_code(self):
        block = (
            '<div class="embed-block"><figure><blockquote>q</blockquote><figcaption>Internal</figcaption></figure>'
            '<p class="embed-block__description">Description</p></div>'
        )
        request = FieldsRequest({"body_html": block}, True)

        self.assertEqual(request.sections["body_html.caption.0"], "Description")
        text = request.read_answer(echo(request, **{"body_html.caption.0": "Legende"})).fields["body_html"].text
        self.assertIn("<figcaption>Internal</figcaption>", text)
        self.assertIn('<p class="embed-block__description">Legende</p>', text)

    async def test_entities_in_a_caption_and_alt_answer_are_written_once_escaped(self):
        request = FieldsRequest({"body_html": media_block("editor_0", "Cap", "alt")}, True)

        answer = request.read_answer(
            echo(
                request,
                **{
                    "body_html.associations.editor_0.description_text": "Chiens &lt;&amp;&gt; chats",
                    "body_html.associations.editor_0.alt_text": "Un &quot;chien&quot;",
                },
            )
        )

        self.assertIn("<figcaption>Chiens &lt;&amp;&gt; chats</figcaption>", answer.fields["body_html"].text)
        self.assertIn('alt="Un &quot;chien&quot;"', answer.fields["body_html"].text)
        self.assertEqual(answer.associations["editor_0"]["description_text"], "Chiens <&> chats")

    async def test_entities_in_the_answer_to_a_plain_field_are_read_as_text(self):
        request = FieldsRequest({"headline": "Tom & Jerry"})

        answered = request.read_answer(echo(request, headline="Tom &amp; Jerry")).fields["headline"]

        self.assertEqual(answered.text, "Tom & Jerry")

    async def test_an_answer_with_markup_is_not_unescaped_twice(self):
        request = FieldsRequest({"headline": "A"})

        answered = request.read_answer(echo(request, headline="<b>Why &amp;lt; matters</b>")).fields["headline"]

        self.assertEqual(answered.text, "Why &lt; matters")


class AltTextTestCase(IsolatedAsyncioTestCase):
    async def test_a_media_block_with_an_alt_text_has_one(self):
        self.assertTrue(has_alt_text(media_block("editor_0", "", "A pineapple")))

    async def test_a_media_block_with_a_blank_alt_text_has_none(self):
        self.assertFalse(has_alt_text(media_block("editor_0", "Pineapple", " ")))

    async def test_plain_text_has_none(self):
        self.assertFalse(has_alt_text('alt="A pineapple"'))
