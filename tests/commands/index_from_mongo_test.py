from datetime import datetime

from bson import ObjectId

from superdesk.commands.index_from_mongo import IndexFromMongo
from superdesk.tests import TestCase


class IndexFromMongoTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.data.pymongo("archive").db["archive"].insert_many(
            [
                {"_id": "1", "headline": "Old Archive", "_updated": datetime(2025, 1, 1, 5)},
                {"_id": "2", "headline": "New Archive", "_updated": datetime(2025, 1, 1, 10)},
            ]
        )

    async def test_index_from_mongo_with_date(self):
        def query_elastic():
            return self.app.data.elastic.search({"query": {"match_all": {}}}, "archive")

        resp = query_elastic()
        assert resp.count() == 0

        kwargs = {
            "collection_name": "archive",
            "all_collections": False,
            "page_size": None,
            "last_id": None,
            "string_id": None,
        }

        await IndexFromMongo().run(**kwargs, date="2025-01-02")

        resp = query_elastic()
        assert resp.count() == 0

        await IndexFromMongo().run(**kwargs, date="2025-01-01T08:00")

        resp = query_elastic()
        assert resp.count() == 1

        await IndexFromMongo().run(**kwargs, date="2025-01-01")

        resp = query_elastic()
        assert resp.count() == 2

        with self.assertRaises(ValueError):
            await IndexFromMongo().run(**kwargs, date="2025")

    async def test_paginate_mixed_id_types(self):
        object_ids = [ObjectId(), ObjectId()]
        self.app.data.pymongo("archive").db["archive"].insert_many([{"_id": item_id} for item_id in object_ids])
        expected = ["1", "2", *object_ids]

        for page_size in (1, 2, 3, 10):
            with self.subTest(page_size=page_size):
                pages = list(IndexFromMongo.get_mongo_items("archive", page_size, None, False))
                self.assertEqual(expected, [item["_id"] for page in pages for item in page])
                self.assertTrue(all(0 < len(page) <= page_size for page in pages))

        await IndexFromMongo().run("archive", False, 1, None, False)
        indexed = self.app.data.elastic.search({"query": {"match_all": {}}}, "archive")
        self.assertEqual({str(item_id) for item_id in expected}, {item["_id"] for item in indexed})

    async def test_paginate_preserves_string_ids(self):
        string_ids = ["", "$headline", "000000000000000000000001"]
        self.app.data.pymongo("archive").db["archive"].insert_many([{"_id": item_id} for item_id in string_ids])

        for string_id in (False, True):
            with self.subTest(string_id=string_id):
                pages = IndexFromMongo.get_mongo_items("archive", 1, None, string_id)
                self.assertEqual(
                    [*string_ids, "1", "2"],
                    [item["_id"] for page in pages for item in page],
                )

    async def test_resume_mixed_ids_with_date(self):
        object_ids = [ObjectId(), ObjectId()]
        self.app.data.pymongo("archive").db["archive"].insert_many(
            [
                {"_id": object_ids[0], "_updated": datetime(2025, 1, 1, 5)},
                {"_id": object_ids[1], "_updated": datetime(2025, 1, 1, 10)},
            ]
        )

        for last_id, string_id, expected in (
            ("1", True, ["2", object_ids[1]]),
            (str(object_ids[0]), False, [object_ids[1]]),
        ):
            with self.subTest(last_id=last_id):
                pages = IndexFromMongo.get_mongo_items("archive", 1, last_id, string_id, date="2025-01-01T08:00")
                self.assertEqual(expected, [item["_id"] for page in pages for item in page])
