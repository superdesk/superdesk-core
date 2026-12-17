# -*- coding: utf-8; -*-
# This file is part of Superdesk.
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license
#
# Author  : Brian Mwangi
# Creation: 2026-12-16 14:00

from superdesk.commands.data_updates import BaseDataUpdate

# AI use is logged in ``ai_events`` now. ``extra`` is sent to subscribers, so the old stamp goes.
COLLECTIONS = ("archive", "archive_versions", "published", "archived")


class DataUpdate(BaseDataUpdate):
    resource = "archive"

    def forwards(self, mongodb_collection, mongodb_database):
        for name in COLLECTIONS:
            collection = mongodb_database[name]
            collection.update_many(
                {"extra.ai_provenance": {"$exists": True}},
                {"$unset": {"extra.ai_provenance": ""}},
            )
            collection.update_many(
                {"subject.scheme": "ai_provenance"},
                {"$pull": {"subject": {"scheme": "ai_provenance"}}},
            )

        # Copies of the stamp kept in the item history
        mongodb_database["archive_history"].update_many(
            {"update.extra.ai_provenance": {"$exists": True}},
            {"$unset": {"update.extra.ai_provenance": ""}},
        )
        mongodb_database["archive_history"].update_many(
            {"update.subject.scheme": "ai_provenance"},
            {"$pull": {"update.subject": {"scheme": "ai_provenance"}}},
        )

    def backwards(self, mongodb_collection, mongodb_database):
        raise NotImplementedError()
