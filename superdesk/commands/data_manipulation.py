# This file is part of Superdesk.
#
# Copyright 2013, 2021 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

"""Commands to save, restore, list and upgrade full dumps or partial records"""


import sys
import os
import signal
import time
import logging
import platform
import shutil
import bz2
import pymongo.database
import multiprocessing.synchronize
import asyncio

from multiprocessing import Process, Lock
from contextlib import contextmanager
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Optional, Union, List, Iterator
import click

from bson.json_util import dumps, loads
from pymongo.errors import OperationFailure
from superdesk.core import get_current_app
from superdesk.timer import timer
from superdesk.resource import Resource
from superdesk.eve_async import AsyncBaseService
from superdesk.cache import cache

from .async_cli import cli
from . import data_updates, flush_elastic_index


logger = logging.getLogger(__name__)

BUF_LEN = 2048

State = IntEnum(
    "State",
    "INIT METADATA_KEY METADATA_OBJECT_EXPECTED METADATA_OBJECT COLLECTION COLLECTION_NAME COLLECTION_COLON "
    "COLLECTION_SQ_BRACKET COLLECTION_OBJECT_EXPECTED COLLECTION_OBJECT COLLECTION_OBJECT_END COLLECTION_END",
)

DUMP_NAME = "superdesk-dump"
DUMP_DIR = "dump/full"
RECORD_NAME = "superdesk-record"
RECORD_DIR = "dump/records"
BASE_DUMP_CONFIRM_MSG = "{base_dump_p} will be restored, all your data will be erased, do you confirm? (y/N)"
METADATA_KEY = "_sd_dump_metadata"

if platform.system() in ("Linux", "Darwin") and sys.stdout.isatty():
    STYLE_RESET = "\033[0m"
    STYLE_NAME = "\033[1m"
    STYLE_DESC = "\033[36m"
    STYLE_ERR = ""
    INFO = f"\033[1;37m\033[44m ℹ️ {STYLE_RESET}"
else:
    STYLE_RESET = ""
    STYLE_NAME = ""
    STYLE_DESC = ""
    STYLE_ERR = ""
    INFO = "[i] "


@cli.command("storage:dump")
@click.option("-n", "--name", help=f'destination file or directory (default: "{DUMP_NAME}_<datetime>")')
@click.option(
    "--dest-dir", default=DUMP_DIR, help='destination directory (default: "dump", will be created if necessary)'
)
@click.option("-D", "--description", help="description of the archive")
@click.option("-s", "--single", is_flag=True, help="dump data in a single JSON file")
@click.option(
    "-c",
    "--collection",
    "collections",
    multiple=True,
    help="collection to dump (DEFAULT: dump all collections)",
)
def cli_data_storage_dump(name, dest_dir, description, single, collections):
    """Dump collections from MongoDB

    Note: this command should only be used for development purpose. Use MongoDB official commands to dump or restore
    databases in production.

    Dump whole collection into either separate JSON files (one per collection) or a single one (with a single root
    object).

    Single file are easier to copy, while separate JSON files are easier to check.

    A dump is full Superdesk save, as opposed to a record which only store change made in a database (more like a diff).

    Example:
    Do a full database dump with a name and description to a single file::

        $ python manage.py storage:dump -n "demo-instance" -D "this dump includes some test data (desks, users) to run a
        basic demo of Superdesk" --single
    """

    StorageDump().run(name, dest_dir, description, single, collections)


@cli.command("storage:restore")
@click.argument("dump_path")
@click.option("--keep-existing", is_flag=True, help="don't clear collections before inserting items")
@click.option("--no-flush", is_flag=True, help="don't flush ElasticSearch indexes")
async def cli_data_storage_restore(dump_path, keep_existing, no_flush):
    """Restore MongoDB collections dumped with ``storage:dump``

    Example::

        $ storage:restore foobar_superdesk_dump
    """

    await StorageRestore().run(dump_path, keep_existing, no_flush)


@cli.command("storage:record")
@click.option("-n", "--name", help='destination file (default: "{RECORD_NAME}_<datetime>)')
@click.option(
    "--dest-dir",
    default=RECORD_DIR,
    help='destination directory (default: "dump", will be created if necessary)',
)
@click.option("-D", "--description", help="description of the record")
@click.option("-b", "--base-dump", help="base full dump from which the record must be started")
@click.option(
    "--force-db-reset",
    is_flag=True,
    help="reset database before starting record without confirmation (⚠️ you'll loose all data)",
)
@click.option(
    "-F",
    "--full-document",
    is_flag=True,
    help="for update operation, store full document in addition to delta)",
)
@click.option(
    "-c",
    "--collection",
    "collections",
    multiple=True,
    help="collections to record (DEFAULT: record all collections)",
)
@click.option(
    "--continue-from",
    help="continue a previous recording (useful if the process was killed)",
)
async def cli_data_storage_record(
    name,
    dest_dir,
    description,
    base_dump,
    force_db_reset,
    full_document,
    collections,
    continue_from,
):
    """Record changes made in database until the command is stopped

    This command is intended for developers to help producing specific state (e.g. for tests), or to create a specific
    Superdesk instance e.g. for a demo.

    If you specify a base dump (with ``--base-dump``), the database will be restored to this dump before starting the
    record, and it will be associated with the record.

    If no base dump is specified, the database should be in the same state as when the record has been done when you
    restore it.

    If you use the ``--full-document`` option, the whole document will be stored in the record in case of update
    (instead of just diff), this will result in a bigger dump file, but may be applied to a database even if it was not
    exactly in the same state as when the record has been done.

    You may want to use ``--collection`` to record change only on the collections you're interested in, and avoir side
    effects.

    Example:
    Record change in vocabularies only, with a name and description, and base on "base_test_e2e_dump" dump::

        $ python manage.py storage:record -b "base_test_e2e_dump" -c vocabularies -n "test_categories"-D "prepare
          instance for categories end-to-end tests"
    """

    await StorageStartRecording().run(
        name, dest_dir, description, base_dump, force_db_reset, full_document, collections, continue_from
    )


@cli.command("storage:restore-record")
@click.argument("record_file")
@click.option(
    "--force-db-reset",
    is_flag=True,
    help="reset database before applying record without confirmation (⚠️ you'll loose all data)",
)
@click.option("--skip-base-dump", is_flag=True, help="do not restore base dump if any is specified")
async def cli_data_storage_restore_record(record_file, force_db_reset, skip_base_dump):
    """Restore Superdesk record

    This command is to be used with a record dump, not a full database archive.

    Example::

        $ storage:restore-record record-for-some-e2e-test
    """

    await StorageRestoreRecord().run(record_file, force_db_reset, skip_base_dump)


@cli.command("storage:list")
def cli_data_storage_list():
    """List Superdesk Dumps and Records"""

    StorageList().run()


@cli.command("storage:upgrade-dumps")
async def cli_data_storage_upgrade_dumps():
    """Apply migration scripts on all dumps and records

    Note: the backend MUST NOT be running while this command is used.

    Migration scripts are first applied on each records: changes on collections used in the record are merged to the
    record.

    Then for full dump, migration are normally applied and dumps are updated.

    The whole process may be long.

    Be sure to validate and if necessary correct results before committing anything (specially for records).

    Example::

        $ python manage.py storage:upgrade-dumps
    """

    await StorageMigrateDumps().run()


def get_dest_path(dest: Union[Path, str], dump: bool = True) -> Path:
    """Find directory or file from given dest

    :parap dest: either full path to the destination or its name
    :param dump: True if we're looking for a full dump, False if we're looking for a record
    :return: found path
    :raises ValueError: No dump or record found at this path
    """
    dest = Path(dest)
    base = Path(DUMP_DIR if dump else RECORD_DIR)
    for test_path in (
        dest,
        base / dest,
        dest.with_suffix(".json.bz2"),
        base / dest.with_suffix(".json.bz2"),
        dest.with_suffix(".json"),
        base / dest.with_suffix(".json"),
    ):
        if test_path.exists():
            return test_path
    raise ValueError(f"There is no {'dump' if dump else 'record'} at {dest}.")


def draw_box_title(title: str) -> None:
    """Print a title with a box around"""
    print()
    print(f"┏{'━' * len(title)}┓")
    print(f"┃{title}┃")
    print(f"┗{'━' * len(title)}┛")
    print()


class DumpFile:
    """File-like class to read/write optionaly compressed dumps"""

    def __init__(self, path: Path, mode: str, compressed: Optional[bool] = None):
        if compressed is None:
            compressed = path.suffix.endswith(".bz2")
        elif compressed and not path.suffix.endswith(".bz2"):
            path = path.with_suffix(f"{path.suffix}.bz2")
        self.f = path.open(mode=f"{mode}b")
        self.compressed = compressed
        self.reading = mode == "r"
        if compressed:
            if self.reading:
                self.decompressor = bz2.BZ2Decompressor()
            else:
                self.compressor = bz2.BZ2Compressor()

    def close(self):
        if self.compressed:
            if self.reading:
                if not self.decompressor.eof:
                    logger.error("Not all data has been decompressed!")
            else:
                self.f.write(self.compressor.flush())
        self.f.close()

    def read(self, size: int = -1) -> str:
        if self.compressed:
            buf = b""
            eof = False
            # if compression block is not complete, decompress may return empty buf
            # which would be interpreted as end-of-file, thus we use a loop to read more
            # data from file in this case, except if we actually have reached end-of-file.
            while not buf and not eof:
                buf = self.f.read(size)
                eof = len(buf) == 0
                buf = self.decompressor.decompress(buf)
        else:
            buf = self.f.read(size)
        return buf.decode()

    def write(self, data: str) -> None:
        buf = data.encode()
        if self.compressed:
            buf = self.compressor.compress(buf)
        self.f.write(buf)


@contextmanager
def open_dump(path: Path, mode: str = "r", compressed: Optional[bool] = None) -> Iterator[DumpFile]:
    """Open a dump using with optional BZ2 compression"""
    if mode not in ("r", "w"):
        raise ValueError("only 'r' and 'w' modes are supported")
    dump_file = DumpFile(path, mode, compressed)
    yield dump_file
    dump_file.close()


def parse_dump_file(
    dump_file: Path,
    single_file=True,
    metadata_only: bool = False,
    db: Optional[pymongo.database.Database] = None,
) -> dict:
    """Restore database from a single file

    :param dump_file: path to the dump file
    :param single_file: True if the dump is in a single file, otherwise it's a collection file from a dump directory
    :param metadata_only: if True only return metadata and don't restore anything from rest of dump
    :param keep_existing: if True collections won't be erased before dumped data will be restored

    :return: metadata
    """
    if db is None:
        db = get_current_app().data.pymongo().db
    # we use a state machine to parse JSON progressively, and avoid memory issue for huge databases
    if single_file:
        collection_name = None
        collection = None
        state = State.INIT
    else:
        if dump_file.suffixes[-2:] == [".json", ".bz2"]:
            collection_name = dump_file.stem[:-5]
        else:
            collection_name = dump_file.stem
        collection = db.get_collection(collection_name)
        if collection_name == METADATA_KEY:
            state = State.METADATA_OBJECT_EXPECTED
        else:
            state = State.COLLECTION_SQ_BRACKET
    metadata = {}
    obj_buf = []
    escaping = False
    par_count = 0
    inserted = 0
    with open_dump(dump_file) as f:
        buf = f.read(BUF_LEN)
        while buf:
            for idx in range(len(buf)):
                c = buf[idx]
                if state == State.INIT:
                    if c in (" ", "\n"):
                        pass
                    elif c == "{":
                        state = State.METADATA_KEY
                    else:
                        raise ValueError("Invalid dump file")
                elif state == State.METADATA_KEY:
                    if c in (" ", "\n"):
                        pass
                    else:
                        obj_buf.append(c)
                        if len(obj_buf) == len(METADATA_KEY) + 3:
                            if "".join(obj_buf) == f'"{METADATA_KEY}":':
                                state = State.METADATA_OBJECT_EXPECTED
                            else:
                                raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.METADATA_OBJECT_EXPECTED:
                    if c in (" ", "\n"):
                        pass
                    elif c == "{":
                        obj_buf = ["{"]
                        state = State.METADATA_OBJECT
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.METADATA_OBJECT:
                    obj_buf.append(c)
                    if c == "\\":
                        escaping = True
                    elif escaping:
                        escaping = False
                    elif c == "{":
                        par_count += 1
                    elif c == "}":
                        if par_count:
                            par_count -= 1
                        else:
                            metadata = loads("".join(obj_buf))
                            if not single_file or metadata_only:
                                return metadata
                            obj_buf.clear()
                            state = State.COLLECTION_END
                elif state == State.COLLECTION:
                    if c in (" ", "\n"):
                        pass
                    elif c == '"':
                        state = State.COLLECTION_NAME
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.COLLECTION_NAME:
                    if c == '"' and not escaping:
                        collection_name = "".join(obj_buf)
                        obj_buf.clear()
                        if not collection_name:
                            raise ValueError("Invalid dump file")
                        state = State.COLLECTION_COLON
                        collection = db.get_collection(collection_name)
                        inserted = 0
                        print(f"parsing collection {collection_name!r}")
                    elif c == "\\":
                        escaping = True
                    else:
                        obj_buf.append(c)
                        escaping = False
                elif state == State.COLLECTION_COLON:
                    if c in (" ", "\n"):
                        pass
                    elif c == ":":
                        state = State.COLLECTION_SQ_BRACKET
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.COLLECTION_SQ_BRACKET:
                    if c in (" ", "\n"):
                        pass
                    elif c == "[":
                        state = State.COLLECTION_OBJECT_EXPECTED
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.COLLECTION_OBJECT_EXPECTED:
                    if c in (" ", "\n"):
                        pass
                    elif c == "]":
                        state = State.COLLECTION_END
                    elif c == "{":
                        state = State.COLLECTION_OBJECT
                        par_count = 0
                        obj_buf[:] = ["{"]
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.COLLECTION_OBJECT:
                    obj_buf.append(c)
                    if c == "\\":
                        escaping = True
                    elif escaping:
                        escaping = False
                    elif c == "{":
                        par_count += 1
                    elif c == "}":
                        if par_count:
                            par_count -= 1
                        else:
                            obj = loads("".join(obj_buf))
                            collection.insert_one(obj)  # type: ignore
                            inserted += 1
                            obj_buf.clear()
                            state = State.COLLECTION_OBJECT_END
                elif state == State.COLLECTION_OBJECT_END:
                    if c in (" ", "\n"):
                        pass
                    elif c == ",":
                        state = State.COLLECTION_OBJECT_EXPECTED
                    elif c == "]":
                        state = State.COLLECTION_END
                        print(f"inserted {inserted} objects")
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")
                elif state == State.COLLECTION_END:
                    if c in (" ", "\n"):
                        pass
                    elif c == ",":
                        state = State.COLLECTION
                    elif c == "}":
                        print("🏁 restore finished")
                    else:
                        raise ValueError(f"Invalid dump file (state: {state})")

            if not single_file and state == State.COLLECTION_END:
                return metadata

            buf = f.read(BUF_LEN)

    if state != State.COLLECTION_END:
        raise ValueError(f"Invalid dump file (state: {state})")
    return metadata


def get_dump_metadata(dump: Path) -> dict:
    """Helper method to get metadata from a dump file or dir"""
    if dump.is_dir():
        metadata_p = dump / f"{METADATA_KEY}.json.bz2"
        return parse_dump_file(metadata_p, single_file=False)
    else:
        return parse_dump_file(dump, metadata_only=True)


class StorageDump:
    def run(
        self,
        name: Optional[str],
        dest_dir: Union[Path, str],
        description: Optional[str],
        single: bool,
        collections: Optional[List[str]],
    ) -> None:
        now = time.time()
        if name is None:
            name = f"{DUMP_NAME}_{datetime.fromtimestamp(now).replace(microsecond=0).isoformat()}"
        dest_dir_p = Path(dest_dir)
        dest_dir_p.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir_p / name
        dbs = get_dbs()
        for db in dbs:
            collections_names = [c["name"] for c in db.list_collections()]
            dump_msg = "dumping {name} ({idx}/{total})"
            metadata = {
                "db": db.name,
                "started": now,
                "description": "",
            }
            if description:
                metadata["description"] = description
            if single:
                dest_path = dest_path.with_suffix(".json.bz2")
                with open_dump(dest_path, "w") as f:
                    f.write(f"{{{dumps(METADATA_KEY)}: {dumps(metadata)},")
                    for idx, name in enumerate(collections_names):
                        if collections and name in collections:
                            continue
                        print(dump_msg.format(name=name, idx=idx + 1, total=len(collections_names)))
                        f.write(f"{dumps(name)}:[")
                        collection = db.get_collection(name)
                        cursor = collection.find({})
                        count = collection.count_documents({})
                        for doc_idx, doc in enumerate(cursor):
                            f.write(f"{dumps(doc)}")
                            if doc_idx < count - 1:
                                f.write(",")
                        f.write("]")
                        if idx < (len(collections_names) - 1):
                            f.write(",")
                    f.write("}")
            else:
                db_dest_path = dest_path / db.name
                db_dest_path.mkdir(parents=True)
                metadata_path = db_dest_path / f"{METADATA_KEY}.json.bz2"
                with open_dump(metadata_path, "w") as f:
                    f.write(dumps(metadata))
                for idx, name in enumerate(collections_names):
                    if collections and name in collections:
                        continue
                    print(dump_msg.format(name=name, idx=idx + 1, total=len(collections_names)))
                    col_path = db_dest_path / f"{name}.json.bz2"
                    collection = db.get_collection(name)
                    with open_dump(col_path, "w") as f:
                        f.write("[")
                        cursor = collection.find({})
                        count = collection.count_documents({})
                        for doc_idx, doc in enumerate(cursor):
                            f.write(f"{dumps(doc)}")
                            if doc_idx < count - 1:
                                f.write(",")
                        f.write("]")
            print(f"database {db.name} dumped at {dest_path}")


class StorageRestore:
    async def run(self, dump_path: Union[Path, str], keep_existing: bool = False, no_flush: bool = False) -> None:
        archive_path = get_dest_path(dump_path)
        print("💾 restoring archive")
        if keep_existing is False:
            self.reset_dbs()
        if archive_path.is_file():
            self.restore_file(archive_path)
        elif archive_path.is_dir():
            self.restore_dir(archive_path)
        else:
            print(f"Invalid archive path: {archive_path!r}", file=sys.stderr)
            sys.exit(1)
        if not no_flush:
            print("🚽 flushing ElasticSearch index")
            try:
                # TODO-ASYNC: remove type ignore once the whole command is migrated
                await flush_elastic_index.FlushElasticIndex().run(sd_index=True, capi_index=False)  # type: ignore
            except Exception:
                logger.exception("😭 Something went wrong")
                sys.exit(1)
        cache.clean()
        print("🏁 All done")

    def reset_dbs(self) -> None:
        """Drop all databases and recreate their indexes"""
        for db in get_dbs():
            db.client.drop_database(db)
        get_current_app().init_indexes()

    def restore_file(self, archive_path: Path):
        parse_dump_file(archive_path)

    def restore_dir(self, archive_path: Path):
        """Restore database from a dump directory"""
        for db in get_dbs():
            print("RESTORE", db.name)
            for collection_path in (archive_path / db.name).glob("*.json.bz2"):
                self.restore_collection_file(collection_path, db)

        print("👷 restore finished")

    def restore_collection_file(self, collection_path: Path, db: pymongo.database.Database) -> None:
        """Restore one collection file of a dump directory"""
        parse_dump_file(collection_path, single_file=False, db=db)


class StorageStartRecording:
    def run_in_new_loop(self, *args, **kwargs):
        asyncio.run(self.run(*args, **kwargs))

    async def run(
        self,
        name: Optional[str] = None,
        dest_dir: str = RECORD_DIR,
        description: Optional[str] = None,
        base_dump: Optional[Union[Path, str]] = None,
        force_db_reset: bool = False,
        full_document: bool = False,
        collections: Optional[List[str]] = None,
        lock: Optional[multiprocessing.synchronize.Lock] = None,
        continue_from: Optional[str] = None,
    ) -> None:
        now = time.time()
        if name is None:
            name = f"{RECORD_NAME}_{datetime.fromtimestamp(now).replace(microsecond=0).isoformat()}"
        dest_dir_p = Path(dest_dir)
        dest_dir_p.mkdir(parents=True, exist_ok=True)
        dest_path = (dest_dir_p / name).with_suffix(".json.bz2")
        applied_updates = list(data_updates.get_applied_updates())
        pymongo = get_current_app().data.pymongo()
        db = pymongo.db
        version = tuple(int(v) for v in pymongo.cx.server_info()["version"].split("."))
        if version < (4, 0):
            raise NotImplementedError("You need to use MongoDB version 4.0 or above to use the record feature")
        metadata: dict = {"started": now, "applied_updates": applied_updates}
        if base_dump is not None:
            # base dump may be the direct path of the dump to load…
            base_dump_p = get_dest_path(base_dump)
            if not force_db_reset:
                confirm = input(BASE_DUMP_CONFIRM_MSG.format(base_dump_p=base_dump_p))
                if confirm.lower() != "y":
                    print("Recording cancelled")
                    sys.exit(1)
            await StorageRestore().run(keep_existing=False, dump_path=base_dump_p)
            metadata["base_dump"] = str(base_dump_p)
        elif continue_from:
            await StorageRestoreRecord().run(continue_from, force_db_reset=True)
            metadata["continue_from"] = continue_from
        if description:
            metadata["description"] = description
        print(f"📼🔴 recording started\nRecording at {dest_path}\nPress Ctrl-C to stop it\n\n")
        if lock is not None:
            lock.release()
        try:
            options = {"full_document": "updateLookup"} if full_document else {}
            if options:
                metadata["options"] = options
            with db.watch(**options) as stream:
                with open_dump(dest_path, "w") as f:
                    metadata_dump = dumps(metadata)
                    f.write(f'{{"metadata": {metadata_dump}, "events":[')
                    try:
                        first = True
                        for change in stream:
                            try:
                                collection = change["ns"]["coll"]
                            except KeyError:
                                print("Ignore", change["operationType"])
                                continue
                            if collection == "mongolock.lock":
                                continue
                            elif collections and collection not in collections:
                                continue
                            print(f"change in {change['ns']['coll']!r} collection", change["operationType"])
                            if first:
                                first = False
                            else:
                                f.write(",")
                            f.write(dumps(change))
                    except KeyboardInterrupt:
                        print("\n📼⬛ recording stopped")
                    finally:
                        f.write("]}")
        except OperationFailure as e:
            if e.code == 40573:
                print(
                    "To use the record feature, you must set your MongoDB instance to be a replica. Please check "
                    "the tutorial at https://docs.mongodb.com/manual/tutorial/convert-standalone-to-replica-set/ .",
                    file=sys.stderr,
                )
                sys.exit(1)
            else:
                raise e


class StorageRestoreRecord:
    storage_restore_class: type[StorageRestore] = StorageRestore

    async def run(
        self, record_file: Union[Path, str], force_db_reset: bool = False, skip_base_dump: bool = False
    ) -> None:
        file_path = get_dest_path(record_file, dump=False)
        db = get_current_app().data.pymongo().db
        with open_dump(file_path) as f:
            record_data = loads(f.read())
            metadata = record_data["metadata"]
            base_dump = metadata.get("base_dump")
            if base_dump:
                if skip_base_dump:
                    print(f"{INFO} skipping base dump restoration as requested")
                else:
                    base_dump_p = get_dest_path(base_dump, dump=True)
                    if not base_dump_p.exists():
                        raise ValueError(f"There is no database dump at {base_dump_p}")
                    if not force_db_reset:
                        confirm = input(BASE_DUMP_CONFIRM_MSG.format(base_dump_p=base_dump_p))
                        if confirm.lower() != "y":
                            print("Restoration cancelled")
                            sys.exit(1)
                    print("RESTORE")
                    await self.storage_restore_class().run(keep_existing=False, no_flush=True, dump_path=base_dump_p)
            if metadata.get("continue_from"):
                print(f"{INFO} continuing from {metadata['continue_from']}")
                await self.run(
                    record_file=metadata["continue_from"], force_db_reset=force_db_reset, skip_base_dump=skip_base_dump
                )

            print(f"{INFO} restoring record from {datetime.fromtimestamp(metadata['started']).isoformat()}")
            description = metadata.get("description")
            if description:
                print(f"{INFO} description: {description}")
            print()
            # event documentation is available at https://docs.mongodb.com/manual/reference/change-events
            print(f"📼▶ restoring record {file_path}")
            try:
                for event in record_data["events"]:
                    op_type = event["operationType"]
                    collection_name = event["ns"]["coll"]
                    collection = db.get_collection(collection_name)
                    if op_type == "insert":
                        doc = event["fullDocument"]
                        collection.insert_one(doc)
                        print(f"inserted one doc in {collection_name!r}")
                    elif op_type == "update":
                        doc_id = event["documentKey"]["_id"]
                        try:
                            full_doc = event["fullDocument"]
                        except KeyError:
                            update_fields = event["updateDescription"]["updatedFields"]
                            remove_fields = event["updateDescription"]["removedFields"]
                            update_data = {}
                            if update_fields:
                                update_data["$set"] = update_fields
                            unset = {f: 1 for f in remove_fields}
                            if unset:
                                update_data["$unset"] = unset
                            if update_data:
                                collection.update_one({"_id": doc_id}, update_data)
                        else:
                            collection.update_one({"_id": doc_id}, full_doc)
                        print(f"updated doc {doc_id!r} in {collection_name!r}")
                    elif op_type == "delete":
                        doc_id = event["documentKey"]["_id"]
                        collection.delete_one({"_id": doc_id})
                        print(f"removed doc {doc_id!r} from {collection_name!r}")

                    else:
                        logger.warning(f"this event type is not managed: {op_type!r}")
            except Exception:
                logger.exception("🔥 Oh no, something bad happened")
                sys.exit(1)
            print("📼⏏ record restored")

        print("🚽 flushing ElasticSearch index")
        try:
            # TODO-ASYNC: remove type ignore once the whole command is migrated
            await flush_elastic_index.FlushElasticIndex().run(sd_index=True, capi_index=False)  # type: ignore
        except Exception:
            logger.exception("😭 Something went wrong")
        else:
            print("🏁 All done")


class StorageList:
    """List Superdesk Dumps and Records"""

    def run(self) -> None:
        draw_box_title("Full Dumps")
        dump_path = Path(DUMP_DIR)
        if not dump_path.is_dir():
            print("No dump found")
        else:
            for p in dump_path.iterdir():
                try:
                    metadata = get_dump_metadata(p)
                    name = p.stem[:-5] if p.suffix == ".bz2" else p.stem
                    print(f"{STYLE_NAME}{name}{STYLE_RESET}")
                    desc = metadata.get("description")
                    if desc:
                        print(f"  {STYLE_DESC}{desc}{STYLE_RESET}")
                    print()
                except Exception as e:
                    print(f"{STYLE_ERR}Error while reading dump file at {p}: {e}{STYLE_RESET}", file=sys.stderr)

        draw_box_title("Records")
        record_path = Path(RECORD_DIR)
        if not record_path.is_dir():
            print("No record found")
        else:
            for p in record_path.iterdir():
                try:
                    with open_dump(p) as f:
                        record = loads(f.read())
                        metadata = record["metadata"]
                    name = p.stem[:-5] if p.suffix == ".bz2" else p.stem
                    print(f"{STYLE_NAME}{name}{STYLE_RESET}")
                    desc = metadata.get("description")
                    if desc:
                        print(f"  {STYLE_DESC}{desc}{STYLE_RESET}")
                    print()
                except Exception as e:
                    print(f"{STYLE_ERR}Error while reading record file at {p}: {e}{STYLE_RESET}", file=sys.stderr)


class StorageMigrateDumps:
    async def do_migration(self, ori_dump: str):
        """Do records and full dumps migration

        :param ori_dump: name of the dump file with original state of database
        """
        draw_box_title("Updating Records")
        records_path = Path(RECORD_DIR)
        if not records_path.is_dir():
            print("No record found")
        else:
            records = list(records_path.iterdir())
            for idx, p in enumerate(records):
                name = p.stem[:-5] if p.suffix == ".bz2" else p.stem
                print(f"{INFO}Restoring record {name!r} [{idx + 1}/{len(records)}]")
                try:
                    with open_dump(p) as f:
                        record_data = loads(f.read())
                        metadata = record_data["metadata"]
                    # we are interested only in collections used in the record
                    collections = [e["ns"]["coll"] for e in record_data["events"]]
                    if not metadata.get("base_dump"):
                        # there is no base_dump, we restore original state of DB as base
                        # this is to avoid the "data_updates" collection to be updated on first unbased record
                        print(f"{INFO}there is no base dump in this record, we use original state")
                        await StorageRestore().run(
                            dump_path=ori_dump,
                            keep_existing=False,
                            no_flush=True,
                        )
                    # now we restore the record
                    await StorageRestoreRecord().run(record_file=p, force_db_reset=True)
                    # and start a new record to get changes made for migration
                    migration_record_name = f"migration_record_{time.time()}.json.bz2"
                    m_record_p = Path(migration_record_name)
                    lock = Lock()
                    lock.acquire()
                    record_process = Process(
                        target=StorageStartRecording().run_in_new_loop,
                        kwargs={
                            "name": migration_record_name,
                            "dest_dir": ".",
                            "collections": collections,
                            "lock": lock,
                        },
                    )
                    print(f"{INFO}Starting migration recording process")
                    record_process.start()
                    # we have to wait for the recording to be actually started
                    lock.acquire()

                    # recording is started, we can launch the migration scripts
                    await data_updates.upgrade_command_handler()

                    # migration is done, we stop the recording
                    if record_process.pid is None:
                        logger.error("Process ID should available!")
                    else:
                        os.kill(record_process.pid, signal.SIGINT)
                    record_process.join(5)
                    if record_process.exitcode != 0:
                        logger.error(
                            f"🔥 oh no, {p} migration recording didn't stopped successfully! Cancelling migration 🚒"
                        )
                        try:
                            m_record_p.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                    # changes made during migration are now recorded in m_record_p, we have to merge them if any
                    with open_dump(m_record_p) as f:
                        changes = loads(f.read())

                    new_events = changes["events"]
                    if not new_events:
                        print(f"{INFO}{p} doesn't seem to be modified by migration scripts, nothing to do.")
                    else:
                        # we have changes
                        # we update metadata to show the update
                        metadata.setdefault("updated", []).append({"desc": "data migration", "timestamp": time.time()})
                        # and we merge the changes
                        record_data["events"].extend(new_events)
                        with open_dump(p, "w") as f:
                            f.write(dumps(record_data))
                        print(f"{INFO}{p} has been udpated")
                except Exception:
                    logger.exception(f"😭 Error while migrating record file at {p}")

        # full dumps must be updated after records, because records may be based on them thus they must not be already
        # updated.
        draw_box_title("Updating Full Dumps")
        dump_path = Path(DUMP_DIR)
        if not dump_path.is_dir():
            print("No dump found")
        else:
            dump_files_paths = list(dump_path.iterdir())
            for idx, p in enumerate(dump_files_paths):
                name = p.stem[:-5] if p.suffix == ".bz2" else p.stem
                print(f"{INFO}Restoring dump {name!r} [{idx + 1} / {len(dump_files_paths)}]")
                metadata = get_dump_metadata(p)
                await StorageRestore().run(keep_existing=False, dump_path=p)
                print(f"{INFO}Applying data migration scripts")

                await data_updates.upgrade_command_handler()

                print(f"{INFO}Updating dump")
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                StorageDump().run(
                    name=p.name,
                    dest_dir=p.parent,
                    description=metadata.get("description"),
                    single=p.is_file(),
                    collections=None,
                )
                print(f"{INFO}Done for {p}\n")

    async def run(self) -> None:
        confirm = input(
            "You're about to apply data migration scripts to all dumps and record, this may take some time and may "
            "result in data issues, be sure to have a copy of all important dumps and records first, and do not let "
            "the backend running while the migration is in progress. Do you want to continue? (y/N) "
        )
        if confirm.lower() != "y":
            print("Dumps migration cancelled")
            sys.exit(1)

        now = time.time()
        print(f"{INFO}Storing current database in temporary dump")
        tmp_db = f"tmp_migration_dump_{datetime.fromtimestamp(now).replace(microsecond=0).isoformat()}.json.bz2"
        StorageDump().run(
            name=tmp_db,
            dest_dir=".",
            description="automatically generated temporary migration dump",
            single=True,
            collections=None,
        )
        try:
            await self.do_migration(ori_dump=tmp_db)
        except Exception:
            logger.exception("🔥 Oh no, something bad happened")
            sys.exit(1)
        else:
            print("\n🏁 All dumps and record are upgraded")
        finally:
            print(f"{INFO}Restoring original database")
            await StorageRestore().run(
                keep_existing=False,
                dump_path=tmp_db,
            )
            Path(tmp_db).unlink()


class RestoreRecordResource(Resource):
    """Restore a storage record from its name"""

    schema = {
        "name": {"type": "string", "required": True},
    }

    resource_methods = ["POST"]
    public_methods = ["POST"]


class RestoreRecordService(AsyncBaseService):
    restore_record_class: type[StorageRestoreRecord] = StorageRestoreRecord

    async def _create(self, docs):
        for doc in docs:
            name = doc["name"]
            await self.restore_record_class().run(record_file=name, force_db_reset=True)

    async def create_async(self, docs, **kwargs):
        with Lock() as lock:
            with timer("restore_record"):
                await self._create(docs)
            return ["OK"]


def get_dbs():
    app = get_current_app()
    return [app.data.pymongo(prefix=prefix).db for prefix in [None, "ARCHIVED", "LEGAL_ARCHIVE", "CONTENTAPI_MONGO"]]
