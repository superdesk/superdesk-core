from base64 import b64encode
from unittest import IsolatedAsyncioTestCase

import bcrypt
from authlib.oauth2.rfc6749 import grants
from quart import Quart, request

from superdesk.auth_server.quart_oauth2.authorization_server import (
    QuartAuthorizationServer,
)
from superdesk.auth_server.quart_oauth2.client import OAuth2Client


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
