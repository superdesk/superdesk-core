import asyncio
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from authlib.oauth2.rfc6749 import OAuth2Error
from werkzeug.datastructures import MultiDict

from superdesk.auth_server.authorization_transactions import (
    TRANSACTION_LIFETIME,
    AuthorizationRequest,
    AuthorizationTransactionStore,
    csrf_token,
    validate_authorization_request,
)
from superdesk.auth_server.quart_oauth2.client import OAuth2Client
from superdesk.tests.async_case import IsolatedAsyncioTestCase
from superdesk.utc import utcnow


class AuthorizationRequestValidationTestCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = OAuth2Client(
            {
                "_id": "client",
                "password": "hash",
                "client_type": "mcp",
                "scope": ["superdesk:read"],
                "redirect_uri": "https://mcp.example/callback",
            },
            auth_methods=["client_secret_basic"],
            allowed_scopes={"superdesk:read"},
        )
        self.parameters = {
            "client_id": "client",
            "response_type": "code",
            "redirect_uri": "https://mcp.example/callback",
            "scope": "superdesk:read",
            "state": "opaque-state",
            "code_challenge": "a" * 43,
            "code_challenge_method": "S256",
        }

    def query_client(self, client_id):
        return self.client if client_id == "client" else None

    async def test_accepts_only_registered_client_request(self):
        validated = validate_authorization_request(MultiDict(self.parameters), self.query_client)
        self.assertEqual((validated.client_id, validated.state), ("client", "opaque-state"))
        self.assertEqual(validated.code_challenge, "a" * 43)

    async def test_requested_scopes_must_be_a_unique_subset_of_the_registration(self):
        self.client.scope = ["superdesk:read", "superdesk:write", "superdesk:publish"]
        scope = "superdesk:read superdesk:write"
        request = validate_authorization_request(MultiDict({**self.parameters, "scope": scope}), self.query_client)
        self.assertEqual(request.scope, scope)
        for invalid in ("unsupported:read", "superdesk:read superdesk:read", "superdesk:read  superdesk:write"):
            with self.subTest(scope=invalid), self.assertRaises(OAuth2Error):
                validate_authorization_request(MultiDict({**self.parameters, "scope": invalid}), self.query_client)
        self.client.scope = ["superdesk:read"]
        with self.assertRaises(OAuth2Error):
            validate_authorization_request(MultiDict({**self.parameters, "scope": scope}), self.query_client)

    async def test_invalid_requests_never_produce_a_validated_transaction(self):
        for field, value, error in (
            ("client_id", "unknown", "invalid_client"),
            ("redirect_uri", "https://attacker.example", "invalid_request"),
            ("response_type", "token", "unsupported_response_type"),
            ("scope", "superdesk:read admin", "invalid_scope"),
            ("code_challenge", "short", "invalid_request"),
            ("code_challenge_method", "plain", "invalid_request"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(OAuth2Error) as raised:
                    validate_authorization_request(MultiDict({**self.parameters, field: value}), self.query_client)
                self.assertEqual(raised.exception.error, error)
        parameters = MultiDict([*self.parameters.items(), ("redirect_uri", "https://attacker.example")])
        with self.assertRaises(OAuth2Error) as raised:
            validate_authorization_request(parameters, self.query_client)
        self.assertEqual(raised.exception.error, "invalid_request")
        for field in ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method"):
            with self.subTest(missing=field):
                parameters = MultiDict((key, value) for key, value in self.parameters.items() if key != field)
                with self.assertRaises(OAuth2Error):
                    validate_authorization_request(parameters, self.query_client)
        self.client.client_type = "service"
        with self.assertRaises(OAuth2Error) as raised:
            validate_authorization_request(MultiDict(self.parameters), self.query_client)
        self.assertEqual(raised.exception.error, "unauthorized_client")


class TransactionCollection:
    def __init__(self):
        self.docs = {}

    def with_options(self, *, write_concern):
        assert write_concern.document == {"w": "majority", "j": True}
        return self

    async def create_index(self, key, *, expireAfterSeconds):
        assert key == "expires_at" and expireAfterSeconds == 0

    async def insert_one(self, doc):
        self.docs[doc["_id"]] = deepcopy(doc)

    def _find(self, query):
        doc = self.docs.get(query["_id"])
        if not doc:
            return None
        if any(doc[key] != value for key, value in query.items() if key != "expires_at"):
            return None
        return doc if doc["expires_at"] > query["expires_at"]["$gt"] else None

    async def find_one(self, query):
        return deepcopy(self._find(query))

    async def find_one_and_update(self, query, update, **kwargs):
        doc = self._find(query)
        if doc is None:
            return None
        doc.update(update["$set"])
        return deepcopy(doc)

    async def find_one_and_delete(self, query):
        doc = self._find(query)
        return None if doc is None else self.docs.pop(doc["_id"])


class AuthorizationTransactionTestCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = TransactionCollection()
        self.store = AuthorizationTransactionStore(self.collection)
        self.now = utcnow()
        clock = patch("superdesk.auth_server.authorization_transactions.utcnow", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.authorization = AuthorizationRequest(
            client_id="client",
            redirect_uri="https://mcp.example/callback",
            scope="superdesk:read",
            code_challenge="a" * 43,
            state="client-state",
        )
        self.transaction_id, self.browser_secret = await self.store.create(self.authorization)
        self.binding = {"transaction_id": self.transaction_id, "browser_secret": self.browser_secret}
        self.login_csrf = csrf_token(**self.binding, purpose="login")
        self.consent_csrf = csrf_token(**self.binding, purpose="consent")

    async def test_login_and_consent_are_bound_and_single_use(self):
        stored = next(iter(self.collection.docs.values()))
        self.assertNotIn(self.transaction_id, str(stored))
        self.assertNotIn(self.browser_secret, str(stored))
        self.assertIsNone(await self.store.consume(**self.binding, csrf=self.consent_csrf, user_id="user"))
        self.assertIsNone(await self.store.authenticate(**self.binding, csrf=self.consent_csrf, user_id="user"))
        result = await self.store.authenticate(**self.binding, csrf=self.login_csrf, user_id="user")
        self.assertEqual(result["user_id"], "user")
        self.assertIsNone(await self.store.authenticate(**self.binding, csrf=self.login_csrf, user_id="other"))
        self.assertIsNone(await self.store.consume(**self.binding, csrf=self.consent_csrf, user_id="other"))
        other_worker = AuthorizationTransactionStore(self.collection)
        results = await asyncio.gather(
            self.store.consume(**self.binding, csrf=self.consent_csrf, user_id="user"),
            other_worker.consume(**self.binding, csrf=self.consent_csrf, user_id="user"),
        )
        self.assertEqual(sum(result is not None for result in results), 1)
        result = next(result for result in results if result is not None)
        self.assertEqual((result["client_id"], result["state"]), ("client", "client-state"))

    async def test_saml_authentication_requires_browser_binding_and_is_single_use(self):
        import hashlib

        browser_hash = hashlib.sha256(self.browser_secret.encode("ascii")).hexdigest()
        self.assertIsNone(
            await self.store.authenticate_saml(transaction_id=self.transaction_id, browser_hash="a" * 64, user_id="u1")
        )
        result = await self.store.authenticate_saml(
            transaction_id=self.transaction_id, browser_hash=browser_hash, user_id="u1"
        )
        self.assertEqual(result["user_id"], "u1")
        self.assertIsNone(
            await self.store.authenticate_saml(
                transaction_id=self.transaction_id, browser_hash=browser_hash, user_id="u2"
            )
        )

    async def test_wrong_browser_and_expired_transactions_fail(self):
        _, other_secret = await self.store.create(self.authorization)
        self.assertIsNone(await self.store.find(transaction_id=self.transaction_id, browser_secret=other_secret))
        self.assertIsNone(
            await self.store.authenticate(
                transaction_id=self.transaction_id, browser_secret=other_secret, csrf=self.login_csrf, user_id="user"
            )
        )
        self.assertIsNone(await self.store.authenticate(**self.binding, csrf="invalid", user_id="user"))
        self.assertIsNone(await self.store.authenticate(**self.binding, csrf="\u00e9", user_id="user"))
        self.clock.return_value = self.now + TRANSACTION_LIFETIME
        self.assertIsNone(await self.store.find(**self.binding))
        self.assertIsNone(await self.store.authenticate(**self.binding, csrf=self.login_csrf, user_id="user"))

    async def test_expiry_applies_after_authentication(self):
        await self.store.authenticate(**self.binding, csrf=self.login_csrf, user_id="user")
        self.clock.return_value = self.now + TRANSACTION_LIFETIME + timedelta(seconds=1)
        self.assertIsNone(await self.store.consume(**self.binding, csrf=self.consent_csrf, user_id="user"))

    async def test_malformed_binding_fails_closed(self):
        self.assertIsNone(await self.store.find(transaction_id="bad", browser_secret=self.browser_secret))
        self.assertIsNone(
            await self.store.authenticate(
                transaction_id="bad", browser_secret=self.browser_secret, csrf="", user_id="u"
            )
        )

    async def test_create_rejects_unsupported_scope_and_challenge(self):
        for scope, challenge in (("other", "a" * 43), ("superdesk:read", "plain")):
            with self.subTest(scope=scope, challenge=challenge):
                with self.assertRaises(ValueError):
                    await self.store.create(
                        AuthorizationRequest("client", "https://mcp.example/callback", scope, challenge, "state")
                    )
