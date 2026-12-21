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
from copy import deepcopy

from superdesk.ai.actions_service import AIActionsService
from superdesk.ai.article_html import render_fields
from superdesk.ai.field_actions import FieldsRequest
from superdesk.ai.prompts import FIELDS_CONTENT_REMINDER
from superdesk.tests import TestCase
from superdesk.tests.http_mocks import mock_http

from .actions_test import ITEM, ITEM_ID, USER_WITH_AI_PRIVILEGE
from .article_html_test import (
    ARTICLE_EMBED,
    AUDIO,
    BARE_SCRIPT,
    CUSTOM_BLOCK,
    EMBED_BLOCK,
    IMAGE,
    TABLE,
    VIDEO,
    every_block_body,
)
from .field_actions_test import CODE_EMBED
from .openai_compatible_test import BASE_URL, COMPLETIONS_URL, capture_requests
from .providers_test import ADMIN_USER, PROVIDER, StubUserAuth

REWRITE = {
    "name": "Rewrite",
    "action_type": "rewrite",
    "input_fields": ["headline", "body_html"],
    "output_field": "headline",
}

TRANSLATION = {**REWRITE, "name": "Translate", "action_type": "translation"}

LANGUAGES = {
    "_id": "languages",
    "display_name": "Languages",
    "type": "manageable",
    "items": [
        {"name": "English", "qcode": "en", "is_active": True},
        {"name": "Français", "qcode": "fr", "is_active": True},
        {"name": "Deutsch", "qcode": "de", "is_active": False},
    ],
}

MEDIA_BODY = f"<p>Intro</p>{IMAGE}{VIDEO}{CODE_EMBED}"


def completion(content: str, finish_reason: str = "stop") -> dict:
    return {
        "model": "gpt-4o-mini-2024-07-18",
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 80},
    }


def user_message(requests: list[dict]) -> str:
    return next(message["content"] for message in requests[0]["json"]["messages"] if message["role"] == "user")


def system_message(requests: list[dict]) -> str:
    return next(message["content"] for message in requests[0]["json"]["messages"] if message["role"] == "system")


class FieldRunTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._original_auth = self.async_app.auth
        self.async_app.auth = StubUserAuth(ADMIN_USER)
        self.addCleanup(self._restore_auth)
        self.http_mock = mock_http(self)

        response = await self.test_client.post("/api/ai_providers", json={**PROVIDER, "base_url": BASE_URL})
        self.assertEqual(response.status_code, 201, await response.get_data())
        self.provider_id = (await response.get_json())["_id"]

        await self.async_app.mongo.get_collection_async("archive").insert_one(dict(ITEM))
        await self.async_app.mongo.get_collection_async("vocabularies").insert_one(deepcopy(LANGUAGES))

    def _restore_auth(self):
        self.async_app.auth = self._original_auth

    async def _create_action(self, template=REWRITE, **updates):
        response = await self.test_client.post(
            "/api/ai_actions", json={**template, "provider": self.provider_id, **updates}
        )
        self.assertEqual(response.status_code, 201, await response.get_data())
        return await response.get_json()

    async def _run(self, action_id, **payload):
        return await self.test_client.post(f"/api/ai_actions/{action_id}/run", json={"item_id": ITEM_ID, **payload})

    async def _capture(self, content: str, finish_reason: str = "stop") -> list[dict]:
        return capture_requests(self.http_mock, COMPLETIONS_URL, "POST", payload=completion(content, finish_reason))

    async def _insert_item(self, **updates):
        await self.async_app.mongo.get_collection_async("archive").update_one({"_id": ITEM_ID}, {"$set": updates})

    async def _insert_profile(self, schema, profile_id="story"):
        await self.async_app.mongo.get_collection_async("content_types").insert_one(
            {"_id": profile_id, "label": profile_id, "schema": schema}
        )

    async def _stored_events(self):
        return await self.async_app.mongo.get_collection_async("ai_events").find({}).to_list(None)

    async def _run_ok(self, content: str, template=REWRITE, action_updates=None, **payload) -> dict:
        self.http_mock.post(COMPLETIONS_URL, payload=completion(content))
        action = await self._create_action(template, **(action_updates or {}))

        response = await self._run(action["_id"], **payload)

        self.assertEqual(response.status_code, 200, await response.get_data())
        return await response.get_json()

    async def _run_failing(self, content: str, status_code: int, finish_reason: str = "stop", **payload) -> dict:
        self.http_mock.post(COMPLETIONS_URL, payload=completion(content, finish_reason))
        action = await self._create_action()

        response = await self._run(action["_id"], **payload)

        self.assertEqual(response.status_code, status_code, await response.get_data())
        return await response.get_json()


class RunFieldActionTestCase(FieldRunTestCase):
    async def test_a_rewrite_answers_with_the_new_text_of_each_field(self):
        body = await self._run_ok(
            render_fields({"headline": "Council backs budget", "body_html": "<p>The council approved it.</p>"})
        )

        self.assertEqual(
            body["fields"],
            {
                "headline": {"text": "Council backs budget", "over_limit": False},
                "body_html": {"text": "<p>The council approved it.</p>", "over_limit": False},
            },
        )
        self.assertNotIn("associations", body)
        self.assertNotIn("suggestions", body)

    async def test_a_translation_answers_with_the_translated_text_of_each_field(self):
        body = await self._run_ok(
            render_fields({"headline": "Le conseil se reunit", "body_html": "<p>Le conseil s'est reuni.</p>"}),
            TRANSLATION,
            language="fr",
        )

        self.assertEqual(body["fields"]["headline"], {"text": "Le conseil se reunit", "over_limit": False})
        self.assertEqual(body["fields"]["body_html"]["text"], "<p>Le conseil s'est reuni.</p>")

    async def test_the_answer_names_the_provider_the_model_and_the_usage(self):
        body = await self._run_ok(render_fields({"headline": "A", "body_html": "<p>B</p>"}))

        self.assertEqual(body["provider"], self.provider_id)
        self.assertEqual(body["model"], "gpt-4o-mini-2024-07-18")
        self.assertEqual(body["usage"], {"input_tokens": 120, "output_tokens": 80})
        self.assertTrue(body["event_id"])

    async def test_all_the_fields_go_to_the_provider_in_one_request_as_tagged_sections(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"])

        self.assertEqual(len(requests), 1)
        self.assertEqual(
            user_message(requests),
            "<article>\n"
            '<field name="headline">Council meets</field>\n'
            '<field name="body_html"><p>The council met on Tuesday.</p><p>It voted on the budget.</p></field>\n'
            f"</article>\n\n{FIELDS_CONTENT_REMINDER}",
        )

    async def test_the_provider_is_not_asked_for_json(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"])

        self.assertNotIn("response_format", requests[0]["json"])
        self.assertNotIn("JSON", system_message(requests))
        self.assertNotIn("JSON", user_message(requests))
        self.assertNotIn("version", system_message(requests))

    async def test_the_answer_is_given_a_token_budget_from_the_size_of_the_text(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"])

        sent = FieldsRequest(
            {
                "headline": ITEM["headline"],
                "body_html": ITEM["body_html"],
            }
        )
        self.assertEqual(requests[0]["json"]["max_tokens"], sent.max_tokens)

    async def test_the_extra_instructions_of_the_action_are_sent_in_the_prompt_of_a_rewrite(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action(parameters={"extra_instructions": "Write like a tabloid"})

        await self._run(action["_id"])

        self.assertIn("Additional instructions:\nWrite like a tabloid", system_message(requests))

    async def test_a_rewrite_and_a_translation_are_created_with_a_single_answer(self):
        for template in (REWRITE, TRANSLATION):
            with self.subTest(action_type=template["action_type"]):
                created = await self._create_action(template, parameters={"suggestions_count": 5})

                action = await AIActionsService().find_by_id(created["_id"])
                self.assertEqual(action.parameters.suggestions_count, 1)

    async def test_the_event_of_a_run_holds_the_sizes_and_tokens_and_not_the_text(self):
        content = render_fields({"headline": "Council backs budget", "body_html": "<p>The council approved it.</p>"})
        body = await self._run_ok(content)

        events = await self._stored_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(str(event["_id"]), body["event_id"])
        self.assertEqual(event["action_type"], "rewrite")
        self.assertEqual(event["status"], "ok")
        self.assertEqual(event["output_chars"], len(content))
        self.assertEqual(event["input_tokens"], 120)
        self.assertEqual(event["output_tokens"], 80)
        self.assertEqual(event["suggestions"], [])
        self.assertEqual(event["language"], "en")

    async def test_the_input_size_of_the_event_counts_the_text_of_every_field_sent(self):
        await self._run_ok(render_fields({"headline": "A", "body_html": "<p>B</p>"}))

        event = (await self._stored_events())[0]
        self.assertEqual(event["input_chars"], len(ITEM["headline"]) + len(ITEM["body_html"]))

    async def test_the_event_of_a_translation_holds_the_language_it_was_made_into(self):
        await self._run_ok(render_fields({"headline": "A", "body_html": "<p>B</p>"}), TRANSLATION, language="fr")

        self.assertEqual((await self._stored_events())[0]["language"], "fr")


class RefreshFieldsTestCase(FieldRunTestCase):
    async def test_only_the_fields_asked_for_are_sent_and_answered(self):
        requests = await self._capture(render_fields({"headline": "New headline"}))
        action = await self._create_action()

        response = await self._run(action["_id"], refresh_fields=["headline"])

        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual(
            (await response.get_json())["fields"], {"headline": {"text": "New headline", "over_limit": False}}
        )
        self.assertEqual(user_message(requests).count("<field "), 1)
        self.assertNotIn("body_html", user_message(requests))

    async def test_the_fields_are_sent_in_the_order_the_action_lists_them(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"], refresh_fields=["body_html", "headline"])

        message = user_message(requests)
        self.assertLess(message.index('name="headline"'), message.index('name="body_html"'))

    async def test_a_field_the_action_does_not_read_is_rejected_before_the_provider_is_called(self):
        requests = await self._capture(render_fields({"headline": "A"}))
        action = await self._create_action()

        response = await self._run(action["_id"], refresh_fields=["headline", "abstract"])

        self.assertEqual(response.status_code, 400)
        self.assertIn("abstract", (await response.get_json())["_message"])
        self.assertEqual(requests, [])
        self.assertEqual(await self._stored_events(), [])

    async def test_a_suggestion_cannot_be_run_for_some_of_its_fields(self):
        requests = await self._capture(render_fields({"headline": "A"}))
        action = await self._create_action(
            {**REWRITE, "name": "Headlines", "action_type": "suggestion"}, input_fields=["headline", "body_html"]
        )

        response = await self._run(action["_id"], refresh_fields=["headline"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(requests, [])

    async def test_an_empty_list_of_fields_is_rejected(self):
        action = await self._create_action()

        response = await self._run(action["_id"], refresh_fields=[])

        self.assertEqual(response.status_code, 400)
        self.assertIn("refresh_fields", (await response.get_json())["_issues"])

    async def test_a_field_with_no_text_is_not_sent_and_not_answered(self):
        await self._insert_item(abstract="")
        requests = await self._capture(render_fields({"headline": "New headline"}))
        action = await self._create_action(input_fields=["headline", "abstract"])

        response = await self._run(action["_id"])

        self.assertEqual(list((await response.get_json())["fields"]), ["headline"])
        self.assertNotIn("abstract", user_message(requests))

    async def test_fields_with_no_text_at_all_are_rejected(self):
        action = await self._create_action()

        response = await self._run(action["_id"], refresh_fields=["body_html"], fields={"body_html": "<p> </p>"})

        self.assertEqual(response.status_code, 400)


class LanguageTestCase(FieldRunTestCase):
    async def test_a_translation_needs_a_language(self):
        requests = await self._capture(render_fields({"headline": "A"}))
        action = await self._create_action(TRANSLATION)

        response = await self._run(action["_id"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(requests, [])

    async def test_a_translation_into_a_language_that_is_not_in_the_vocabulary_is_rejected(self):
        requests = await self._capture(render_fields({"headline": "A"}))
        action = await self._create_action(TRANSLATION)

        response = await self._run(action["_id"], language="xx")

        self.assertEqual(response.status_code, 400)
        self.assertIn("xx", (await response.get_json())["_message"])
        self.assertEqual(requests, [])

    async def test_a_translation_into_an_inactive_language_is_rejected(self):
        action = await self._create_action(TRANSLATION)

        response = await self._run(action["_id"], language="de")

        self.assertEqual(response.status_code, 400)

    async def test_a_translation_names_the_language_by_its_name_in_the_vocabulary(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action(TRANSLATION)

        await self._run(action["_id"], language="fr")

        prompt = system_message(requests)
        self.assertIn("Translate every field into Français.", prompt)
        self.assertNotIn("into fr", prompt)

    async def test_a_translation_may_be_into_the_language_of_the_item(self):
        action_content = render_fields({"headline": "Council meets", "body_html": "<p>B</p>"})
        body = await self._run_ok(action_content, TRANSLATION, language="en")

        self.assertEqual(body["fields"]["headline"]["text"], "Council meets")

    async def test_a_translation_does_not_name_the_language_of_the_item(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action(TRANSLATION)

        await self._run(action["_id"], language="fr")

        self.assertNotIn("English", system_message(requests))

    async def test_a_rewrite_is_written_in_the_language_of_the_item_when_none_is_given(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"])

        self.assertIn("Write the rewritten fields in en.", system_message(requests))

    async def test_the_language_of_the_payload_wins_for_a_rewrite(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"], language="fi")

        self.assertIn("Write the rewritten fields in fi.", system_message(requests))


class HtmlRunTestCase(FieldRunTestCase):
    async def test_every_kind_of_block_comes_back_in_the_text(self):
        body_html = every_block_body()
        await self._insert_item(body_html=body_html)
        await self._capture(render_fields(FieldsRequest({"body_html": body_html}).sections))
        action = await self._create_action(input_fields=["body_html"])

        response = await self._run(action["_id"])

        self.assertEqual(response.status_code, 200, await response.get_data())
        text = (await response.get_json())["fields"]["body_html"]["text"]
        for block in (IMAGE, VIDEO, AUDIO, EMBED_BLOCK, ARTICLE_EMBED, CUSTOM_BLOCK, BARE_SCRIPT):
            with self.subTest(block=block[:40]):
                self.assertEqual(text.count(block), 1)

    async def test_the_embed_code_is_not_sent_to_the_provider(self):
        body_html = every_block_body()
        await self._insert_item(body_html=body_html)
        sent = FieldsRequest({"body_html": body_html})
        requests = await self._capture(render_fields(sent.sections))
        action = await self._create_action(input_fields=["body_html"])

        await self._run(action["_id"])

        for code in ("EMBED START", "cdn.example.com", "platform.example.com", "<figure", "pull-quote"):
            with self.subTest(code=code):
                self.assertNotIn(code, user_message(requests))
        self.assertIn("Heading", user_message(requests))

    async def test_a_table_is_sent_as_text_to_work_on(self):
        await self._insert_item(body_html=f"<p>Intro</p>{TABLE}")
        requests = await self._capture(render_fields({"body_html": f"<p>Intro</p>{TABLE}"}))
        action = await self._create_action(input_fields=["body_html"])

        await self._run(action["_id"])

        self.assertIn("<td><p>Pineapple</p></td>", user_message(requests))

    async def test_a_block_the_provider_leaves_out_fails_the_run_and_says_why(self):
        await self._insert_item(body_html=f"<p>Text</p>{IMAGE}")
        action = await self._create_action(input_fields=["body_html"])
        self.http_mock.post(COMPLETIONS_URL, payload=completion(render_fields({"body_html": "<p>Texte</p>"})))

        response = await self._run(action["_id"])
        body = await response.get_json()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(body["error_kind"], "invalid_response")
        self.assertIn("left out", body["_message"])

    async def test_a_value_with_no_markup_is_sent_and_answered_as_plain_text(self):
        body = await self._run_ok(render_fields({"headline": "<b>Council</b> backs budget", "body_html": "<p>B</p>"}))

        self.assertEqual(body["fields"]["headline"]["text"], "Council backs budget")


class CaptionsRunTestCase(FieldRunTestCase):
    async def _translate_media(self, answer_updates: dict[str, str], language="fr"):
        await self._insert_item(body_html=MEDIA_BODY)
        sent = FieldsRequest({"body_html": MEDIA_BODY}, True)
        requests = await self._capture(render_fields({**sent.sections, **answer_updates}))
        action = await self._create_action(TRANSLATION, input_fields=["body_html"])

        response = await self._run(action["_id"], language=language)

        self.assertEqual(response.status_code, 200, await response.get_data())
        return requests, await response.get_json()

    async def test_the_captions_of_a_translation_are_sent_as_sections_of_their_own(self):
        requests, _ = await self._translate_media({})

        message = user_message(requests)
        for name in (
            "body_html.associations.editor_0.description_text",
            "body_html.associations.editor_0.alt_text",
            "body_html.associations.editor_1.description_text",
            "body_html.caption.2",
        ):
            with self.subTest(name=name):
                self.assertIn(f'<field name="{name}">', message)

    async def test_the_prompt_of_a_translation_asks_for_the_captions_to_be_translated(self):
        requests, _ = await self._translate_media({})

        self.assertIn("captions and descriptions of images", system_message(requests))

    async def test_the_translated_texts_of_the_media_are_returned_by_association(self):
        _, body = await self._translate_media(
            {
                "body_html.associations.editor_0.description_text": "Ananas et amis",
                "body_html.associations.editor_0.alt_text": "Un ananas",
                "body_html.associations.editor_1.description_text": "Soiree d'ouverture",
            }
        )

        self.assertEqual(
            body["associations"],
            {
                "editor_0": {"description_text": "Ananas et amis", "alt_text": "Un ananas"},
                "editor_1": {"description_text": "Soiree d'ouverture"},
            },
        )

    async def test_the_translated_texts_are_written_in_their_own_blocks_of_the_text(self):
        _, body = await self._translate_media(
            {
                "body_html.associations.editor_0.description_text": "Ananas et amis",
                "body_html.associations.editor_0.alt_text": "Un ananas",
                "body_html.associations.editor_1.description_text": "Soiree d'ouverture",
                "body_html.caption.2": "Regardez le match",
            }
        )

        image, video, embed = re.findall(
            r"<!-- EMBED START.*?<!-- EMBED END[^>]*-->", body["fields"]["body_html"]["text"], re.DOTALL
        )
        self.assertIn("<figcaption>Ananas et amis</figcaption>", image)
        self.assertIn('alt="Un ananas"', image)
        self.assertIn("<figcaption>Soiree d'ouverture</figcaption>", video)
        self.assertNotIn("Ananas", video)
        self.assertIn("<figcaption>Regardez le match</figcaption>", embed)
        self.assertNotIn("friends", image)

    async def test_a_translation_without_media_captions_has_no_associations_in_its_answer(self):
        body = await self._run_ok(render_fields({"headline": "A", "body_html": "<p>B</p>"}), TRANSLATION, language="fr")

        self.assertNotIn("associations", body)

    async def test_a_rewrite_leaves_the_captions_alone(self):
        await self._insert_item(body_html=MEDIA_BODY)
        sent = FieldsRequest({"body_html": MEDIA_BODY})
        requests = await self._capture(render_fields(sent.sections))
        action = await self._create_action(input_fields=["body_html"])

        response = await self._run(action["_id"])

        body = await response.get_json()
        self.assertNotIn("associations.", user_message(requests))
        self.assertNotIn("caption", user_message(requests))
        self.assertNotIn("associations", body)
        self.assertIn("<figcaption>Pineapple &amp; friends</figcaption>", body["fields"]["body_html"]["text"])

    async def test_a_caption_the_provider_does_not_answer_for_fails_the_run(self):
        await self._insert_item(body_html=MEDIA_BODY)
        self.http_mock.post(COMPLETIONS_URL, payload=completion(render_fields({"body_html": "<p>Intro</p>"})))
        action = await self._create_action(TRANSLATION, input_fields=["body_html"])

        response = await self._run(action["_id"], language="fr")

        self.assertEqual(response.status_code, 502)


class LimitsRunTestCase(FieldRunTestCase):
    async def test_each_field_is_flagged_against_its_own_limit_and_returned_whole(self):
        await self._insert_profile(
            {"headline": {"type": "string", "maxlength": 10}, "body_html": {"type": "string", "maxlength": 100}}
        )
        headline = "A headline longer than ten"

        body = await self._run_ok(render_fields({"headline": headline, "body_html": "<p>Short body</p>"}))

        self.assertEqual(body["fields"]["headline"], {"text": headline, "over_limit": True})
        self.assertEqual(body["fields"]["body_html"], {"text": "<p>Short body</p>", "over_limit": False})

    async def test_a_field_with_no_limit_is_never_flagged(self):
        await self._insert_profile({"body_html": {"type": "string", "maxlength": 100}})

        body = await self._run_ok(render_fields({"headline": "x" * 500, "body_html": "<p>B</p>"}))

        self.assertFalse(body["fields"]["headline"]["over_limit"])

    async def test_the_length_of_an_html_field_counts_its_text_and_not_its_tags(self):
        await self._insert_profile({"body_html": {"type": "string", "maxlength": 12}})

        body = await self._run_ok(
            render_fields({"headline": "A", "body_html": "<p><b>Twelve</b></p><p><i>chars</i></p>"})
        )

        self.assertEqual(body["fields"]["body_html"]["over_limit"], False)

    async def test_the_limit_of_the_action_overrides_the_limit_of_the_body_only(self):
        await self._insert_profile(
            {"headline": {"type": "string", "maxlength": 100}, "body_html": {"type": "string", "maxlength": 1000}}
        )

        body = await self._run_ok(
            render_fields(
                {"headline": "A headline of forty characters, more or", "body_html": "<p>" + "x" * 50 + "</p>"}
            ),
            action_updates={"parameters": {"max_characters": 30}},
        )

        self.assertFalse(body["fields"]["headline"]["over_limit"])
        self.assertTrue(body["fields"]["body_html"]["over_limit"])

    async def test_a_rewrite_is_asked_to_keep_each_field_under_its_limit(self):
        await self._insert_profile(
            {"headline": {"type": "string", "maxlength": 60}, "body_html": {"type": "string", "maxlength": 3000}}
        )
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action(parameters={"max_characters": 500})

        await self._run(action["_id"])

        self.assertIn("headline 60, body_html 500", system_message(requests))

    async def test_a_rewrite_with_no_limits_is_not_asked_for_a_length(self):
        requests = await self._capture(render_fields({"headline": "A", "body_html": "<p>B</p>"}))
        action = await self._create_action()

        await self._run(action["_id"])

        self.assertNotIn("characters", system_message(requests))

    async def test_a_translation_is_not_asked_to_be_shorter_and_is_flagged_when_it_is_longer(self):
        await self._insert_profile({"headline": {"type": "string", "maxlength": 5}})
        requests = await self._capture(render_fields({"headline": "Le conseil se reunit", "body_html": "<p>B</p>"}))
        action = await self._create_action(TRANSLATION)

        response = await self._run(action["_id"], language="fr")

        self.assertNotIn("under", system_message(requests))
        self.assertEqual(
            (await response.get_json())["fields"]["headline"], {"text": "Le conseil se reunit", "over_limit": True}
        )


class BadAnswerTestCase(FieldRunTestCase):
    async def test_an_answer_cut_off_by_the_provider_fails_the_run_and_says_the_article_is_too_long(self):
        body = await self._run_failing(
            render_fields({"headline": "A", "body_html": "<p>B</p>"}), 502, finish_reason="length"
        )

        self.assertEqual(body["error_kind"], "invalid_response")
        self.assertIn("too long", body["_message"])
        self.assertNotIn("fields", body)

    async def test_an_answer_cut_off_in_the_middle_of_a_section_is_not_read_as_a_partial_answer(self):
        body = await self._run_failing('<field name="headline">A</field><field name="body_html"><p>Half', 502, "length")

        self.assertIn("too long", body["_message"])

    async def test_an_answer_the_html_parser_cannot_read_is_logged_as_an_invalid_response(self):
        unreadable = "<html><head><title>Un</title></head></html>"
        body = await self._run_failing(render_fields({"headline": "A", "body_html": unreadable}), 502)

        self.assertEqual(body["error_kind"], "invalid_response")
        self.assertEqual((await self._stored_events())[0]["error_kind"], "invalid_response")

    async def test_an_item_whose_html_cannot_be_read_is_rejected_before_the_provider_is_called(self):
        requests = await self._capture(render_fields({"headline": "A"}))
        action = await self._create_action()

        response = await self._run(
            action["_id"], fields={"headline": "A", "body_html": "<html><head><title>T</title></head></html>"}
        )

        self.assertEqual(response.status_code, 400, await response.get_data())
        self.assertEqual(requests, [])

    async def test_a_cut_off_run_is_logged_as_an_error_with_its_tokens(self):
        await self._run_failing(render_fields({"headline": "A", "body_html": "<p>B</p>"}), 502, "length")

        event = (await self._stored_events())[0]
        self.assertEqual(event["status"], "error")
        self.assertEqual(event["error_kind"], "invalid_response")
        self.assertEqual(event["output_tokens"], 80)

    async def test_a_section_missing_from_the_answer_fails_the_run(self):
        body = await self._run_failing(render_fields({"headline": "A"}), 502)

        self.assertEqual(body["error_kind"], "invalid_response")
        self.assertIn("left part of the article unanswered", body["_message"])

    async def test_a_section_that_was_not_asked_for_fails_the_run(self):
        body = await self._run_failing(render_fields({"headline": "A", "body_html": "<p>B</p>", "abstract": "C"}), 502)

        self.assertIn("could not be read", body["_message"])
        # A name the provider made up is never shown to the editor
        self.assertNotIn("abstract", body["_message"])

    async def test_an_answer_with_no_sections_fails_the_run(self):
        await self._run_failing("Here is the rewritten article.", 502)

    async def test_an_empty_answer_fails_the_run(self):
        await self._run_failing("  ", 502)

    async def test_a_failed_run_is_written_to_the_log_once(self):
        await self._run_failing(render_fields({"headline": "A"}), 502)

        events = await self._stored_events()
        self.assertEqual([event["status"] for event in events], ["error"])


class UserActionsTestCase(FieldRunTestCase):
    async def _available(self, user=None):
        if user:
            self.async_app.auth = StubUserAuth(user)

        response = await self.test_client.get(f"/api/ai_actions/available?item_id={ITEM_ID}")
        self.assertEqual(response.status_code, 200, await response.get_data())
        return {action["action_type"]: action for action in (await response.get_json())["_items"]}

    async def test_a_rewrite_can_be_applied_copied_and_made_into_an_article_an_update_or_a_duplicate(self):
        await self._create_action(REWRITE)

        available = await self._available()

        self.assertEqual(
            available["rewrite"]["user_actions"],
            ["apply", "copy", "create_article", "create_update", "create_duplicate"],
        )

    async def test_a_translation_can_be_applied_copied_and_made_into_an_article_but_not_an_update(self):
        await self._create_action(TRANSLATION)

        available = await self._available()

        self.assertEqual(available["translation"]["user_actions"], ["apply", "copy", "create_article"])

    async def test_the_two_types_are_listed_as_actions_with_one_answer(self):
        await self._create_action(REWRITE)
        await self._create_action(TRANSLATION)

        available = await self._available(USER_WITH_AI_PRIVILEGE)

        self.assertEqual(
            {name: action["suggestions_count"] for name, action in available.items()},
            {"rewrite": 1, "translation": 1},
        )

    async def test_the_options_of_the_form_say_both_types_write_their_input_fields(self):
        response = await self.test_client.get("/api/ai_actions/options")

        self.assertEqual(
            {
                option["action_type"]: option["writes_input_fields"]
                for option in (await response.get_json())["action_types"]
            },
            {"suggestion": False, "summary": False, "rewrite": True, "translation": True},
        )


class UnchangedTypesTestCase(FieldRunTestCase):
    async def test_a_suggestion_is_still_asked_for_as_json_with_no_token_limit(self):
        requests = await self._capture('{"suggestions": ["A"]}')
        action = await self._create_action(
            {"name": "Headlines", "action_type": "suggestion", "input_fields": ["body_html"]},
            output_field="headline",
        )

        await self._run(action["_id"])

        self.assertEqual(requests[0]["json"]["response_format"], {"type": "json_object"})
        self.assertNotIn("max_tokens", requests[0]["json"])

    async def test_a_summary_still_answers_with_suggestions(self):
        await self._capture('{"suggestions": ["A short summary"]}')
        action = await self._create_action(
            {"name": "Summary", "action_type": "summary", "input_fields": ["body_html"]},
            output_field="abstract",
        )

        response = await self._run(action["_id"])

        self.assertEqual((await response.get_json())["suggestions"], [{"text": "A short summary", "over_limit": False}])


class CaptionsFromTheHtmlRunTestCase(FieldRunTestCase):
    async def test_the_captions_are_read_from_the_html_sent_and_not_from_the_stored_associations(self):
        # The editor deleted the first image, so the second one is editor_0 in the text the client sends
        # while the saved item still numbers it editor_1
        stored = {"editor_0": {"description_text": "Caption A"}, "editor_1": {"description_text": "Caption B"}}
        unsaved = (
            '<p>x</p><!-- EMBED START Image {id: "editor_0"} --><figure><img src="b.jpg" alt="Alt B" />'
            '<figcaption>Caption B</figcaption></figure><!-- EMBED END Image {id: "editor_0"} -->'
        )
        await self._insert_item(associations=stored)
        requests = await self._capture(render_fields({"body_html": '<p>x</p><hr data-sd-block="0">'}))
        action = await self._create_action(TRANSLATION, input_fields=["body_html"])

        await self._run(action["_id"], language="fr", fields={"body_html": unsaved})

        message = user_message(requests)
        self.assertIn('<field name="body_html.associations.editor_0.description_text">Caption B</field>', message)
        self.assertIn('<field name="body_html.associations.editor_0.alt_text">Alt B</field>', message)
        self.assertNotIn("Caption A", message)

    async def test_a_body_with_only_an_image_and_its_alt_text_is_translated(self):
        image = (
            '<!-- EMBED START Image {id: "editor_0"} --><figure><img src="b.jpg" alt="A pineapple" /></figure>'
            '<!-- EMBED END Image {id: "editor_0"} -->'
        )
        await self._insert_item(body_html=image)
        sent = FieldsRequest({"body_html": image}, True)
        await self._capture(render_fields({**sent.sections, "body_html.associations.editor_0.alt_text": "Un ananas"}))
        action = await self._create_action(TRANSLATION, input_fields=["body_html"])

        response = await self._run(action["_id"], language="fr")

        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual((await response.get_json())["associations"], {"editor_0": {"alt_text": "Un ananas"}})

    async def test_the_description_of_a_code_embed_is_translated_in_the_run(self):
        await self._insert_item(body_html=f"<p>x</p>{EMBED_BLOCK}")
        sent = FieldsRequest({"body_html": f"<p>x</p>{EMBED_BLOCK}"}, True)
        await self._capture(render_fields({**sent.sections, "body_html.caption.0": "Regardez"}))
        action = await self._create_action(TRANSLATION, input_fields=["body_html"])

        response = await self._run(action["_id"], language="fr")

        text = (await response.get_json())["fields"]["body_html"]["text"]
        self.assertIn('<p class="embed-block__description">Regardez</p>', text)
