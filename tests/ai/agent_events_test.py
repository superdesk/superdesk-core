# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013 to present Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import importlib
import json
from unittest.mock import patch

from bson import ObjectId

from superdesk import get_resource_service
from superdesk.ai.agents import AGENT_HEADER, AIAgent, get_request_agent, parse_agent_header
from superdesk.ai.models import AIEventSource
from superdesk.ai.module import ai_events_config
from superdesk.audit.audit import AuditResource
from superdesk.flask import g
from superdesk.tests import TestCase
from superdesk.utc import utcnow

from .actions_test import ITEM_ID, SUGGESTIONS_CONTENT, USER_WITH_AI_PRIVILEGE, completion_payload
from .events_test import API_KEY, DESK_ID, AIRunLogTestCase
from .openai_compatible_test import COMPLETIONS_URL
from .providers_test import StubUserAuth

data_update = importlib.import_module("superdesk.data_updates.00036_20261216-140000_archive")
events_data_update = importlib.import_module("superdesk.data_updates.00037_20261216-180000_ai_events")

MCP = parse_agent_header(json.dumps({"agent": "superdesk-mcp", "tool": "create_article", "client": "Claude Desktop"}))

MCP_HEADER = {
    AGENT_HEADER: json.dumps(
        {"agent": "superdesk-mcp", "tool": "update_article", "client": "Claude Desktop", "model": "claude-x"}
    )
}


class ParseAgentHeaderTestCase(TestCase):
    def test_a_header_naming_the_agent_is_read(self):
        agent = parse_agent_header(MCP_HEADER[AGENT_HEADER])

        self.assertEqual(
            agent, AIAgent(agent="superdesk-mcp", tool="update_article", client="Claude Desktop", model="claude-x")
        )
        self.assertEqual(agent.source, AIEventSource.MCP)

    def test_an_agent_other_than_the_mcp_server_is_an_api_source(self):
        self.assertEqual(parse_agent_header('{"agent": "newsroom-bot"}').source, AIEventSource.API)

    def test_a_missing_or_unusable_header_is_ignored(self):
        for value in (None, "", "not json", "[1, 2]", '{"tool": "update_article"}', '{"agent": 12}', '{"agent": " "}'):
            with self.subTest(value=value):
                self.assertIsNone(parse_agent_header(value))

    def test_values_are_cut_and_cleaned(self):
        agent = parse_agent_header(json.dumps({"agent": "bot\n\x00", "client": "c" * 500, "model": 3}))

        self.assertEqual(agent.agent, "bot")
        self.assertEqual(len(agent.client), 200)
        self.assertIsNone(agent.model)

    async def test_the_agent_is_read_from_the_current_request(self):
        async with self.app.test_request_context("/api/archive", headers=MCP_HEADER):
            self.assertEqual(get_request_agent().tool, "update_article")

        async with self.app.test_request_context("/api/archive"):
            self.assertIsNone(get_request_agent())

    def test_outside_a_request_there_is_no_agent(self):
        self.assertIsNone(get_request_agent())

    async def test_a_delegated_mcp_token_makes_the_request_an_mcp_agents(self):
        async with self.app.test_request_context("/api/archive"):
            g.mcp = True
            agent = get_request_agent()

        self.assertEqual((agent.agent, agent.source, agent.tool), ("superdesk-mcp", AIEventSource.MCP, None))

    async def test_a_delegated_mcp_token_keeps_what_the_header_adds(self):
        header = {AGENT_HEADER: json.dumps({"agent": "newsroom-bot", "tool": "update_article"})}
        async with self.app.test_request_context("/api/archive", headers=header):
            g.mcp = True
            agent = get_request_agent()

        self.assertEqual((agent.agent, agent.tool, agent.source), ("newsroom-bot", "update_article", AIEventSource.MCP))


class AgentEditHistoryTestCase(TestCase):
    """An item change made while the agent header is on the request"""

    app_config = {"INSTALLED_APPS": ["apps.archive_history"]}

    ITEM = {
        "_id": "agent-item",
        "type": "text",
        "headline": "Old",
        "profile": "story",
        "language": "en",
        "task": {"desk": DESK_ID},
        "_current_version": 2,
    }

    async def _update_item(self, agent):
        with patch("apps.archive_history.service.get_request_agent", return_value=agent):
            await get_resource_service("archive_history").on_item_updated(
                {"headline": "New", "slugline": "new"}, dict(self.ITEM), "update"
            )

        histories = list(self.app.data.driver.db["archive_history"].find({}))
        events = await self.async_app.mongo.get_collection_async("ai_events").find({}).to_list(None)
        return histories, events

    async def test_an_agent_edit_is_logged_and_tagged_in_the_item_history(self):
        histories, events = await self._update_item(parse_agent_header(MCP_HEADER[AGENT_HEADER]))

        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["kind"], "agent_edit")
        self.assertEqual(event["item_type"], "archive")
        self.assertEqual(event["item_id"], "agent-item")
        self.assertEqual(event["operation"], "update")
        self.assertEqual(event["item_fields"], ["headline", "slugline"])
        self.assertEqual(event["agent"], "superdesk-mcp")
        self.assertEqual(event["tool"], "update_article")
        self.assertEqual(event["agent_model"], "claude-x")
        self.assertEqual(event["client"], "Claude Desktop")
        self.assertEqual(event["source"], "mcp")
        self.assertIsNone(event.get("outcome"))
        self.assertEqual(event["desk_id"], str(DESK_ID))
        self.assertEqual(event["content_profile"], "story")
        self.assertNotIn("New", json.dumps(event, default=str))

        self.assertEqual(len(histories), 1)
        self.assertEqual(histories[0]["operation"], "update")
        self.assertEqual(
            histories[0]["ai"],
            {
                "kind": "agent_edit",
                "event_id": str(event["_id"]),
                "source": "mcp",
                "agent": "superdesk-mcp",
                "tool": "update_article",
                "client": "Claude Desktop",
                "model": "claude-x",
            },
        )

    async def test_an_article_created_by_an_agent_names_its_fields_without_internal_ones(self):
        with patch("apps.archive_history.service.get_request_agent", return_value=MCP):
            await get_resource_service("archive_history").on_item_updated(
                {},
                {
                    **self.ITEM,
                    **{"state": "draft", "unique_id": 3, "flags": {}, "format": "HTML", "version_creator": "u1"},
                    **{"word_count": 3, "event_id": "e1", "schedule_settings": {}, "source": "Superdesk"},
                },
                "create",
            )

        [event] = await self.async_app.mongo.get_collection_async("ai_events").find({}).to_list(None)
        self.assertEqual(event["operation"], "create")
        self.assertEqual(event["item_fields"], ["headline", "language", "profile"])

    async def test_a_change_made_by_a_person_is_not_tagged(self):
        histories, events = await self._update_item(None)

        self.assertEqual(events, [])
        self.assertEqual(len(histories), 1)
        self.assertNotIn("ai", histories[0])

    async def test_a_failing_log_does_not_fail_the_change(self):
        with patch("superdesk.ai.events_service.AIEventsService.create", side_effect=RuntimeError("down")):
            histories, events = await self._update_item(parse_agent_header(MCP_HEADER[AGENT_HEADER]))

        self.assertEqual(events, [])
        self.assertEqual(histories[0]["ai"]["event_id"], None)


class ActionRunEventTestCase(AIRunLogTestCase):
    async def test_the_event_keeps_what_the_action_was_at_run_time(self):
        action = await self._create_action()
        payload = completion_payload(SUGGESTIONS_CONTENT)
        payload["choices"][0]["finish_reason"] = "stop"
        self.http_mock.post(COMPLETIONS_URL, payload=payload)

        response = await self._run(action["_id"])

        self.assertEqual(response.status_code, 200, await response.get_data())

        event = await self._single_event()
        self.assertEqual(event["kind"], "action_run")
        self.assertEqual(event["item_type"], "archive")
        self.assertEqual(event["action_name"], action["name"])
        self.assertEqual(
            {name: value for name, value in event["action_parameters"].items() if value is not None},
            action["parameters"],
        )
        self.assertEqual(event["item_fields"], [action["output_field"]])
        self.assertEqual(event["finish_reason"], "stop")
        self.assertIsNone(event.get("user_action"))

    async def test_a_run_made_through_the_mcp_server_names_it_and_its_client(self):
        action = await self._create_action()
        self.http_mock.post(COMPLETIONS_URL, payload=completion_payload(SUGGESTIONS_CONTENT))

        response = await self.test_client.post(
            f"/api/ai_actions/{action['_id']}/run",
            json={"item_id": ITEM_ID, "source": "mcp"},
            headers=MCP_HEADER,
        )

        self.assertEqual(response.status_code, 200, await response.get_data())
        event = await self._single_event()
        self.assertEqual(event["source"], "mcp")
        self.assertEqual(event["client"], "Claude Desktop")

    async def test_the_error_message_holds_neither_the_key_nor_the_text_of_the_item(self):
        action = await self._create_action()
        self.http_mock.post(COMPLETIONS_URL, status=401, payload={"error": {"message": "bad key sk-test"}})

        response = await self._run(action["_id"])

        self.assertEqual(response.status_code, 502)
        event = await self._single_event()
        self.assertEqual(event["error_kind"], "auth")
        self.assertNotIn(API_KEY, event["error_message"])
        self.assertNotIn("council", event["error_message"].lower())
        self.assertNotIn("sk-test", event["error_message"])

    async def test_a_failed_run_keeps_the_error_message(self):
        action = await self._create_action()
        self.http_mock.post(COMPLETIONS_URL, status=500)

        response = await self._run(action["_id"])

        self.assertEqual(response.status_code, 502)
        event = await self._single_event()
        self.assertEqual(event["status"], "error")
        self.assertTrue(event["error_message"])


class UserActionOutcomeTestCase(AIRunLogTestCase):
    """What the editor did with an answer, and the item history entry it leads to"""

    app_config = {"INSTALLED_APPS": ["apps.archive_history"]}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.action = await self._create_action()
        self.async_app.auth = StubUserAuth(USER_WITH_AI_PRIVILEGE)
        _, body = await self._run_action(action=self.action)
        self.event_id = body["event_id"]

    async def _patch(self, updates, headers=None):
        return await self.test_client.patch(f"/api/ai_events/{self.event_id}", json=updates, headers=headers)

    async def _ai_histories(self):
        return list(self.app.data.driver.db["archive_history"].find({"operation": "ai_action"}))

    async def test_apply_is_stored_as_an_accepted_answer_and_noted_in_the_item_history(self):
        response = await self._patch({"user_action": "apply", "applied_index": 1})

        self.assertEqual(response.status_code, 200, await response.get_data())
        event = await self._single_event()
        self.assertEqual(event["user_action"], "apply")
        self.assertEqual(event["outcome"], "accepted")
        self.assertEqual(event["applied_index"], 1)

        histories = await self._ai_histories()
        self.assertEqual(len(histories), 1)
        history = histories[0]
        self.assertEqual(history["item_id"], ITEM_ID)
        self.assertEqual(str(history["user_id"]), USER_WITH_AI_PRIVILEGE["_id"])
        self.assertEqual(history["ai"]["event_id"], self.event_id)
        self.assertEqual(history["ai"]["action_name"], self.action["name"])
        self.assertEqual(history["ai"]["user_action"], "apply")
        self.assertEqual(history["ai"]["outcome"], "accepted")
        self.assertEqual(history["ai"]["source"], "api")
        self.assertNotIn("Council", json.dumps(history, default=str))

    async def test_the_history_is_noted_once_however_often_the_outcome_is_reported(self):
        for updates in ({"outcome": "accepted", "applied_index": 0}, {"outcome": "edited"}, {"applied_index": 1}):
            response = await self._patch(updates)
            self.assertEqual(response.status_code, 200, await response.get_data())

        self.assertEqual(len(await self._ai_histories()), 1)

    async def test_a_copy_is_an_accepted_answer_that_adds_no_history(self):
        response = await self._patch({"user_action": "copy"})

        self.assertEqual(response.status_code, 200, await response.get_data())
        event = await self._single_event()
        self.assertEqual(event["user_action"], "copy")
        self.assertEqual(event["outcome"], "accepted")
        self.assertEqual(await self._ai_histories(), [])

    async def test_a_copy_cannot_go_with_an_outcome_saying_nothing_was_used(self):
        response = await self._patch({"user_action": "copy", "outcome": "discarded"})

        self.assertEqual(response.status_code, 400, await response.get_data())

    async def test_discarding_after_a_copy_clears_the_user_action(self):
        await self._patch({"user_action": "copy"})

        response = await self._patch({"outcome": "discarded"})

        self.assertEqual(response.status_code, 200, await response.get_data())
        event = await self._single_event()
        self.assertEqual(event["outcome"], "discarded")
        self.assertIsNone(event["user_action"])

    async def test_an_apply_sent_twice_is_noted_in_the_history_once(self):
        for _ in range(2):
            response = await self._patch({"user_action": "apply", "applied_index": 0})
            self.assertEqual(response.status_code, 200, await response.get_data())

        self.assertEqual(len(await self._ai_histories()), 1)

    async def test_a_user_action_the_action_type_does_not_offer_is_rejected(self):
        response = await self._patch({"user_action": "create_article"})

        self.assertEqual(response.status_code, 400, await response.get_data())
        self.assertIn("apply, copy", (await response.get_json())["_message"])

    async def test_apply_cannot_go_with_an_outcome_saying_nothing_was_used(self):
        response = await self._patch({"user_action": "apply", "outcome": "discarded"})

        self.assertEqual(response.status_code, 400, await response.get_data())

    async def test_discarding_after_apply_clears_the_user_action(self):
        await self._patch({"user_action": "apply", "applied_index": 0})

        response = await self._patch({"outcome": "discarded"})

        self.assertEqual(response.status_code, 200, await response.get_data())
        event = await self._single_event()
        self.assertEqual(event["outcome"], "discarded")
        self.assertIsNone(event["user_action"])
        self.assertIsNone(event["applied_index"])

    async def test_the_history_says_a_run_from_the_authoring_widget_came_from_the_ui(self):
        _, body = await self._run_action(action=self.action, source="authoring")
        self.event_id = body["event_id"]

        response = await self._patch({"user_action": "apply", "applied_index": 0})

        self.assertEqual(response.status_code, 200, await response.get_data())
        histories = await self._ai_histories()
        self.assertEqual([history["ai"]["source"] for history in histories], ["authoring"])

    async def test_a_report_through_an_agent_names_the_agent_in_the_history(self):
        response = await self._patch({"outcome": "accepted"}, headers=MCP_HEADER)

        self.assertEqual(response.status_code, 200, await response.get_data())
        history = (await self._ai_histories())[0]
        self.assertEqual(history["ai"]["agent"], "superdesk-mcp")
        self.assertEqual(history["ai"]["client"], "Claude Desktop")

    async def test_an_apply_after_a_copy_is_put_in_the_history(self):
        await self._patch({"user_action": "copy"})

        response = await self._patch({"user_action": "apply", "applied_index": 0})

        self.assertEqual(response.status_code, 200, await response.get_data())
        [history] = await self._ai_histories()
        self.assertEqual(history["ai"]["user_action"], "apply")

    async def test_an_outcome_reported_again_after_a_copy_keeps_it_a_copy(self):
        await self._patch({"user_action": "copy"})

        response = await self._patch({"outcome": "edited", "applied_index": 0})

        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual((await self._single_event())["user_action"], "copy")
        self.assertEqual(await self._ai_histories(), [])

    async def test_an_answer_used_by_copying_it_elsewhere_adds_no_history(self):
        response = await self._patch({"outcome": "accepted", "applied_index": 0, "user_action": "copy"})

        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual(await self._ai_histories(), [])

    async def test_a_report_with_nothing_in_it_is_rejected(self):
        response = await self._patch({})

        self.assertEqual(response.status_code, 400, await response.get_data())
        event = await self._single_event()
        self.assertEqual(event["outcome"], "pending")
        self.assertIsNone(event.get("outcome_at"))

    async def test_a_failed_run_has_no_outcome_to_report(self):
        await self.async_app.mongo.get_collection_async("ai_events").update_one(
            {"_id": ObjectId(self.event_id)}, {"$set": {"status": "error"}}
        )

        for updates in ({"outcome": "accepted"}, {"user_action": "apply"}):
            response = await self._patch(updates)

            self.assertEqual(response.status_code, 400, await response.get_data())
        self.assertEqual(await self._ai_histories(), [])

    async def test_an_agent_edit_has_no_outcome_to_report(self):
        await self.async_app.mongo.get_collection_async("ai_events").update_one(
            {"_id": ObjectId(self.event_id)}, {"$set": {"kind": "agent_edit"}}
        )

        response = await self._patch({"outcome": "accepted"})

        self.assertEqual(response.status_code, 400, await response.get_data())


class AuditTestCase(TestCase):
    async def test_ai_providers_and_events_are_not_copied_to_the_audit(self):
        audit = get_resource_service("audit")
        audited = self.app.data.driver.db["audit"]

        async with self.app.test_request_context("/api/ai_providers"):
            g.user = {"_id": ObjectId()}
            for resource in ("ai_providers", "ai_events", "ai_actions"):
                await audit.on_generic_inserted(resource, [{"_id": ObjectId(), "api_key": "sk-secret"}])

        self.assertEqual(sorted(doc["resource"] for doc in audited.find({})), ["ai_actions"])


class LegalArchiveHistoryTestCase(TestCase):
    app_config = {"INSTALLED_APPS": ["apps.legal_archive"]}

    async def test_the_ai_tag_is_kept_when_history_moves_to_the_legal_archive(self):
        service = get_resource_service("legal_archive_history")
        ai = {"kind": "agent_edit", "source": "mcp", "agent": "superdesk-mcp"}

        service.post([{"item_id": "a1", "operation": "update", "version": 1, "ai": ai}])

        [stored] = list(service.get(req=None, lookup={"item_id": "a1"}))
        self.assertEqual(stored["ai"], ai)


class AIEventsResourceTestCase(AIRunLogTestCase):
    def test_the_log_is_indexed_for_the_ways_it_is_filtered(self):
        names = {index.name for index in ai_events_config.mongo.indexes}

        self.assertLessEqual(
            {"item_type_1_item_id_1", "kind_1", "source_1", "status_1", "outcome_1", "desk_id_1_requested_at_-1"},
            names,
        )

    async def test_the_log_can_be_filtered_by_kind(self):
        await self._run_action()
        await self.async_app.mongo.get_collection_async("ai_events").insert_one(
            {"_id": ObjectId(), "kind": "agent_edit", "item_type": "archive", "item_id": "other",
             "requested_at": utcnow(), "status": "ok"}
        )  # fmt: skip

        response = await self.test_client.get('/api/ai_events?where={"kind": "agent_edit"}')

        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual([item["item_id"] for item in (await response.get_json())["_items"]], ["other"])


class RemoveProvenanceDataUpdateTestCase(TestCase):
    STAMPED = {
        "extra": {"ai_provenance": {"created": True}, "kept": "yes"},
        "subject": [{"scheme": "ai_provenance", "qcode": "ai"}, {"scheme": "topics", "qcode": "news"}],
    }

    def database(self, prefix):
        return self.app.data.driver.db if prefix is None else self.app.data.pymongo(prefix=prefix).db

    async def test_forwards_removes_the_stamp_and_the_tag_wherever_items_are_kept(self):
        for prefix, names in data_update.COLLECTIONS.items():
            for name in names:
                self.database(prefix)[name].insert_one({"_id": f"{name}-1", **self.STAMPED})
        db = self.app.data.driver.db
        db.archive_history.insert_one({"_id": "history-1", "item_id": "archive-1", "update": dict(self.STAMPED)})

        data_update.DataUpdate().forwards(db.archive, db)

        for prefix, names in data_update.COLLECTIONS.items():
            for name in names:
                with self.subTest(collection=name):
                    item = self.database(prefix)[name].find_one({"_id": f"{name}-1"})
                    self.assertEqual(item["extra"], {"kept": "yes"})
                    self.assertEqual(item["subject"], [{"scheme": "topics", "qcode": "news"}])
        history = db.archive_history.find_one({"_id": "history-1"})["update"]
        self.assertEqual(history["extra"], {"kept": "yes"})
        self.assertEqual(history["subject"], [{"scheme": "topics", "qcode": "news"}])


class AIEventsKindDataUpdateTestCase(TestCase):
    async def test_forwards_marks_older_entries_as_runs_on_articles(self):
        collection = self.async_app.mongo.get_collection_async("ai_events")
        await collection.insert_many(
            [
                {"_id": ObjectId(), "item_id": "old"},
                {"_id": ObjectId(), "item_id": "new", "kind": "agent_edit", "item_type": "event"},
            ]
        )

        await events_data_update.DataUpdate().forwards(collection, self.async_app.mongo.get_db_async("ai_events"))

        kinds = {doc["item_id"]: (doc["kind"], doc["item_type"]) async for doc in collection.find({})}
        self.assertEqual(kinds, {"old": ("action_run", "archive"), "new": ("agent_edit", "event")})
