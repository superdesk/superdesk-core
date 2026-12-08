# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

from bson import ObjectId
from pytz import timezone
from datetime import timedelta, datetime
from copy import deepcopy
from unittest import mock
from superdesk.lifecycle_timing import to_epoch_ms

import superdesk
from superdesk.core import json
from superdesk.metadata.utils import generate_guid, GUID_TAG
import superdesk.signals as signals
from superdesk.errors import SuperdeskApiError
from superdesk.tests import TestCase, utils as test_utils, fixtures
from superdesk.utc import utcnow
from superdesk.metadata.item import CONTENT_STATE, PUBLISH_SCHEDULE, SCHEDULE_SETTINGS
from apps.archive.archive import update_image_caption, update_associations
from apps.archive.common import (
    validate_schedule,
    format_dateline_to_locmmmddsrc,
    convert_task_attributes_to_objectId,
    get_default_source,
    set_default_source,
    get_dateline_city,
    transtype_metadata,
)
from apps.publish.content import publish, common
from apps.search_providers import register_search_provider, registered_search_providers

from werkzeug.datastructures import ImmutableMultiDict
from eve.utils import ParsedRequest

NOW = utcnow()


class ArchiveTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        search_provider = {"_id": 1, "source": "ABC", "name": "ABC", "search_provider": "ABC"}
        await test_utils.post_items("search_providers", [search_provider])
        if not registered_search_providers.get("ABC"):
            register_search_provider("ABC", fetch_endpoint="ABC", label="ABC")

    def test_validate_schedule(self):
        validate_schedule(utcnow() + timedelta(hours=2))

    def test_validate_schedule_at_utc_zero_hours(self):
        validate_schedule((utcnow() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))

    def test_validate_schedule_date_with_datetime_as_string_raises_superdeskApiError(self):
        self.assertRaises(SuperdeskApiError, validate_schedule, "2015-04-27T10:53:48+00:00")

    def test_validate_schedule_date_with_datetime_in_past_raises_superdeskApiError(self):
        self.assertRaises(SuperdeskApiError, validate_schedule, utcnow() + timedelta(hours=-2))

    def _get_located_and_current_utc_ts(self):
        current_ts = utcnow()
        located = {
            "dateline": "city",
            "city_code": "Sydney",
            "state": "NSW",
            "city": "Sydney",
            "state_code": "NSW",
            "country_code": "AU",
            "tz": "Australia/Sydney",
            "country": "Australia",
        }

        current_timestamp = datetime.fromtimestamp(current_ts.timestamp(), tz=timezone(located["tz"]))
        if current_timestamp.month == 9:
            formatted_date = "Sept {}".format(current_timestamp.strftime("%-d"))
        elif 3 <= current_timestamp.month <= 7:
            formatted_date = current_timestamp.strftime("%B %-d")
        else:
            formatted_date = current_timestamp.strftime("%b %-d")

        return located, formatted_date, current_ts

    def test_format_dateline_to_format_when_only_city_is_present(self):
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()
        formatted_dateline = format_dateline_to_locmmmddsrc(located, current_ts)
        self.assertEqual(formatted_dateline, "SYDNEY, %s %s -" % (formatted_date, get_default_source()))

    def test_format_dateline_to_format_when_only_city_and_state_are_present(self):
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()

        located["dateline"] = "city,state"
        formatted_dateline = format_dateline_to_locmmmddsrc(located, current_ts)
        self.assertEqual(formatted_dateline, "SYDNEY, NSW, %s %s -" % (formatted_date, get_default_source()))

    def test_format_dateline_to_format_when_only_city_and_country_are_present(self):
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()

        located["dateline"] = "city,country"
        formatted_dateline = format_dateline_to_locmmmddsrc(located, current_ts)
        self.assertEqual(formatted_dateline, "SYDNEY, AU, %s %s -" % (formatted_date, get_default_source()))

    def test_format_dateline_to_format_when_city_state_and_country_are_present(self):
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()

        located["dateline"] = "city,state,country"
        formatted_dateline = format_dateline_to_locmmmddsrc(located, current_ts)
        self.assertEqual(formatted_dateline, "SYDNEY, NSW, AU, %s %s -" % (formatted_date, get_default_source()))

    def test_if_task_attributes_converted_to_objectid(self):
        doc = {
            "task": {
                "user": "562435231d41c835d7b5fb55",
                "desk": ObjectId("562435241d41c835d7b5fb5d"),
                "stage": "test",
                "last_authoring_desk": 3245,
                "last_production_desk": None,
            }
        }

        convert_task_attributes_to_objectId(doc)
        self.assertIsInstance(doc["task"]["user"], ObjectId)
        self.assertEqual(doc["task"]["desk"], ObjectId("562435241d41c835d7b5fb5d"))
        self.assertEqual(doc["task"]["stage"], "test")
        self.assertEqual(doc["task"]["last_authoring_desk"], 3245)
        self.assertIsNone(doc["task"]["last_production_desk"])

    async def test_if_metadata_are_transtyped(self):
        """Check that date metadata in extra are transtyped correctly"""
        content_type = {
            "_id": "type_1",
            "label": "test_type",
            "editor": {"test_date_field": {"order": 1, "section": "header"}},
            "schema": {
                "test_date_field": {
                    "type": "date",
                    "required": False,
                    "enabled": True,
                    "nullable": True,
                }
            },
        }
        await test_utils.post_items("content_types", [content_type])
        doc = {
            "_id": "transtype_1",
            "profile": "type_1",
            "extra": {"test_date_field": "2019-11-06T00:00:00+0000"},
        }

        await transtype_metadata(doc)
        self.assertIsInstance(doc["extra"]["test_date_field"], datetime)

    async def test_if_no_source_defined_on_desk(self):
        desk = {"name": "sports"}
        await test_utils.post_items("desks", [desk])
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()
        doc = {
            "_id": "123",
            "task": {"desk": desk["_id"], "stage": desk["working_stage"]},
            "dateline": {"located": located, "date": current_ts},
        }

        await set_default_source(doc)
        self.assertEqual(doc["source"], get_default_source())
        self.assertEqual(doc["dateline"]["source"], get_default_source())
        self.assertEqual(doc["dateline"]["text"], "SYDNEY, %s %s -" % (formatted_date, get_default_source()))

    async def test_if_source_defined_on_desk(self):
        source = "FOO"
        desk = {"name": "sports", "source": source}
        await test_utils.post_items("desks", [desk])
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()
        doc = {
            "_id": "123",
            "task": {"desk": desk["_id"], "stage": desk["working_stage"]},
            "dateline": {"located": located, "date": current_ts},
        }

        await set_default_source(doc)
        self.assertEqual(doc["source"], source)
        self.assertEqual(doc["dateline"]["source"], source)
        self.assertEqual(doc["dateline"]["text"], "SYDNEY, %s %s -" % (formatted_date, source))

    async def test_if_ingest_provider_source_is_preserved(self):
        desk = {"name": "sports", "source": "FOO"}
        await test_utils.post_items("desks", [desk])
        ingest_provider = {"_id": 1, "source": "ABC"}
        await test_utils.post_items("ingest_providers", [ingest_provider])
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()
        doc = {
            "_id": "123",
            "task": {"desk": desk["_id"], "stage": desk["working_stage"]},
            "dateline": {"located": located, "date": current_ts},
            "ingest_provider": 1,
        }

        await set_default_source(doc)
        self.assertEqual(doc["source"], "ABC")
        self.assertEqual(doc["dateline"]["source"], "ABC")
        self.assertEqual(doc["dateline"]["text"], "SYDNEY, %s %s -" % (formatted_date, "ABC"))

    async def test_if_ingest_provider_source_is_not_preserved_for_default_ingest(self):
        desk = {"name": "sports", "source": "FOO"}
        await test_utils.post_items("desks", [desk])
        ingest_provider = {"_id": 1, "source": "AAP"}
        await test_utils.post_items("ingest_providers", [ingest_provider])
        located, formatted_date, current_ts = self._get_located_and_current_utc_ts()
        doc = {
            "_id": "123",
            "task": {"desk": desk["_id"], "stage": desk["working_stage"]},
            "dateline": {"located": located, "date": current_ts},
            "ingest_provider": 1,
        }

        await set_default_source(doc)
        self.assertEqual(doc["source"], "FOO")
        self.assertEqual(doc["dateline"]["source"], "FOO")
        self.assertEqual(doc["dateline"]["text"], "SYDNEY, %s %s -" % (formatted_date, "FOO"))

    async def test_if_search_provider_source_is_preserved(self):
        desk = {"name": "sports", "source": "FOO"}
        await test_utils.post_items("desks", [desk])
        doc = {
            "_id": "123",
            "task": {"desk": desk["_id"], "stage": desk["working_stage"]},
            "type": "picture",
            "ingest_provider": 1,
        }

        await set_default_source(doc)
        self.assertEqual(doc["source"], "ABC")

    async def test_if_item_has_source_then_search_provider_source_is_not_used(self):
        desk = {"name": "sports", "source": "FOO"}
        await test_utils.post_items("desks", [desk])
        doc = {
            "_id": "123",
            "task": {"desk": desk["_id"], "stage": desk["working_stage"]},
            "type": "picture",
            "ingest_provider": 1,
            "source": "bar",
        }

        await set_default_source(doc)
        self.assertEqual(doc["source"], "bar")

    def test_if_image_caption_is_updated(self):
        body = """
        "body_html" : "<p>test 33</p>\n<!-- EMBED START Image {id: \"embedded9127149191\"} -->\n
        <figure><img src=\"http://localhost:5000/api/upload/58ff025eb611402decdb82e1/raw?_schema=http\" alt=\"aa\" />
        <figcaption>[--description--]</figcaption></figure>\n
        <!-- EMBED END Image {id: \"embedded9127149191\"} -->\n<p>faffaf</p>
        """
        changed_body = """
        "body_html" : "<p>test 33</p>\n<!-- EMBED START Image {id: \"embedded9127149191\"} -->\n
        <figure><img src=\"http://localhost:5000/api/upload/58ff025eb611402decdb82e1/raw?_schema=http\" alt=\"aa\" />
        <figcaption>new caption</figcaption></figure>\n
        <!-- EMBED END Image {id: \"embedded9127149191\"} -->\n<p>faffaf</p>
        """
        body = update_image_caption(body, "embedded9127149191", "new caption")
        self.assertEqual(body, changed_body)

    def test_update_associations(self):
        doc = {
            "fields_meta": {
                "body_html": {
                    "draftjsState": [
                        {
                            "entityMap": {
                                "1": {
                                    "mutability": "MUTABLE",
                                    "type": "MEDIA",
                                    "data": {"media": {"guid": "guid1", "type": "picture", "alt_text": "media 1"}},
                                },
                                "0": {
                                    "mutability": "MUTABLE",
                                    "type": "MEDIA",
                                    "data": {"media": {"guid": "guid0", "type": "picture", "alt_text": "media 0"}},
                                },
                                "2": {
                                    "mutability": "MUTABLE",
                                    "type": "MEDIA",
                                    "data": {"media": {"guid": "guid2", "type": "picture", "alt_text": "media 2"}},
                                },
                            }
                        }
                    ]
                }
            },
            "associations": {
                "editor_1": {"guid": "guid10", "type": "picture10", "alt_text": "media 10"},
                "editor_7": {"guid": "guid7", "type": "picture7", "alt_text": "media 7"},
                "featuremedia": {"guid": "guid11", "type": "picture11"},
            },
        }

        update_associations(doc)

        self.assertEqual(len(doc["associations"]), 5)
        self.assertEqual(doc["associations"]["editor_0"], {"guid": "guid0", "type": "picture", "alt_text": "media 0"})
        self.assertEqual(doc["associations"]["editor_1"], {"guid": "guid1", "type": "picture", "alt_text": "media 1"})
        self.assertEqual(doc["associations"]["editor_2"], {"guid": "guid2", "type": "picture", "alt_text": "media 2"})
        self.assertEqual(doc["associations"]["editor_7"], None)
        self.assertEqual(doc["associations"]["featuremedia"], {"guid": "guid11", "type": "picture11"})

    def test_get_dateline_city_None(self):
        self.assertEqual(get_dateline_city(None), "")

    def test_get_dateline_city_located_as_none(self):
        self.assertEqual(get_dateline_city({"located": None}), "")

    def test_get_dateline_city_located_as_none_text_as_none(self):
        self.assertEqual(get_dateline_city({"located": None, "text": None}), "")

    def test_get_dateline_city_from_text(self):
        self.assertEqual(get_dateline_city({"located": None, "text": "Sydney, 9 July AAP"}), "Sydney")

    def test_get_dateline_city_from_located(self):
        self.assertEqual(
            get_dateline_city({"located": {"city": "Melbourne"}, "text": "Sydney, 9 July AAP"}), "Melbourne"
        )

    def test_get_dateline_city_from_text_no_city(self):
        self.assertEqual(get_dateline_city({"located": {"city": None}, "text": "Sydney, 9 July AAP"}), "Sydney")

    def test_get_dateline_city_from_located_with_country(self):
        self.assertEqual(get_dateline_city({"located": {"country": "Canada"}, "text": "Sydney, 9 July AAP"}), "Sydney")

    def test_get_dateline_city_from_text_with_city_state(self):
        self.assertEqual(get_dateline_city({"located": None, "text": "City, State, 9 July AAP"}), "City, State")

    async def test_firstpublished(self):
        """Check that "firstpublihed" field is set correctly

        the test create a story, check firstpublished field, then correct it
        and check again that correction is done and firstpublished has not changed
        """

        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        correct_service = superdesk.get_resource_service("archive_correct")
        publish_service = superdesk.get_resource_service("archive_publish")
        item = {
            "_id": "foo",
            "guid": "foo",
            "unique_name": "foo",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "rewrite_of": "bar",
            "headline": "foo",
        }
        await archive_service.create_async([item])
        with mock.patch.object(publish, "utcnow", lambda **kwargs: NOW):
            await publish_service.patch_async("foo", {"body_html": "original"})
        created = await publish_service.find_one_async(None, _id="foo")
        self.assertEqual(NOW, created["firstpublished"])
        await correct_service.patch_async("foo", {"body_html": "corrected"})
        # we try to update to check that "firstpublished" is not modified
        # note that utcnow MUST NOT be mocked here, else the test would be pointless
        corrected = await publish_service.find_one_async(None, _id="foo")
        self.assertEqual("corrected", corrected["body_html"])
        self.assertEqual(NOW, corrected["firstpublished"])

    async def test_manual_lifecycle_starts_on_first_publish(self):
        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")
        item = {
            "_id": "foo-manual",
            "guid": "foo-manual",
            "unique_name": "foo-manual",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "headline": "foo-manual",
        }

        await archive_service.create_async([item])

        first_publish_at = utcnow() + timedelta(seconds=30)
        with mock.patch.object(publish, "utcnow", lambda **kwargs: first_publish_at):
            await publish_service.patch_async("foo-manual", {"body_html": "manual"})

        published = self.app.data.find_one("archive", req=None, _id="foo-manual")
        self.assertEqual(first_publish_at, published["firstpublished"])
        self.assertEqual(first_publish_at, published["lifecycle_timing"]["first_published_at"])
        self.assertEqual(first_publish_at, published["lifecycle_timing"]["lifecycle_started_at"])
        self.assertEqual(to_epoch_ms(first_publish_at), published["lifecycle_timing"]["first_published_ms"])
        self.assertEqual(to_epoch_ms(first_publish_at), published["lifecycle_timing"]["lifecycle_started_ms"])
        self.assertEqual(0, published["lifecycle_timing"]["lifecycle_to_first_publish_ms"])

    async def test_manual_lifecycle_ignores_creation_time_on_first_publish(self):
        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")
        created_at = utcnow() - timedelta(hours=1)
        item = {
            "_id": "foo-manual-created",
            "guid": "foo-manual-created",
            "unique_name": "foo-manual-created",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "headline": "foo-manual-created",
            "lifecycle_timing": {
                "lifecycle_started_at": created_at,
                "lifecycle_started_ms": to_epoch_ms(created_at),
            },
        }

        await archive_service.create_async([item])

        first_publish_at = utcnow() + timedelta(seconds=30)
        with mock.patch.object(publish, "utcnow", lambda **kwargs: first_publish_at):
            await publish_service.patch_async("foo-manual-created", {"body_html": "manual"})

        published = self.app.data.find_one("archive", req=None, _id="foo-manual-created")
        lifecycle_timing = published["lifecycle_timing"]
        self.assertEqual(first_publish_at, lifecycle_timing["lifecycle_started_at"])
        self.assertEqual(to_epoch_ms(first_publish_at), lifecycle_timing["lifecycle_started_ms"])
        self.assertEqual(0, lifecycle_timing["lifecycle_to_first_publish_ms"])

    async def test_scheduled_manual_lifecycle_starts_at_schedule_time(self):
        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")
        created_at = utcnow() - timedelta(hours=1)
        item = {
            "_id": "foo-manual-scheduled",
            "guid": "foo-manual-scheduled",
            "unique_name": "foo-manual-scheduled",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "headline": "foo-manual-scheduled",
            "lifecycle_timing": {
                "lifecycle_started_at": created_at,
                "lifecycle_started_ms": to_epoch_ms(created_at),
            },
        }
        await archive_service.create_async([item])

        schedule_at = utcnow() + timedelta(hours=2)
        updates = {
            PUBLISH_SCHEDULE: schedule_at,
            SCHEDULE_SETTINGS: {"utc_publish_schedule": schedule_at},
        }
        await publish_service.patch_async("foo-manual-scheduled", updates)

        published = self.app.data.find_one("archive", req=None, _id="foo-manual-scheduled")
        lifecycle_timing = published["lifecycle_timing"]
        self.assertEqual(schedule_at, published["firstpublished"])
        self.assertEqual(schedule_at, lifecycle_timing["first_published_at"])
        self.assertEqual(schedule_at, lifecycle_timing["lifecycle_started_at"])
        self.assertEqual(to_epoch_ms(schedule_at), lifecycle_timing["lifecycle_started_ms"])
        self.assertEqual(0, lifecycle_timing["lifecycle_to_first_publish_ms"])

    async def test_correction_resets_lifecycle_started_at_to_action_time(self):
        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")
        correct_service = superdesk.get_resource_service("archive_correct")
        item = {
            "_id": "foo-correct",
            "guid": "foo-correct",
            "unique_name": "foo-correct",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "headline": "foo-correct",
        }

        await archive_service.create_async([item])

        first_publish_at = utcnow() + timedelta(seconds=30)
        with mock.patch.object(publish, "utcnow", lambda **kwargs: first_publish_at):
            await publish_service.patch_async("foo-correct", {"body_html": "original"})

        published = self.app.data.find_one("archive", req=None, _id="foo-correct")
        self.assertEqual(first_publish_at, published["lifecycle_timing"]["lifecycle_started_at"])

        correction_at = first_publish_at + timedelta(hours=5)
        with mock.patch.object(common, "utcnow", lambda **kwargs: correction_at):
            await correct_service.patch_async("foo-correct", {"body_html": "corrected"})

        corrected = self.app.data.find_one("archive", req=None, _id="foo-correct")
        # firstpublished must be untouched, but lifecycle timing restarts for this correction
        self.assertEqual(first_publish_at, corrected["firstpublished"])
        self.assertEqual(correction_at, corrected["lifecycle_timing"]["lifecycle_started_at"])
        self.assertEqual(to_epoch_ms(correction_at), corrected["lifecycle_timing"]["lifecycle_started_ms"])
        self.assertNotEqual(first_publish_at, corrected["lifecycle_timing"]["lifecycle_started_at"])

    async def test_first_publish_preserves_existing_lifecycle_timing_fields(self):
        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")

        lifecycle_started_at = utcnow()
        ingest_finished_at = lifecycle_started_at + timedelta(seconds=2)
        item = {
            "_id": "foo-ingest",
            "guid": "foo-ingest",
            "unique_name": "foo-ingest",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "headline": "foo-ingest",
            "lifecycle_timing": {
                "lifecycle_started_at": lifecycle_started_at,
                "ingest_finished_at": ingest_finished_at,
                "ingest_processing_ms": 2000,
            },
        }

        await archive_service.create_async([item])

        first_publish_at = ingest_finished_at + timedelta(seconds=3)
        with mock.patch.object(publish, "utcnow", lambda **kwargs: first_publish_at):
            await publish_service.patch_async("foo-ingest", {"body_html": "auto"})

        published = self.app.data.find_one("archive", req=None, _id="foo-ingest")
        self.assertEqual(first_publish_at, published["firstpublished"])

        lifecycle_timing = published["lifecycle_timing"]
        self.assertEqual(lifecycle_started_at, lifecycle_timing["lifecycle_started_at"])
        self.assertEqual(to_epoch_ms(lifecycle_started_at), lifecycle_timing["lifecycle_started_ms"])
        self.assertEqual(ingest_finished_at, lifecycle_timing["ingest_finished_at"])
        self.assertEqual(to_epoch_ms(first_publish_at), lifecycle_timing["first_published_ms"])
        self.assertEqual(2000, lifecycle_timing["ingest_processing_ms"])
        self.assertEqual(first_publish_at, lifecycle_timing["first_published_at"])
        self.assertEqual(5000, lifecycle_timing["lifecycle_to_first_publish_ms"])

    async def test_first_publish_populates_lifecycle_timing_for_explicit_firstpublished(self):
        await test_utils.post_items("products", fixtures.products.all_products())
        await test_utils.post_items("subscribers", [fixtures.subscribers.sub5_subscriber()])

        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")

        item = {
            "_id": "foo-explicit-firstpublished",
            "guid": "foo-explicit-firstpublished",
            "unique_name": "foo-explicit-firstpublished",
            "type": "text",
            "state": CONTENT_STATE.SUBMITTED,
            "_current_version": 1,
            "headline": "foo-explicit-firstpublished",
        }

        await archive_service.create_async([item])

        requested_first_publish_at = utcnow() + timedelta(seconds=30)
        stored_first_publish_at = (utcnow() + timedelta(seconds=10)).replace(microsecond=0)
        with mock.patch.object(publish, "utcnow", lambda **kwargs: stored_first_publish_at):
            await publish_service.patch_async(
                "foo-explicit-firstpublished",
                {"body_html": "manual", "firstpublished": requested_first_publish_at},
            )

        published = self.app.data.find_one("archive", req=None, _id="foo-explicit-firstpublished")
        first_publish_at = published["firstpublished"]
        self.assertEqual(stored_first_publish_at, first_publish_at)
        self.assertNotEqual(requested_first_publish_at, first_publish_at)

        lifecycle_timing = published["lifecycle_timing"]
        self.assertEqual(first_publish_at, lifecycle_timing["first_published_at"])
        self.assertEqual(first_publish_at, lifecycle_timing["lifecycle_started_at"])
        self.assertEqual(to_epoch_ms(first_publish_at), lifecycle_timing["first_published_ms"])
        self.assertEqual(to_epoch_ms(first_publish_at), lifecycle_timing["lifecycle_started_ms"])
        self.assertEqual(0, lifecycle_timing["lifecycle_to_first_publish_ms"])

    async def test_update_signals(self):
        def handler(sender, **kwargs):
            pass

        item_update_mock = mock.create_autospec(handler)
        item_updated_mock = mock.create_autospec(handler)

        signals.item_update.connect(item_update_mock)
        signals.item_updated.connect(item_updated_mock)

        archive_service = superdesk.get_resource_service("archive")
        item = {"_id": "foo"}
        ids = await archive_service.create_async([item])

        updates = {"foo": "bar"}
        await archive_service.update_async(ids[0], updates, item)

        updated = item.copy()
        updated.update(updates)
        item_update_mock.assert_called_once_with(archive_service, updates=updates, original=item)
        item_updated_mock.assert_called_once_with(archive_service, item=updated, original=item)

        signals.item_update.disconnect(item_update_mock)
        signals.item_updated.disconnect(item_updated_mock)

    async def test_duplicate_signals(self):
        def handler(sender, item, original, operation):
            pass

        duplicate_handler_mock = mock.create_autospec(handler)
        duplicated_handler_mock = mock.create_autospec(handler)

        signals.item_duplicate.connect(duplicate_handler_mock)
        signals.item_duplicated.connect(duplicated_handler_mock)

        archive_service = superdesk.get_resource_service("archive")
        original_item = {
            "_id": "original",
            "headline": "original item",
            "language": "en",
        }
        await archive_service.create_async([original_item])
        original_item = await archive_service.find_one_async(None, _id="original")
        item = deepcopy(original_item)
        item["language"] = "fr"
        translate_guid = await archive_service.duplicate_item(item, operation="translate")

        # `assert_called_once_with` is not used due to a lot of metadata is generated during duplication
        assert duplicate_handler_mock.call_count == 1  # use `assert_called_once` for python>=3.6
        assert duplicate_handler_mock.call_args[0][0] is archive_service
        assert duplicate_handler_mock.call_args[1]["item"]["guid"] == translate_guid
        assert duplicate_handler_mock.call_args[1]["original"]["_id"] == original_item["_id"]
        assert duplicate_handler_mock.call_args[1]["operation"] == "translate"

        assert duplicated_handler_mock.call_count == 1
        assert duplicated_handler_mock.call_args[0][0] is archive_service
        assert duplicated_handler_mock.call_args[1]["item"]["guid"] == translate_guid
        assert duplicated_handler_mock.call_args[1]["original"]["_id"] == original_item["_id"]
        assert duplicated_handler_mock.call_args[1]["operation"] == "translate"

        signals.item_duplicate.disconnect(duplicate_handler_mock)
        signals.item_duplicated.disconnect(duplicated_handler_mock)

    def test_highlight_query(self):
        source_query = {
            "query": {
                "filtered": {"query": {"query_string": {"query": "TEST", "lenient": True, "default_operator": "AND"}}}
            }
        }

        req = ParsedRequest()
        req.args = {"source": json.dumps(source_query)}
        req.args = ImmutableMultiDict(req.args)

        archive_service = superdesk.get_resource_service("archive")
        req = archive_service._get_highlight_query(req)

        args = getattr(req, "args", {})
        source = json.loads(args.get("source")) if args.get("source") else {"query": {"filtered": {}}}

        self.assertEqual(len(source), 2)
        self.assertIn("query", source)
        self.assertIn("highlight", source)
        self.assertIn("fields", source["highlight"])
        self.assertEqual(
            ["body_html", "body_footer", "headline", "slugline", "abstract"], list(source["highlight"]["fields"].keys())
        )

    async def test_get_expired_items(self):
        now = utcnow()
        items = []
        for i in range(1000):
            items.append(
                {
                    "guid": generate_guid(type=GUID_TAG),
                    "type": "text",
                    "expiry": now - timedelta(days=1),
                    "task": {"desk": "foo"},
                    "state": "published",
                }
            )

        service = superdesk.get_resource_service("archive")
        await service.create_async(items)

        counter = 0
        async for _items in service.get_expired_items(now):
            counter += len(_items)

        assert 1000 == counter

        counter = 0
        ids = sorted([item["guid"] for item in items])
        last_id = ids[499]
        async for _items in service.get_expired_items(now, last_id=last_id):
            counter += len(_items)

        assert 500 == counter

    async def test_republished_associated_item_datetime(self):
        """
        Check rescheduled item and its associated item has same published_schedule date time
        """
        archive_service = superdesk.get_resource_service("archive")
        publish_service = superdesk.get_resource_service("archive_publish")
        item = {
            "_id": "foo",
            "guid": "foo",
            "unique_name": "foo",
            "type": "text",
            "state": CONTENT_STATE.PROGRESS,
            "_current_version": 1,
            "associations": {
                "featuremedia": {
                    "_id": "foo_img",
                    "guid": "foo_img",
                    "unique_name": "foo_img",
                    "type": "picture",
                }
            },
        }
        await archive_service.create_async([item])
        feature_item = {
            "_id": "foo_img",
            "guid": "foo_img",
            "unique_name": "foo_img",
            "type": "picture",
            "state": CONTENT_STATE.PROGRESS,
            "_current_version": 1,
        }
        await archive_service.create_async([feature_item])
        await publish_service.patch_async(
            "foo", {"body_html": "original", "headline": "test", "publish_schedule": NOW + timedelta(minutes=60)}
        )
        created_item = await publish_service.find_one_async(None, _id="foo")

        self.assertEqual(created_item[PUBLISH_SCHEDULE], NOW + timedelta(minutes=60))
        self.assertEqual(created_item["state"], CONTENT_STATE.SCHEDULED)

        associate_item = created_item["associations"]["featuremedia"]

        self.assertEqual(associate_item[PUBLISH_SCHEDULE], NOW + timedelta(minutes=60))
        self.assertEqual(
            associate_item[SCHEDULE_SETTINGS], {"utc_publish_schedule": NOW + timedelta(minutes=60), "time_zone": None}
        )
        self.assertEqual(associate_item["state"], CONTENT_STATE.SCHEDULED)

        # De-scheduled an item
        await archive_service.patch_async("foo", {"publish_schedule": None})
        descheduled_item = await archive_service.find_one_async(None, _id="foo")
        self.assertEqual(descheduled_item["operation"], "deschedule")
        self.assertEqual(descheduled_item["state"], CONTENT_STATE.PROGRESS)
        self.assertEqual(descheduled_item["associations"]["featuremedia"][SCHEDULE_SETTINGS], {})
        self.assertEqual(descheduled_item["associations"]["featuremedia"][PUBLISH_SCHEDULE], None)

        # resheduled an item
        await publish_service.patch_async("foo", {"publish_schedule": NOW + timedelta(minutes=100)})
        rescheduled_item = await publish_service.find_one_async(None, _id="foo")
        self.assertEqual(rescheduled_item[PUBLISH_SCHEDULE], NOW + timedelta(minutes=100))
        self.assertEqual(rescheduled_item["state"], CONTENT_STATE.SCHEDULED)

        corrected_associate_item = rescheduled_item["associations"]["featuremedia"]

        self.assertEqual(corrected_associate_item[PUBLISH_SCHEDULE], NOW + timedelta(minutes=100))
        self.assertEqual(
            corrected_associate_item[SCHEDULE_SETTINGS],
            {"utc_publish_schedule": NOW + timedelta(minutes=100), "time_zone": None},
        )
        self.assertEqual(corrected_associate_item["state"], CONTENT_STATE.SCHEDULED)
