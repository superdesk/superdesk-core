from bson import ObjectId

from superdesk.core.resources import ElasticResourceConfig, ResourceConfig
from superdesk.tests import AsyncTestCase

from .modules.users import User
from .fixtures.users import john_doe


class UserB(User):
    resource_type: str = "B"


class UserC(User):
    resource_type: str = "C"


class ElasticFactoryTestCase(AsyncTestCase):
    app_config = {"MODULES": ["tests.core.modules.users"]}

    @classmethod
    async def asyncSetUpClass(cls):
        await super().asyncSetUpClass()
        cls.app.resources.register(ResourceConfig(name="users_b", data_class=UserB, elastic=ElasticResourceConfig()))
        cls.app.wsgi.config.update(
            {
                key.replace("ELASTICSEARCH_", "CLUSTER_C_", 1): value
                for key, value in cls.app.wsgi.config.items()
                if key.startswith("ELASTICSEARCH_")
            }
        )
        cls.app.resources.register(
            ResourceConfig(name="users_c", data_class=UserC, elastic=ElasticResourceConfig(prefix="CLUSTER_C"))
        )
        cls.app.elastic.init_index("users_b")
        cls.app.elastic.init_index("users_c")

    async def add_john_doe(self, resource_name: str) -> dict:
        client = self.app.elastic.get_client_async(resource_name)
        test_user = john_doe()
        test_user.id = str(ObjectId())
        test_user.email = test_user.id + test_user.email
        test_user_dict = test_user.to_dict()
        item_ids = await client.insert([test_user_dict])
        self.assertEqual(item_ids, [test_user.id])
        return test_user_dict

    async def test_search(self):
        test_user_dict = await self.add_john_doe("users_async")
        test_user_id = test_user_dict.pop("_id")

        query = {}
        response = self.app.elastic.search(["users_async"], query)
        test_user_dict["_resource"] = test_user_dict.pop("_type")
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], test_user_id)
        self.assertEqual(response["hits"]["hits"][0]["_source"], test_user_dict)

        query = {"query": {"bool": {"must": [{"term": {"_id": test_user_id}}]}}}
        response = self.app.elastic.search(["users_async"], query)
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], test_user_id)

    async def test_search_async(self):
        test_user_dict = await self.add_john_doe("users_async")
        test_user_id = test_user_dict.pop("_id")

        query = {}
        response = await self.app.elastic.search_async(["users_async"], query)
        test_user_dict["_resource"] = test_user_dict.pop("_type")
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], test_user_id)
        self.assertEqual(response["hits"]["hits"][0]["_source"], test_user_dict)

        query = {"query": {"bool": {"must": [{"term": {"_id": test_user_id}}]}}}
        response = await self.app.elastic.search_async(["users_async"], query)
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], test_user_id)

    async def test_search_multiple_indexes(self):
        user_a = await self.add_john_doe("users_async")
        user_b = await self.add_john_doe("users_b")

        query = {}
        response = self.app.elastic.search(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 2)
        self.assertCountEqual(
            [hit["_id"] for hit in response["hits"]["hits"]], [user_a["_id"], user_b["_id"]]
        )

        query = {"query": {"bool": {"must": [{"terms": {"_id": [user_a["_id"], user_b["_id"]]}}]}}}
        response = self.app.elastic.search(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 2)
        self.assertCountEqual(
            [hit["_id"] for hit in response["hits"]["hits"]], [user_a["_id"], user_b["_id"]]
        )

        query = {"query": {"bool": {"must": [{"term": {"_id": user_a["_id"]}}]}}}
        response = self.app.elastic.search(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], user_a["_id"])

        query = {"query": {"bool": {"must": [{"term": {"_id": user_b["_id"]}}]}}}
        response = self.app.elastic.search(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], user_b["_id"])

    async def test_search_multiple_indexes_async(self):
        user_a = await self.add_john_doe("users_async")
        user_b = await self.add_john_doe("users_b")

        query = {}
        response = await self.app.elastic.search_async(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 2)
        self.assertEqual(response["hits"]["hits"][0]["_id"], user_a["_id"])
        self.assertEqual(response["hits"]["hits"][1]["_id"], user_b["_id"])

        query = {"query": {"bool": {"must": [{"terms": {"_id": [user_a["_id"], user_b["_id"]]}}]}}}
        response = await self.app.elastic.search_async(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 2)
        self.assertEqual(response["hits"]["hits"][0]["_id"], user_a["_id"])
        self.assertEqual(response["hits"]["hits"][1]["_id"], user_b["_id"])

        query = {"query": {"bool": {"must": [{"term": {"_id": user_a["_id"]}}]}}}
        response = await self.app.elastic.search_async(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], user_a["_id"])

        query = {"query": {"bool": {"must": [{"term": {"_id": user_b["_id"]}}]}}}
        response = await self.app.elastic.search_async(["users_async", "users_b"], query)
        self.assertEqual(response["hits"]["total"]["value"], 1)
        self.assertEqual(response["hits"]["hits"][0]["_id"], user_b["_id"])

    async def test_search_multiple_clusters_fail(self):
        response = self.app.elastic.search(["users_async", "users_b"], {})
        self.assertEqual(response["hits"]["total"]["value"], 0)

        with self.assertRaises(ValueError):
            self.app.elastic.search(["users_async", "users_c"], {})

    async def test_search_multiple_clusters_fail_async(self):
        response = await self.app.elastic.search_async(["users_async", "users_b"], {})
        self.assertEqual(response["hits"]["total"]["value"], 0)

        with self.assertRaises(ValueError):
            await self.app.elastic.search_async(["users_async", "users_c"], {})
