import hashlib
from datetime import timedelta
from unittest.mock import patch

from superdesk.auth_server.delegated_tokens import (
    ACCESS_LIFETIME,
    GRANT_LIFETIME,
    IDLE_LIFETIME,
    DelegatedTokenStore,
)
from superdesk.auth_server.delegated_scopes import READ_SCOPE
from superdesk.tests import AsyncFlaskTestCase
from superdesk.utc import utcnow


class DelegatedTokenStoreTestCase(AsyncFlaskTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.collection = self.app.data.mongo_async.pymongo(prefix="MONGO").db["auth_server_delegated_grants"]
        self.store = DelegatedTokenStore(self.collection)
        self.now = utcnow()
        self.clock = patch("superdesk.auth_server.delegated_tokens.utcnow", return_value=self.now)
        self.mock_clock = self.clock.start()
        self.addCleanup(self.clock.stop)

    async def test_tokens_are_hashed_bound_rotated_and_revoked(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        stored = await self.collection.find_one({"client_id": "client"})
        self.assertNotIn(tokens["access_token"], str(stored))
        self.assertNotIn(tokens["refresh_token"], str(stored))
        grant = await self.store.use_access(tokens["access_token"])
        self.assertEqual((grant["user_id"], grant["client_id"], grant["scope"]), ("user", "client", READ_SCOPE))
        self.assertEqual(
            (await self.store.find_refresh(token=tokens["refresh_token"], client_id="client"))["user_id"], "user"
        )
        self.assertIsNone(await self.store.find_refresh(token=tokens["refresh_token"], client_id="other"))
        self.assertIsNone(await self.store.refresh(token=tokens["refresh_token"], client_id="other"))
        rotated = await self.store.refresh(token=tokens["refresh_token"], client_id="client")
        stored = await self.collection.find_one({"client_id": "client"})
        self.assertEqual(stored["used_refresh_hashes"], [hashlib.sha256(tokens["refresh_token"].encode()).hexdigest()])
        self.assertIsNone(await self.store.refresh(token=tokens["refresh_token"], client_id="client"))
        self.assertIsNone(await self.store.use_access(tokens["access_token"]))
        self.assertEqual(stored["last_used_at"], self.now)
        self.assertIsNone(await self.store.use_access(rotated["access_token"]))
        self.assertIsNone(await self.store.refresh(token=rotated["refresh_token"], client_id="client"))

    async def test_find_refresh_reuse_revokes_the_rotated_grant(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        rotated = await self.store.refresh(token=tokens["refresh_token"], client_id="client")
        self.assertIsNone(await self.store.find_refresh(token=tokens["refresh_token"], client_id="client"))
        self.assertIsNone(await self.store.use_access(rotated["access_token"]))
        self.assertIsNone(await self.store.refresh(token=rotated["refresh_token"], client_id="client"))

    async def test_revocation_by_current_refresh_token(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        rotated = await self.store.refresh(token=tokens["refresh_token"], client_id="client")
        self.assertTrue(await self.store.revoke(token=rotated["refresh_token"], client_id="client"))
        self.assertIsNone(await self.store.use_access(rotated["access_token"]))
        self.assertIsNone(await self.store.refresh(token=rotated["refresh_token"], client_id="client"))

    async def test_access_expires_without_extending_grant_on_refresh(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        self.mock_clock.return_value = self.now + ACCESS_LIFETIME
        self.assertIsNone(await self.store.use_access(tokens["access_token"]))
        rotated = await self.store.refresh(token=tokens["refresh_token"], client_id="client")
        stored = await self.collection.find_one({"client_id": "client"})
        self.assertEqual(stored["last_used_at"], self.now + ACCESS_LIFETIME)
        self.mock_clock.return_value = self.now + IDLE_LIFETIME + ACCESS_LIFETIME
        self.assertIsNone(await self.store.refresh(token=rotated["refresh_token"], client_id="client"))

    async def test_absolute_grant_expiry_applies_even_when_recently_used(self):
        tokens = await self.store.issue(client_id="client", user_id="user", scope=READ_SCOPE)
        await self.collection.update_one(
            {"client_id": "client"}, {"$set": {"last_used_at": self.now + GRANT_LIFETIME - timedelta(seconds=1)}}
        )
        self.mock_clock.return_value = self.now + GRANT_LIFETIME
        self.assertIsNone(await self.store.refresh(token=tokens["refresh_token"], client_id="client"))
