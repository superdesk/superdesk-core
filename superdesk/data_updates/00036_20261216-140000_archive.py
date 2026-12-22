# -*- coding: utf-8; -*-
# This file is part of Superdesk.
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license
#
# Author  : Brian Mwangi
# Creation: 2026-12-16 14:00

from superdesk.commands.data_updates import BaseDataUpdate
from superdesk.core import get_current_app

# AI use is logged in ``ai_events`` now. ``extra`` is sent to subscribers, so the old stamp goes.
# Collections by database prefix: ``None`` is the main database. The Content API copy is what
# subscribers read. The legal archive is left as the record of what was published.
COLLECTIONS: dict[str | None, tuple[str, ...]] = {
    None: ("archive", "archive_versions", "published"),
    "ARCHIVED": ("archived",),
    "CONTENTAPI_MONGO": ("items", "items_versions"),
}

#: Item history keeps a copy of each change, the stamp included
HISTORY_COLLECTION = "archive_history"


def remove_stamp(collection, prefix: str = "") -> None:
    collection.update_many(
        {f"{prefix}extra.ai_provenance": {"$exists": True}},
        {"$unset": {f"{prefix}extra.ai_provenance": ""}},
    )
    collection.update_many(
        {f"{prefix}subject.scheme": "ai_provenance"},
        {"$pull": {f"{prefix}subject": {"scheme": "ai_provenance"}}},
    )


class DataUpdate(BaseDataUpdate):
    resource = "archive"

    def forwards(self, mongodb_collection, mongodb_database):
        app = get_current_app()
        for prefix, names in COLLECTIONS.items():
            database = mongodb_database if prefix is None else app.data.pymongo(prefix=prefix).db
            for name in names:
                remove_stamp(database[name])

        remove_stamp(mongodb_database[HISTORY_COLLECTION], "update.")

    def backwards(self, mongodb_collection, mongodb_database):
        raise NotImplementedError()
