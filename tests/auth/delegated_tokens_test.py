from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from superdesk.auth_server.delegated_tokens import (
    ACCESS_LIFETIME,
    GRANT_LIFETIME,
    IDLE_LIFETIME,
    DelegatedTokenStore,
)
from superdesk.auth_server.delegated_scopes import READ_SCOPE
from superdesk.tests.async_case import IsolatedAsyncioTestCase
from superdesk.utc import utcnow


class GrantCollection:
    def __init__(self):
        self.docs = []

    def with_options(self, *, write_concern):
        assert write_concern.document == {"w": "majority", "j": True}
        return self

    async def create_index(self, *args, **kwargs):
        pass

    async def insert_one(self, doc):
        self.docs.append(deepcopy(doc))

    def _find(self, query):
        for doc in self.docs:
            if all(
                doc[key] > value["$gt"] if isinstance(value, dict) else doc[key] == value
                for key, value in query.items()
            ):
                return doc
        return None

    async def find_one_and_update(self, query, update, **kwargs):
        doc = self._find(query)
        if doc is None:
            return None
        doc.update(update.get("$set", {}))
        for key, value in update.get("$max", {}).items():
            doc[key] = max(doc[key], value)
        return deepcopy(doc)

    async def find_one(self, query):
        return deepcopy(self._find(query))

    async def update_one(self, query, update):
        doc = self._find(query)
        if doc is not None:
            doc.update(update["$set"])
        return type("UpdateResult", (), {"modified_count": int(doc is not None)})()


class DelegatedTokenStoreTestCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = GrantCollection()
        self.store = DelegatedTokenStore(self.collection)
        self.now = utcnow()
        self.clock = patch("superdesk.auth_server.delegated_tokens.utcnow", return_value=self.now)
        self.mock_clock = self.clock.start()
        self.addCleanup(self.clock.stop)

    async def test_tokens_are_hashed_bound_rotated_and_revoked(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        self.assertNotIn(tokens["access_token"], str(self.collection.docs))
        self.assertNotIn(tokens["refresh_token"], str(self.collection.docs))
        grant = await self.store.use_access(tokens["access_token"])
        self.assertEqual((grant["user_id"], grant["client_id"], grant["scope"]), ("user", "client", READ_SCOPE))
        self.assertEqual(
            (await self.store.find_refresh(token=tokens["refresh_token"], client_id="client"))["user_id"], "user"
        )
        self.assertIsNone(await self.store.find_refresh(token=tokens["refresh_token"], client_id="other"))
        self.assertIsNone(await self.store.refresh(token=tokens["refresh_token"], client_id="other"))
        rotated = await self.store.refresh(token=tokens["refresh_token"], client_id="client")
        self.assertIsNone(await self.store.refresh(token=tokens["refresh_token"], client_id="client"))
        self.assertIsNone(await self.store.use_access(tokens["access_token"]))
        self.assertEqual(self.collection.docs[0]["last_used_at"], self.now)
        self.assertIsNotNone(await self.store.use_access(rotated["access_token"]))
        self.assertTrue(await self.store.revoke(token=rotated["refresh_token"], client_id="client"))
        self.assertIsNone(await self.store.use_access(rotated["access_token"]))
        self.assertIsNone(await self.store.refresh(token=rotated["refresh_token"], client_id="client"))

    async def test_access_expires_without_extending_grant_on_refresh(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        self.mock_clock.return_value = self.now + ACCESS_LIFETIME
        self.assertIsNone(await self.store.use_access(tokens["access_token"]))
        rotated = await self.store.refresh(token=tokens["refresh_token"], client_id="client")
        self.assertEqual(self.collection.docs[0]["last_used_at"], self.now + ACCESS_LIFETIME)
        self.mock_clock.return_value = self.now + IDLE_LIFETIME + ACCESS_LIFETIME
        self.assertIsNone(await self.store.refresh(token=rotated["refresh_token"], client_id="client"))

    async def test_absolute_grant_expiry_applies_even_when_recently_used(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        self.collection.docs[0]["last_used_at"] = self.now + GRANT_LIFETIME - timedelta(seconds=1)
        self.mock_clock.return_value = self.now + GRANT_LIFETIME
        self.assertIsNone(await self.store.refresh(token=tokens["refresh_token"], client_id="client"))
