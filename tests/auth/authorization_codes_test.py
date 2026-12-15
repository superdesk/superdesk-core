import asyncio
import base64
import hashlib
import secrets
from datetime import timedelta

from superdesk.auth_server.authorization_codes import AuthorizationCodeStore
from superdesk.tests.async_case import IsolatedAsyncioTestCase
from superdesk.utc import utcnow


class CodeCollection:
    def __init__(self):
        self.docs = {}

    def with_options(self, *, write_concern):
        assert write_concern.document == {"w": "majority", "j": True}
        return self

    async def create_index(self, key, *, expireAfterSeconds):
        assert key == "expires_at"
        assert expireAfterSeconds == 0

    async def insert_one(self, doc):
        self.docs[doc["_id"]] = doc.copy()

    async def find_one_and_delete(self, query):
        doc = self.docs.get(query["_id"])
        if not doc or doc["expires_at"] <= query["expires_at"]["$gt"]:
            return None
        if any(doc[key] != query[key] for key in ("client_id", "redirect_uri", "code_challenge")):
            return None
        return self.docs.pop(query["_id"])


class AuthorizationCodeStoreTestCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = CodeCollection()
        self.store = AuthorizationCodeStore(self.collection)
        self.verifier = secrets.token_urlsafe(48)
        self.challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        self.request = {
            "client_id": "integration",
            "redirect_uri": "https://mcp.example/callback",
            "user_id": "user-1",
            "scope": "superdesk:read",
            "code_challenge": self.challenge,
        }

    async def test_bound_code_is_single_use_across_store_instances(self):
        code = await self.store.issue(**self.request)
        stored = next(iter(self.collection.docs.values()))
        self.assertNotIn(code, str(stored))
        arguments = {
            "code": code,
            "client_id": self.request["client_id"],
            "redirect_uri": self.request["redirect_uri"],
            "verifier": self.verifier,
        }
        other_worker = AuthorizationCodeStore(self.collection)
        results = await asyncio.gather(self.store.consume(**arguments), other_worker.consume(**arguments))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(next(result for result in results if result is not None)["user_id"], "user-1")

    async def test_invalid_binding_and_expiry_do_not_issue_a_grant(self):
        code = await self.store.issue(**self.request)
        arguments = {
            "code": code,
            "client_id": self.request["client_id"],
            "redirect_uri": self.request["redirect_uri"],
            "verifier": self.verifier,
        }
        for field, value in (
            ("code", "invalid"),
            ("client_id", "other"),
            ("redirect_uri", "https://other.example/callback"),
            ("verifier", secrets.token_urlsafe(48)),
            ("verifier", "too-short"),
        ):
            with self.subTest(field=field):
                self.assertIsNone(await self.store.consume(**{**arguments, field: value}))
        self.assertIsNotNone(await self.store.consume(**arguments))

        code = await self.store.issue(**self.request)
        arguments["code"] = code
        doc = next(iter(self.collection.docs.values()))
        doc["expires_at"] = utcnow() - timedelta(seconds=1)
        self.assertIsNone(await self.store.consume(**arguments))

    async def test_invalid_challenge_is_rejected(self):
        with self.assertRaises(ValueError):
            await self.store.issue(**{**self.request, "code_challenge": "plain"})
        self.assertFalse(self.collection.docs)

    async def test_incomplete_grant_is_rejected(self):
        for field in ("client_id", "redirect_uri", "user_id", "scope"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    await self.store.issue(**{**self.request, field: ""})
        self.assertFalse(self.collection.docs)
