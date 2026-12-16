# This file is part of Superdesk.
#
# Copyright 2026 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

"""Faster restores for the ``restore_record`` API, which exists only with ``SUPERDESK_TESTING``

End-to-end suites restore a small dump before every test. The classes here leave the databases in the same
state as the ones they extend, without dropping the databases and parsing the dump files on every restore.
The ``storage:*`` commands do not use them.
"""

import logging
from pathlib import Path
from typing import Any, List, Optional

import bson
import pymongo.database
from bson.json_util import loads
from bson.raw_bson import RawBSONDocument

from .data_manipulation import (
    METADATA_KEY,
    RestoreRecordService,
    StorageRestore,
    StorageRestoreRecord,
    get_dbs,
    open_dump,
)

logger = logging.getLogger(__name__)


def get_dbs_schema(dbs: List[pymongo.database.Database]) -> dict:
    """Collection names, options and indexes of the given databases"""
    schema: dict = {}
    for db in dbs:
        collections = schema[db.name] = {}
        for info in db.list_collections():
            name = info["name"]
            indexes = db[name].index_information() if info.get("type") == "collection" else None
            collections[name] = (info.get("type"), info.get("options"), indexes)
    return schema


class ReusingStorageRestore(StorageRestore):
    # Per-process state: the collections and indexes a full reset leaves, and the parsed dump files. Neither
    # depends on what the databases hold, so restores done by other processes in between cannot make them stale.
    _empty_schema: Optional[dict] = None
    _dump_file_cache: dict[tuple, List[RawBSONDocument]] = {}

    def reset_dbs(self) -> None:
        """Empty the databases if their collections and indexes still match the last full reset, else do one"""
        dbs = get_dbs()
        empty_schema = ReusingStorageRestore._empty_schema
        if empty_schema is not None:
            live_schema = get_dbs_schema(dbs)
            # Every collection of the empty state must still exist unchanged. Any other collection was created
            # after the reset and is dropped, as drop_database would.
            if all(
                live_schema[db_name].get(name) == collection_schema
                for db_name, collections in empty_schema.items()
                for name, collection_schema in collections.items()
            ):
                try:
                    for db in dbs:
                        for name in live_schema[db.name]:
                            if name in empty_schema[db.name]:
                                db[name].delete_many({})
                            else:
                                db.drop_collection(name)
                    return
                except Exception:
                    logger.exception("Failed to empty the databases, dropping them instead")
            else:
                logger.info("Collections or indexes changed since the last reset, dropping the databases")

        ReusingStorageRestore._empty_schema = None
        super().reset_dbs()
        ReusingStorageRestore._empty_schema = get_dbs_schema(dbs)

    def restore_collection_file(self, collection_path: Path, db: pymongo.database.Database) -> None:
        """Insert the documents of one collection file of a dump directory, parsing the file only once"""
        collection_name = collection_path.name[: -len(".json.bz2")]
        if collection_name == METADATA_KEY:
            return
        collection = db.get_collection(collection_name)
        stat = collection_path.stat()
        key = (str(collection_path.resolve()), stat.st_mtime_ns, stat.st_size, db.name)
        docs = ReusingStorageRestore._dump_file_cache.get(key)
        if docs is None:
            with open_dump(collection_path) as f:
                parsed: List[Any] = loads(f.read())
            # encoded once with the collection's codec options, the same encoding insert_one would do
            docs = [RawBSONDocument(bson.encode(doc, codec_options=collection.codec_options)) for doc in parsed]
            ReusingStorageRestore._dump_file_cache[key] = docs
        if docs:
            collection.insert_many(docs)
        print(f"inserted {len(docs)} objects in {collection_name!r}")


class ReusingStorageRestoreRecord(StorageRestoreRecord):
    storage_restore_class = ReusingStorageRestore


class ReusingRestoreRecordService(RestoreRecordService):
    restore_record_class = ReusingStorageRestoreRecord
