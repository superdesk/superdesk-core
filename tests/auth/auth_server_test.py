from base64 import b64encode
import subprocess
import sys
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import bcrypt
from authlib.oauth2.rfc6749 import InvalidGrantError, grants
from pydantic import ValidationError
from quart import Quart, request

from superdesk.auth_server.authorization_codes import AuthorizationCodeStore, _challenge_for
from superdesk.auth_server.authorization_transactions import (
    AuthorizationRequest,
    AuthorizationTransactionStore,
    csrf_token,
)
from superdesk.auth_server.delegated_tokens import DelegatedTokenStore
from superdesk.auth_server.oauth2 import SuperdeskOAuth2Server
from superdesk.auth_server.quart_oauth2.authorization_server import (
    QuartAuthorizationServer,
)
from superdesk.auth_server.quart_oauth2.client import OAuth2Client
from superdesk.tests import AsyncFlaskTestCase
from superdesk.tests.async_case import IsolatedAsyncioTestCase
from superdesk.types import AuthServerClientResource
from tests.auth.authorization_codes_test import CodeCollection
from tests.auth.authorization_transactions_test import TransactionCollection


class AuthServerCommandRegistrationTestCase(TestCase):
    def test_auth_server_module_registers_client_commands(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import superdesk.auth_server.module; "
                "from superdesk.commands import cli; "
                "assert 'auth_server:register_client' in cli.commands",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class AuthServerTestCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = Quart(__name__)
        self.app.testing = True
        self.app.config["OAUTH2_ACCESS_TOKEN_GENERATOR"] = lambda **kwargs: "test-token"
        client = OAuth2Client(
            {"_id": "test-client", "password": bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode(), "scope": []},
            auth_methods=["client_secret_basic"],
            allowed_scopes=set(),
        )
        self.server = QuartAuthorizationServer(
            query_client=lambda client_id: client if client_id == client.client_id else None,
            save_token=lambda token, req: None,
        )
        self.server.init_app(self.app)
        self.server.register_grant(grants.ClientCredentialsGrant)

        @self.app.post("/token")
        async def token():
            self.assertEqual(request.scheme, "https")
            return await self.server.create_token_response()

    async def test_client_credentials(self):
        client = self.app.test_client()
        for secret, expected_status in (("secret", 200), ("incorrect", 401)):
            with self.subTest(secret=secret):
                credentials = b64encode(f"test-client:{secret}".encode()).decode()
                response = await client.post(
                    "/token",
                    form={"grant_type": "client_credentials"},
                    headers={"Authorization": f"Basic {credentials}"},
                    scheme="https",
                )
                self.assertEqual(response.status_code, expected_status)
                data = await response.get_json()
                if expected_status == 200:
                    self.assertEqual(data["access_token"], "test-token")
                else:
                    self.assertEqual(data["error"], "invalid_client")
                    self.assertNotIn("access_token", data)

    async def test_unsupported_grant_type(self):
        response = await self.app.test_client().post("/token", form={"grant_type": "unsupported"}, scheme="https")
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await response.get_json())["error"], "unsupported_grant_type")

    async def test_mcp_client_cannot_use_client_credentials(self):
        client = OAuth2Client(
            {
                "_id": "test-client",
                "password": bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode(),
                "scope": ["superdesk:read"],
                "client_type": "mcp",
                "redirect_uri": "https://mcp.example/callback",
            },
            auth_methods=["client_secret_basic"],
            allowed_scopes={"superdesk:read"},
        )
        self.server._query_client = lambda client_id: client if client_id == client.client_id else None
        credentials = b64encode(b"test-client:secret").decode()
        response = await self.app.test_client().post(
            "/token",
            form={"grant_type": "client_credentials"},
            headers={"Authorization": f"Basic {credentials}"},
            scheme="https",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await response.get_json())["error"], "unauthorized_client")

    async def test_request_preserves_multiple_values(self):
        async with self.app.test_request_context(
            "/token?scope=one&scope=two",
            method="POST",
            form={"scope": "three"},
            scheme="https",
        ):
            self.assertEqual(request.scheme, "https")
            oauth_request = await self.server.create_oauth2_request(request)
            self.assertEqual(oauth_request.datalist["scope"], ["one", "two", "three"])
            if hasattr(oauth_request, "payload"):
                self.assertEqual(oauth_request.payload.datalist["scope"], ["one", "two", "three"])

    async def test_json_request_preserves_data_and_headers(self):
        async with self.app.test_request_context(
            "/token",
            method="POST",
            json={"token": "test-token"},
            headers={"X-Test": "value"},
            scheme="https",
        ):
            self.assertEqual(request.scheme, "https")
            oauth_request = await self.server.create_json_request(request)
            self.assertEqual(oauth_request.data, {"token": "test-token"})
            self.assertEqual(oauth_request.headers["X-Test"], "value")
            if hasattr(oauth_request, "payload"):
                self.assertEqual(oauth_request.payload.data, {"token": "test-token"})


class DelegatedClientTestCase(TestCase):
    def test_client_types_keep_separate_scopes(self):
        service = AuthServerClientResource(name="service", scope=["ARCHIVE_READ"])
        mcp = AuthServerClientResource(
            name="mcp", client_type="mcp", scope=["superdesk:read"], redirect_uri="https://mcp.example/callback"
        )
        self.assertEqual(service.client_type, "service")
        self.assertEqual(mcp.client_type, "mcp")
        multiple = AuthServerClientResource(
            name="multiple",
            client_type="mcp",
            scope=["superdesk:read", "superdesk:write", "superdesk:publish"],
            redirect_uri="https://mcp.example/callback",
        )
        self.assertEqual(set(multiple.scope), {"superdesk:read", "superdesk:write", "superdesk:publish"})
        for values in (
            {"scope": ["superdesk:read"]},
            {"scope": ["ARCHIVE_READ"], "redirect_uri": "https://mcp.example/callback"},
            {"scope": ["ARCHIVE_READ"], "client_type": "mcp", "redirect_uri": "https://mcp.example/callback"},
            {"scope": ["superdesk:read"], "client_type": "mcp"},
            {"scope": ["unsupported:read"], "client_type": "mcp", "redirect_uri": "https://mcp.example/callback"},
            {
                "scope": ["ARCHIVE_READ", "superdesk:write"],
                "client_type": "mcp",
                "redirect_uri": "https://mcp.example/callback",
            },
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                AuthServerClientResource(name="invalid", **values)

    def test_redirect_uri_requires_https_except_loopback(self):
        for uri in (
            "http://example.com/callback",
            "https://user:pass@example.com/callback",
            "https://example.com/callback#fragment",
            "https://example.com/\ncallback",
            "https://example.com:invalid/callback",
        ):
            with self.subTest(uri=uri), self.assertRaises(ValidationError):
                AuthServerClientResource(name="invalid", client_type="mcp", scope=["superdesk:read"], redirect_uri=uri)
        for uri in ("https://mcp.example/callback", "http://localhost:8000/callback"):
            with self.subTest(uri=uri):
                client = AuthServerClientResource(
                    name="valid", client_type="mcp", scope=["superdesk:read"], redirect_uri=uri
                )
                self.assertEqual(client.redirect_uri, uri)

    def test_mcp_client_checks_redirect_and_grant_type(self):
        client = OAuth2Client(
            {
                "_id": "test-client",
                "password": "hash",
                "scope": ["superdesk:read"],
                "client_type": "mcp",
                "redirect_uri": "https://mcp.example/callback",
            },
            auth_methods=["client_secret_basic"],
            allowed_scopes={"superdesk:read"},
        )
        self.assertTrue(client.check_grant_type("authorization_code"))
        self.assertTrue(client.check_grant_type("refresh_token"))
        self.assertFalse(client.check_grant_type("client_credentials"))
        self.assertTrue(client.check_redirect_uri("https://mcp.example/callback"))
        self.assertFalse(client.check_redirect_uri("https://mcp.example/callback/"))


class DelegatedTokenEndpointTestCase(AsyncFlaskTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.oauth_app = Quart(__name__)
        self.oauth_app.testing = True
        self.oauth_app.config["OAUTH2_ACCESS_TOKEN_GENERATOR"] = lambda **kwargs: "service-token"
        self.endpoint = SuperdeskOAuth2Server("token")
        self.client = OAuth2Client(
            {
                "_id": "test-client",
                "password": bcrypt.hashpw(b"secret", bcrypt.gensalt()).decode(),
                "scope": ["superdesk:read"],
                "client_type": "mcp",
                "redirect_uri": "https://mcp.example/callback",
            },
            auth_methods=["client_secret_basic"],
            allowed_scopes={"superdesk:read"},
        )
        self.endpoint.server._query_client = lambda client_id: self.client if client_id == "test-client" else None
        self.endpoint.server.init_app(self.oauth_app)
        self.codes = AuthorizationCodeStore(CodeCollection())
        self.token_collection = self.app.data.mongo_async.pymongo(prefix="MONGO").db["auth_server_delegated_grants"]
        self.tokens = DelegatedTokenStore(self.token_collection)
        self.transactions = AuthorizationTransactionStore(TransactionCollection())
        self.endpoint.code_store = lambda: self.codes
        self.endpoint.token_store = lambda: self.tokens
        self.endpoint.transaction_store = lambda: self.transactions
        self.endpoint.query_client = lambda client_id: self.client if client_id == "test-client" else None
        self.endpoint.user_is_active = AsyncMock(return_value=True)

        @self.oauth_app.post("/token")
        async def token():
            return await self.endpoint.issue_token_endpoint(None)

        @self.oauth_app.post("/revoke")
        async def revoke():
            return await self.endpoint.revoke_token_endpoint(None)

        @self.oauth_app.post("/context")
        async def context():
            return await self.endpoint.authorization_context_endpoint(None)

        self.headers = {"Authorization": "Basic " + b64encode(b"test-client:secret").decode()}
        self.verifier = "x" * 43
        self.code = await self.codes.issue(
            client_id="test-client",
            redirect_uri="https://mcp.example/callback",
            user_id="507f1f77bcf86cd799439011",
            scope="superdesk:read",
            code_challenge=_challenge_for(self.verifier),
        )
        self.form = {
            "grant_type": "authorization_code",
            "code": self.code,
            "redirect_uri": "https://mcp.example/callback",
            "code_verifier": self.verifier,
        }

    async def test_authorization_context_requires_client_and_is_bound_to_request(self):
        client = self.oauth_app.test_client()
        form = {
            "redirect_uri": "https://mcp.example/callback",
            "state": "s" * 43,
            "code_challenge": _challenge_for(self.verifier),
            "scope": "superdesk:read",
            "client_name": "VS Code",
            "client_redirect_uri": "http://localhost:1234/callback",
        }
        response = await client.post("/context", form=form, scheme="https")
        self.assertEqual(response.status_code, 401)
        response = await client.post("/context", form=form, headers=self.headers, scheme="https")
        self.assertEqual(response.status_code, 200)
        context = (await response.get_json())["context"]
        authorization = AuthorizationRequest(
            "test-client", form["redirect_uri"], "superdesk:read", form["code_challenge"], form["state"]
        )
        changed = AuthorizationRequest(
            "test-client", form["redirect_uri"], "superdesk:read", form["code_challenge"], "a" * 43
        )
        self.assertIsNone(await self.transactions.consume_context(context, changed))
        changed_challenge = AuthorizationRequest(
            "test-client", form["redirect_uri"], "superdesk:read", "a" * 43, form["state"]
        )
        self.assertIsNone(await self.transactions.consume_context(context, changed_challenge))
        changed_scope = AuthorizationRequest(
            "test-client", form["redirect_uri"], "superdesk:write", form["code_challenge"], form["state"]
        )
        self.assertIsNone(await self.transactions.consume_context(context, changed_scope))
        stored = await self.transactions.consume_context(context, authorization)
        self.assertEqual(stored["client_name"], "VS Code")
        self.assertEqual(stored["client_redirect_uri"], form["client_redirect_uri"])
        self.assertIsNone(await self.transactions.consume_context(context, authorization))

    async def authenticated_transaction(self):
        authorization = AuthorizationRequest(
            client_id="test-client",
            redirect_uri="https://mcp.example/callback",
            scope="superdesk:read",
            code_challenge=_challenge_for(self.verifier),
            state="client-state",
        )
        transaction_id, browser_secret = await self.transactions.create(authorization)
        binding = {"transaction_id": transaction_id, "browser_secret": browser_secret}
        await self.transactions.authenticate(
            **binding,
            csrf=csrf_token(**binding, purpose="login"),
            user_id="507f1f77bcf86cd799439011",
        )
        return {**binding, "csrf": csrf_token(**binding, purpose="consent")}

    async def test_consent_issues_bound_code_once_and_exchanges_it(self):
        binding = await self.authenticated_transaction()
        transaction, code = await self.endpoint.finish_authorization(**binding, approved=True)
        self.assertEqual(transaction["state"], "client-state")
        self.assertIsNotNone(code)
        with self.assertRaises(InvalidGrantError):
            await self.endpoint.finish_authorization(**binding, approved=True)
        response = await self.oauth_app.test_client().post(
            "/token", form={**self.form, "code": code}, headers=self.headers, scheme="https"
        )
        self.assertEqual(response.status_code, 200)

    async def test_denial_and_changed_user_or_client_cannot_issue_code(self):
        binding = await self.authenticated_transaction()
        self.endpoint.user_is_active.return_value = False
        with self.assertRaises(InvalidGrantError):
            await self.endpoint.finish_authorization(**binding, approved=True)
        self.endpoint.user_is_active.return_value = True
        self.client.redirect_uri = "https://other.example/callback"
        with self.assertRaises(InvalidGrantError):
            await self.endpoint.finish_authorization(**binding, approved=True)
        self.client.redirect_uri = "https://mcp.example/callback"
        with self.assertRaises(InvalidGrantError):
            await self.endpoint.finish_authorization(**{**binding, "csrf": "bad"}, approved=True)
        transaction, code = await self.endpoint.finish_authorization(**binding, approved=False)
        self.assertEqual(transaction["state"], "client-state")
        self.assertIsNone(code)
        with self.assertRaises(InvalidGrantError):
            await self.endpoint.finish_authorization(**binding, approved=True)

    async def test_code_exchange_refresh_and_replay(self):
        client = self.oauth_app.test_client()
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        tokens = await response.get_json()
        self.assertEqual(
            (tokens["token_type"], tokens["scope"], tokens["expires_in"]), ("Bearer", "superdesk:read", 900)
        )
        replay = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        self.assertEqual((await replay.get_json())["error"], "invalid_grant")

        refresh_form = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
        refreshed = await client.post("/token", form=refresh_form, headers=self.headers, scheme="https")
        self.assertEqual(refreshed.status_code, 200)
        refreshed_tokens = await refreshed.get_json()
        self.assertNotEqual(refreshed_tokens["refresh_token"], tokens["refresh_token"])
        replay = await client.post("/token", form=refresh_form, headers=self.headers, scheme="https")
        self.assertEqual((await replay.get_json())["error"], "invalid_grant")
        self.assertIsNone(await self.tokens.use_access(refreshed_tokens["access_token"]))

    async def test_wrong_pkce_client_secret_and_redirect_are_rejected(self):
        client = self.oauth_app.test_client()
        for form, headers, error in (
            ({**self.form, "code_verifier": "y" * 43}, self.headers, "invalid_grant"),
            ({**self.form, "redirect_uri": "https://other.example/callback"}, self.headers, "invalid_grant"),
            (self.form, {"Authorization": "Basic " + b64encode(b"test-client:wrong").decode()}, "invalid_client"),
            ({**self.form, "client_secret": ""}, self.headers, "invalid_request"),
        ):
            with self.subTest(error=error):
                response = await client.post("/token", form=form, headers=headers, scheme="https")
                self.assertEqual((await response.get_json())["error"], error)
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        self.assertEqual(response.status_code, 200)

    async def test_disabled_user_and_duplicate_parameter_are_rejected(self):
        client = self.oauth_app.test_client()
        form = urlencode([*self.form.items(), ("code", self.code)])
        headers = {**self.headers, "Content-Type": "application/x-www-form-urlencoded"}
        response = await client.post("/token", data=form, headers=headers, scheme="https")
        self.assertEqual((await response.get_json())["error"], "invalid_request")
        self.endpoint.user_is_active.return_value = False
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        self.assertEqual((await response.get_json())["error"], "invalid_grant")

    async def test_scope_escalation_and_inactive_refresh_are_rejected(self):
        client = self.oauth_app.test_client()
        response = await client.post(
            "/token", form={**self.form, "scope": "superdesk:read admin"}, headers=self.headers, scheme="https"
        )
        self.assertEqual((await response.get_json())["error"], "invalid_scope")
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        tokens = await response.get_json()
        self.endpoint.user_is_active.return_value = False
        refresh_form = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
        response = await client.post("/token", form=refresh_form, headers=self.headers, scheme="https")
        self.assertEqual((await response.get_json())["error"], "invalid_grant")

    async def test_changed_client_scope_cannot_exchange_or_refresh(self):
        client = self.oauth_app.test_client()
        self.client.scope = []
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        self.assertEqual((await response.get_json())["error"], "invalid_grant")
        self.code = await self.codes.issue(
            client_id="test-client",
            redirect_uri="https://mcp.example/callback",
            user_id="507f1f77bcf86cd799439011",
            scope="superdesk:read",
            code_challenge=_challenge_for(self.verifier),
        )
        self.form["code"] = self.code
        self.client.scope = ["superdesk:read"]
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        tokens = await response.get_json()
        self.client.scope = []
        response = await client.post(
            "/token",
            form={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            headers=self.headers,
            scheme="https",
        )
        self.assertEqual((await response.get_json())["error"], "invalid_grant")

    async def test_refresh_cannot_gain_newly_registered_scopes(self):
        client = self.oauth_app.test_client()
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        tokens = await response.get_json()
        self.client.scope = ["superdesk:read", "superdesk:write"]
        refresh_form = {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "scope": "superdesk:read superdesk:write",
        }
        response = await client.post("/token", form=refresh_form, headers=self.headers, scheme="https")
        self.assertEqual((await response.get_json())["error"], "invalid_grant")
        refresh_form["scope"] = "superdesk:read"
        response = await client.post("/token", form=refresh_form, headers=self.headers, scheme="https")
        self.assertEqual((await response.get_json())["scope"], "superdesk:read")

    async def test_multiple_scopes_survive_consent_exchange_and_refresh(self):
        scope = "superdesk:read superdesk:write superdesk:publish"
        self.client.scope = scope.split(" ")
        authorization = AuthorizationRequest(
            client_id="test-client",
            redirect_uri="https://mcp.example/callback",
            scope=scope,
            code_challenge=_challenge_for(self.verifier),
            state="client-state",
        )
        transaction_id, browser_secret = await self.transactions.create(authorization)
        binding = {"transaction_id": transaction_id, "browser_secret": browser_secret}
        await self.transactions.authenticate(
            **binding, csrf=csrf_token(**binding, purpose="login"), user_id="507f1f77bcf86cd799439011"
        )
        _, code = await self.endpoint.finish_authorization(
            **binding, csrf=csrf_token(**binding, purpose="consent"), approved=True
        )
        client = self.oauth_app.test_client()
        response = await client.post("/token", form={**self.form, "code": code}, headers=self.headers, scheme="https")
        tokens = await response.get_json()
        self.assertEqual(tokens["scope"], scope)
        response = await client.post(
            "/token",
            form={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            headers=self.headers,
            scheme="https",
        )
        self.assertEqual((await response.get_json())["scope"], scope)

    async def test_revocation_invalidates_grant_and_is_idempotent(self):
        client = self.oauth_app.test_client()
        response = await client.post("/token", form=self.form, headers=self.headers, scheme="https")
        tokens = await response.get_json()
        for token in (tokens["refresh_token"], tokens["refresh_token"], "unknown"):
            response = await client.post("/revoke", form={"token": token}, headers=self.headers, scheme="https")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIsNone(await self.tokens.use_access(tokens["access_token"]))
        response = await client.post(
            "/token",
            form={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
            headers=self.headers,
            scheme="https",
        )
        self.assertEqual((await response.get_json())["error"], "invalid_grant")

    async def test_revocation_requires_authentication_and_does_not_revoke_another_client(self):
        client = self.oauth_app.test_client()
        other = await self.tokens.issue(client_id="other", user_id="user", scope="superdesk:read")
        response = await client.post(
            "/revoke", form={"token": other["access_token"]}, headers=self.headers, scheme="https"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(await self.tokens.use_access(other["access_token"]))
        response = await client.post("/revoke", form={"token": other["access_token"]}, scheme="https")
        self.assertEqual((await response.get_json())["error"], "invalid_client")
        response = await client.post(
            "/revoke",
            data=urlencode([("token", "one"), ("token", "two")]),
            headers={**self.headers, "Content-Type": "application/x-www-form-urlencoded"},
            scheme="https",
        )
        self.assertEqual((await response.get_json())["error"], "invalid_request")

    async def test_existing_client_credentials_are_dispatched(self):
        self.endpoint.server.register_grant(grants.ClientCredentialsGrant)
        self.client.client_type = "service"
        response = await self.oauth_app.test_client().post(
            "/token", form={"grant_type": "client_credentials"}, headers=self.headers, scheme="https"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await response.get_json())["access_token"], "service-token")

    async def test_user_lookup_checks_current_account_state(self):
        lookup = AsyncMock()
        with patch("superdesk.auth_server.oauth2.UsersResourceModel.get_service") as service:
            service.return_value.find_by_id_raw = lookup
            server = SuperdeskOAuth2Server("other-token")
            for user, active in (
                ({"is_active": True}, True),
                ({"is_active": False}, False),
                ({"is_active": True, "is_enabled": False}, False),
                (None, False),
            ):
                lookup.return_value = user
                self.assertEqual(await server.user_is_active("507f1f77bcf86cd799439011"), active)
            self.assertFalse(await server.user_is_active(None))
            self.assertFalse(await server.user_is_active("invalid"))
            self.assertEqual(lookup.await_count, 4)
