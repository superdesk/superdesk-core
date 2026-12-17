import re
from html import unescape
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from urllib.parse import parse_qs, urlsplit

from quart import Quart

from apps.auth.errors import CredentialsAuthError, PasswordExpiredError
from superdesk.auth_server.authorization_codes import AuthorizationCodeStore, _challenge_for
from superdesk.auth_server.authorization_transactions import AuthorizationRequest, AuthorizationTransactionStore
from superdesk.auth_server.oauth2 import SuperdeskOAuth2Server
from superdesk.auth_server.quart_oauth2.client import OAuth2Client
from superdesk.tests.async_case import IsolatedAsyncioTestCase
from tests.auth.authorization_codes_test import CodeCollection
from tests.auth.authorization_transactions_test import TransactionCollection


class AuthorizationBrowserTestCase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        templates = Path(__file__).resolve().parents[2] / "superdesk" / "templates"
        self.app = Quart(__name__, template_folder=str(templates))
        self.app.secret_key = "test-session-secret"
        self.app.testing = True
        self.endpoint = SuperdeskOAuth2Server("token")
        self.endpoint.server.init_app(self.app)
        self.oauth_client = OAuth2Client(
            {
                "_id": "integration",
                "name": "<Test integration>",
                "password": "hash",
                "scope": ["superdesk:read"],
                "client_type": "mcp",
                "redirect_uri": "https://mcp.example/callback?existing=1",
            },
            auth_methods=["client_secret_basic"],
            allowed_scopes={"superdesk:read"},
        )
        self.endpoint.query_client = lambda client_id: self.oauth_client if client_id == "integration" else None
        self.transactions = AuthorizationTransactionStore(TransactionCollection())
        self.codes = AuthorizationCodeStore(CodeCollection())
        self.endpoint.transaction_store = lambda: self.transactions
        self.endpoint.code_store = lambda: self.codes
        self.endpoint.user_is_active = AsyncMock(return_value=True)
        self.endpoint.authenticate_password = AsyncMock(
            return_value={"_id": "507f1f77bcf86cd799439011", "username": "editor", "is_active": True}
        )
        service_patch = patch("superdesk.auth_server.oauth2.UsersResourceModel.get_service")
        self.user_service = service_patch.start().return_value
        self.user_service.find_by_id_raw = AsyncMock(return_value={"username": "editor", "is_active": True})
        self.addCleanup(service_patch.stop)

        @self.app.route("/authorize", methods=["GET", "POST"])
        async def authorize():
            return await self.endpoint.authorize_endpoint(None)

        self.verifier = "x" * 43
        self.query = {
            "response_type": "code",
            "client_id": "integration",
            "redirect_uri": "https://mcp.example/callback?existing=1",
            "scope": "superdesk:read",
            "state": "opaque-state",
            "code_challenge": _challenge_for(self.verifier),
            "code_challenge_method": "S256",
        }

    @staticmethod
    async def csrf(response):
        html = await response.get_data(as_text=True)
        match = re.search(r'name="csrf" value="([a-f0-9]+)"', html)
        assert match
        return match.group(1)

    async def callback(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        body = await response.get_data(as_text=True)
        match = re.search(r'<a id="continue" href="([^"]+)">', body)
        self.assertIsNotNone(match)
        script = re.search(r'<script nonce="([^"]+)">', body)
        self.assertIsNotNone(script)
        policy = response.headers["Content-Security-Policy"]
        self.assertIn("form-action 'self'", policy)
        self.assertIn(f"script-src 'nonce-{script.group(1)}'", policy)
        self.assertIn('window.location.replace(document.getElementById("continue").href)', body)
        return urlsplit(unescape(match.group(1)))

    async def begin(self, client):
        context = await self.transactions.create_context(
            AuthorizationRequest(
                self.query["client_id"],
                self.query["redirect_uri"],
                self.query["scope"],
                self.query["code_challenge"],
                self.query["state"],
            ),
            "<Test app>",
            "https://app.example/callback",
        )
        response = await client.get("/authorize", query_string={**self.query, "context": context}, scheme="https")
        self.assertEqual(response.status_code, 302)
        location = response.headers["Location"]
        response = await client.get(location, scheme="https")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        page = await response.get_data(as_text=True)
        self.assertIn("&lt;Test integration&gt;", page)
        nonce = re.search(r'<style nonce="([^"]+)">', page)
        self.assertIsNotNone(nonce)
        self.assertIn(f"style-src 'nonce-{nonce.group(1)}'", response.headers["Content-Security-Policy"])
        self.assertIn("form-action 'self'", response.headers["Content-Security-Policy"])
        return location, await self.csrf(response)

    async def test_login_consent_and_code_are_bound_to_browser(self):
        client = self.app.test_client()
        location, login_csrf = await self.begin(client)
        response = await self.app.test_client().get(location, scheme="https")
        self.assertEqual(response.status_code, 400)
        response = await client.post(
            location,
            form={"action": "login", "csrf": "bad", "username": "editor", "password": "password"},
            scheme="https",
        )
        self.assertEqual(response.status_code, 400)
        self.endpoint.authenticate_password.assert_not_awaited()
        response = await client.post(
            location,
            form={"action": "login", "csrf": login_csrf, "username": "editor", "password": "password"},
            scheme="https",
        )
        self.assertEqual(response.status_code, 200)
        consent = await response.get_data(as_text=True)
        nonce = re.search(r'<style nonce="([^"]+)">', consent)
        self.assertIsNotNone(nonce)
        self.assertIn(f"style-src 'nonce-{nonce.group(1)}'", response.headers["Content-Security-Policy"])
        self.assertIn("Signed in as editor", consent)
        self.assertIn("superdesk:read", consent)
        self.assertIn("&lt;Test app&gt;", consent)
        self.assertIn("https://app.example/callback", consent)
        self.assertIn("self-reported, not verified", consent)
        self.assertIn("Your normal permissions still apply", consent)
        consent_csrf = await self.csrf(response)
        response = await client.post(location, form={"action": "allow", "csrf": consent_csrf}, scheme="https")
        callback = await self.callback(response)
        query = parse_qs(callback.query)
        self.assertEqual(
            (callback.hostname, query["state"], query["existing"]), ("mcp.example", ["opaque-state"], ["1"])
        )
        grant = await self.codes.consume(
            code=query["code"][0],
            client_id="integration",
            redirect_uri=self.query["redirect_uri"],
            verifier=self.verifier,
        )
        self.assertEqual(grant["user_id"], "507f1f77bcf86cd799439011")
        response = await client.post(location, form={"action": "allow", "csrf": consent_csrf}, scheme="https")
        self.assertEqual(response.status_code, 400)

    async def test_consent_shows_requested_scopes_not_all_registered_scopes(self):
        self.oauth_client.scope = ["superdesk:read", "superdesk:write"]
        for requested_scope in ("superdesk:read", "superdesk:read superdesk:write"):
            with self.subTest(scope=requested_scope):
                self.query["scope"] = requested_scope
                client = self.app.test_client()
                location, login_csrf = await self.begin(client)
                response = await client.post(
                    location,
                    form={"action": "login", "csrf": login_csrf, "username": "editor", "password": "password"},
                    scheme="https",
                )
                consent = await response.get_data(as_text=True)
                self.assertIn("superdesk:read", consent)
                if "superdesk:write" in requested_scope:
                    self.assertIn("superdesk:write", consent)
                else:
                    self.assertNotIn("superdesk:write", consent)
                response = await client.post(
                    location, form={"action": "allow", "csrf": await self.csrf(response)}, scheme="https"
                )
                query = parse_qs((await self.callback(response)).query)
                grant = await self.codes.consume(
                    code=query["code"][0],
                    client_id="integration",
                    redirect_uri=self.query["redirect_uri"],
                    verifier=self.verifier,
                )
                assert grant is not None
                self.assertEqual(grant["scope"], requested_scope)

    async def test_denial_and_login_failure(self):
        client = self.app.test_client()
        location, login_csrf = await self.begin(client)
        self.endpoint.authenticate_password.return_value = None
        form = {"action": "login", "csrf": login_csrf, "username": "editor", "password": "wrong"}
        response = await client.post(location, form=form, scheme="https")
        self.assertIn("Login failed", await response.get_data(as_text=True))
        self.endpoint.authenticate_password.return_value = {"_id": "user", "username": "editor", "is_active": True}
        response = await client.post(location, form=form, scheme="https")
        response = await client.post(
            location, form={"action": "deny", "csrf": await self.csrf(response)}, scheme="https"
        )
        query = parse_qs((await self.callback(response)).query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertNotIn("code", query)

    async def test_unknown_redirect_is_never_used(self):
        response = await self.app.test_client().get(
            "/authorize",
            query_string={**self.query, "redirect_uri": "https://attacker.example/"},
            scheme="https",
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Location", response.headers)
        self.assertFalse(self.transactions.collection.docs)

    async def test_context_is_required_and_cannot_be_substituted_or_replayed(self):
        authorization = AuthorizationRequest(
            self.query["client_id"],
            self.query["redirect_uri"],
            self.query["scope"],
            self.query["code_challenge"],
            self.query["state"],
        )
        context = await self.transactions.create_context(authorization, "app", "https://app.example/callback")
        client = self.app.test_client()
        response = await client.get("/authorize", query_string=self.query, scheme="https")
        self.assertEqual(response.status_code, 400)
        response = await client.get(
            "/authorize", query_string={**self.query, "context": context, "state": "other"}, scheme="https"
        )
        self.assertEqual(response.status_code, 400)
        response = await client.get("/authorize", query_string={**self.query, "context": context}, scheme="https")
        self.assertEqual(response.status_code, 302)
        response = await client.get("/authorize", query_string={**self.query, "context": context}, scheme="https")
        self.assertEqual(response.status_code, 400)

    async def test_saml_login_is_offered_only_when_configured_and_requires_csrf(self):
        client = self.app.test_client()
        location, login_csrf = await self.begin(client)
        response = await client.get(location, scheme="https")
        self.assertNotIn('value="saml"', await response.get_data(as_text=True))
        self.app.config["SAML_PATH"] = "/configured"
        self.app.view_functions["saml.index"] = lambda: None
        response = await client.get(location, scheme="https")
        self.assertIn('value="saml"', await response.get_data(as_text=True))
        with patch("superdesk.auth.saml.begin_oauth_saml", new_callable=AsyncMock) as begin:
            begin.return_value = "https://idp.example/login"
            response = await client.post(location, form={"action": "saml", "csrf": "bad"}, scheme="https")
            self.assertEqual(response.status_code, 400)
            begin.assert_not_awaited()
            response = await client.post(location, form={"action": "saml", "csrf": login_csrf}, scheme="https")
            self.assertEqual((await self.callback(response)).hostname, "idp.example")
            begin.assert_awaited_once()

    async def test_consent_rechecks_disabled_user(self):
        client = self.app.test_client()
        location, token = await self.begin(client)
        await client.post(
            location,
            form={"action": "login", "csrf": token, "username": "editor", "password": "password"},
            scheme="https",
        )
        self.user_service.find_by_id_raw.return_value = {"is_active": False}
        response = await client.get(location, scheme="https")
        self.assertEqual(response.status_code, 400)

    async def test_password_authentication_uses_existing_service_and_limits_attempts(self):
        endpoint = SuperdeskOAuth2Server("other")
        endpoint.check_login_rate = AsyncMock(return_value=True)
        with patch("superdesk.auth_server.oauth2.get_resource_service") as get_service:
            authenticate = get_service.return_value.authenticate = AsyncMock()
            authenticate.return_value = {"_id": "user", "is_active": True}
            user = await endpoint.authenticate_password("editor", "password")
            self.assertEqual(user["_id"], "user")
            get_service.assert_called_with("auth_db")
            authenticate.assert_awaited_once_with({"username": "editor", "password": "password"})
            for error in (CredentialsAuthError({"username": "editor"}), PasswordExpiredError()):
                authenticate.side_effect = error
                self.assertIsNone(await endpoint.authenticate_password("editor", "password"))
            authenticate.side_effect = None
            authenticate.return_value = {"_id": "user", "is_active": True, "is_enabled": False}
            self.assertIsNone(await endpoint.authenticate_password("editor", "password"))
            endpoint.check_login_rate.return_value = False
            authenticate.reset_mock()
            self.assertIsNone(await endpoint.authenticate_password("editor", "password"))
            authenticate.assert_not_awaited()
            endpoint.check_login_rate.reset_mock()
            self.assertIsNone(await endpoint.authenticate_password("editor", "x" * 1025))
            endpoint.check_login_rate.assert_not_awaited()

    async def test_existing_oauth_response_parameter_in_callback_is_rejected(self):
        self.oauth_client.redirect_uri = "https://mcp.example/callback?state=attacker"
        response = await self.app.test_client().get(
            "/authorize",
            query_string={**self.query, "redirect_uri": self.oauth_client.redirect_uri},
            scheme="https",
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Location", response.headers)

    async def test_browser_endpoint_is_opt_in(self):
        app = MagicMock()
        endpoint = SuperdeskOAuth2Server("token")
        with (
            patch("superdesk.auth_server.oauth2.OAuth2Server.init_app"),
            patch.object(SuperdeskOAuth2Server, "shared_secret", new_callable=PropertyMock, return_value="secret"),
        ):
            app.wsgi.config = {}
            endpoint.init_app(app)
            self.assertEqual(
                [call.args[0].url for call in app.wsgi.register_endpoint.call_args_list], ["auth_server/revoke"]
            )
            app.wsgi.register_endpoint.reset_mock()
            app.wsgi.config = {"AUTH_SERVER_DELEGATED_BROWSER_ENABLED": True}
            endpoint.init_app(app)
            self.assertEqual(
                [call.args[0].url for call in app.wsgi.register_endpoint.call_args_list],
                ["auth_server/revoke", "auth_server/authorization_context", "auth_server/authorize"],
            )
