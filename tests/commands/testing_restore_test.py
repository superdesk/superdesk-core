import bz2
import shutil
import tempfile
from pathlib import Path
from unittest import mock

import gridfs
import pymongo
from bson import ObjectId
from bson.json_util import dumps

from superdesk.commands import testing_restore
from superdesk.commands.data_manipulation import METADATA_KEY, StorageRestore, get_dbs
from superdesk.commands.testing_restore import ReusingStorageRestore
from superdesk.tests import TestCase


def write_dump_file(path: Path, content) -> None:
    path.write_bytes(bz2.compress(dumps(content).encode()))


def get_state() -> dict:
    """Collections, indexes and documents of all databases a restore resets"""
    state = {}
    for db in get_dbs():
        for name in sorted(db.list_collection_names()):
            collection = db[name]
            state[(db.name, name)] = (collection.index_information(), [dumps(doc) for doc in collection.find()])
    return state


class ReusingStorageRestoreTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # the class level state is per process, every test starts without it
        for name, value in (("_empty_schema", None), ("_dump_file_cache", {})):
            patcher = mock.patch.object(ReusingStorageRestore, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.dump_path = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dump_path)
        for db in get_dbs():
            db_path = self.dump_path / db.name
            db_path.mkdir()
            write_dump_file(db_path / f"{METADATA_KEY}.json.bz2", {"db": db.name})
        main_db_path = self.dump_path / get_dbs()[0].name
        write_dump_file(main_db_path / "users.json.bz2", [{"_id": ObjectId(), "username": "admin"}])
        write_dump_file(main_db_path / "desks.json.bz2", [{"_id": ObjectId(), "name": f"desk {i}"} for i in range(3)])
        write_dump_file(main_db_path / "a_collection_without_resource.json.bz2", [{"_id": "x", "value": 1}])
        write_dump_file(main_db_path / "empty.json.bz2", [])

    async def full_restore(self) -> None:
        await StorageRestore().run(self.dump_path, no_flush=True)

    async def restore(self) -> None:
        await ReusingStorageRestore().run(self.dump_path, no_flush=True)

    def dirty(self) -> None:
        db = get_dbs()[0]
        db.users.update_many({}, {"$set": {"username": "changed"}})
        db.desks.delete_one({})
        db.archive.insert_one({"_id": "new item"})
        db.a_collection_without_resource.create_index("value")
        db.created_by_test.insert_one({"_id": 1})
        gridfs.GridFS(db).put(b"file content")
        get_dbs()[1].archived.insert_one({"_id": "archived"})

    async def test_gives_the_state_of_a_full_reset(self):
        await self.full_restore()
        expected = get_state()
        self.assertIn((get_dbs()[0].name, "desks"), expected)

        await self.restore()
        self.dirty()
        with mock.patch.object(
            pymongo.MongoClient, "drop_database", autospec=True, side_effect=pymongo.MongoClient.drop_database
        ) as drop_database:
            await self.restore()

        drop_database.assert_not_called()
        self.assertEqual(expected, get_state())

    async def test_drops_the_databases_when_indexes_changed(self):
        await self.full_restore()
        expected = get_state()

        await self.restore()
        self.dirty()
        get_dbs()[0].users.create_index("added_by_test")
        with mock.patch.object(
            pymongo.MongoClient, "drop_database", autospec=True, side_effect=pymongo.MongoClient.drop_database
        ) as drop_database:
            await self.restore()

        self.assertEqual(len(get_dbs()), drop_database.call_count)
        self.assertEqual(expected, get_state())

    async def test_parses_a_dump_file_once(self):
        with mock.patch.object(testing_restore, "loads", side_effect=testing_restore.loads) as loads:
            await self.restore()
            parsed = loads.call_count
            self.assertGreater(parsed, 0)
            await self.restore()
            self.assertEqual(parsed, loads.call_count)

            users_path = self.dump_path / get_dbs()[0].name / "users.json.bz2"
            write_dump_file(users_path, [{"_id": ObjectId(), "username": "another admin"}])
            await self.restore()
            self.assertEqual(parsed + 1, loads.call_count)

        self.assertEqual(["another admin"], [user["username"] for user in get_dbs()[0].users.find()])
