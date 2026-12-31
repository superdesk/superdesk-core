import base64
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from onelogin.saml2.auth import OneLogin_Saml2_Auth
from onelogin.saml2.utils import OneLogin_Saml2_Utils

import superdesk
from superdesk.flask import session
import superdesk.tests as tests
import superdesk.auth.saml as saml

from unittest.mock import AsyncMock, MagicMock, patch

from apps.auth.errors import UserDisabledError
from superdesk.auth import resolve_external_user
from superdesk.users.errors import UserInactiveError


SAML_DATA = {
    "http://schemas.microsoft.com/identity/claims/tenantid": ["3cd37c1d"],
    "http://schemas.microsoft.com/identity/claims/objectidentifier": ["2f2a99f7"],
    "http://schemas.microsoft.com/identity/claims/displayname": ["Bar, Foo"],
    "http://schemas.microsoft.com/identity/claims/identityprovider": ["https://sts.windows.net/3cd37c1d/"],
    "http://schemas.microsoft.com/claims/authnmethodsreferences": [
        "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport",
    ],
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname": ["Foo"],
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname": ["Bar"],
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress": ["foo.bar@example.com"],
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name": ["foo@bar.com"],
    "http://schemas.microsoft.com/ws/2008/06/identity/claims/role": ["editor"],
    "displayname": ["Bar, Foo"],
    "country": ["CA"],
    "city": ["Toronto"],
    "department": ["IT"],
}


ERROR = '{"error": 404}'


class SamlAuthTestCase(tests.TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.desks = [{"name": "Sports"}, {"name": "Finance"}]
        self.roles = [{"name": "Editor"}, {"name": "Admin"}]
        self.app.data.insert("desks", self.desks)
        self.app.data.insert("roles", self.roles)

    async def test_delegated_saml_initiation_requires_strict_validation(self):
        auth = MagicMock()
        auth.get_settings.return_value.is_strict.return_value = False
        collection = MagicMock()
        collection.create_index = AsyncMock()
        collection.insert_one = AsyncMock()
        async with self.app.test_request_context("/api/auth_server/authorize", method="POST"):
            with (
                patch("superdesk.auth.saml.init_saml_auth", return_value=auth),
                patch("superdesk.auth.saml.get_oauth_collection", return_value=collection),
            ):
                with self.assertRaises(RuntimeError):
                    await saml.begin_oauth_saml("t" * 43, "b" * 43, "/api/auth_server/authorize")
                collection.insert_one.assert_not_awaited()
                auth.get_settings.return_value.is_strict.return_value = True
                auth.login.return_value = "https://idp.example/login"
                auth.get_last_request_id.return_value = "request-1"
                target = await saml.begin_oauth_saml("t" * 43, "b" * 43, "/api/auth_server/authorize")
                self.assertEqual(target, "https://idp.example/login")
                relay = auth.login.call_args.kwargs["return_to"]
                self.assertTrue(relay.startswith(saml.OAUTH_RELAY_PREFIX))
                self.assertIs(auth.login.call_args.kwargs["force_authn"], True)
                stored = collection.insert_one.call_args.args[0]
                self.assertEqual(stored["request_id"], "request-1")
                self.assertNotIn(relay, str(stored))
                self.assertNotIn("b" * 43, str(stored))
                with patch.dict(self.app.config, {"AUTH_SERVER_DELEGATED_SAML_FORCE_AUTHN": False}):
                    await saml.begin_oauth_saml("t" * 43, "b" * 43, "/api/auth_server/authorize")
                self.assertIs(auth.login.call_args.kwargs["force_authn"], False)
                with patch.dict(self.app.config, {"AUTH_SERVER_DELEGATED_SAML_FORCE_AUTHN": True}):
                    await saml.begin_oauth_saml("t" * 43, "b" * 43, "/api/auth_server/authorize")
                self.assertIs(auth.login.call_args.kwargs["force_authn"], True)

    async def test_delegated_user_resolution_does_not_create_session(self):
        oauth = MagicMock()
        users = MagicMock()
        oauth.authenticate = AsyncMock(return_value={"_id": "user-1", "is_active": True, "is_enabled": True})
        oauth.post_async = AsyncMock()
        users.update_external_user_async = AsyncMock()
        async with self.app.test_request_context("/"):
            session["session_token"] = "existing-session"
            with patch(
                "superdesk.auth.superdesk.get_resource_service",
                side_effect=lambda name: oauth if name == "oauth" else users,
            ):
                user = await resolve_external_user("name-id", {"email": "editor@example.com"})
            self.assertEqual(user["_id"], "user-1")
            self.assertEqual(session["session_token"], "existing-session")
            oauth.post_async.assert_not_awaited()
            oauth.authenticate.assert_awaited_once_with({"email": "editor@example.com"})
            users.update_external_user_async.assert_awaited_once()

    async def test_delegated_user_resolution_rejects_disabled_or_inactive_accounts(self):
        oauth = MagicMock()
        oauth.authenticate = AsyncMock()
        users = MagicMock()
        async with self.app.test_request_context("/"):
            with patch(
                "superdesk.auth.superdesk.get_resource_service",
                side_effect=lambda name: oauth if name == "oauth" else users,
            ):
                for user, error in (
                    ({"_id": "user", "is_active": True, "is_enabled": False}, UserDisabledError),
                    ({"_id": "user", "is_active": False}, UserInactiveError),
                ):
                    oauth.authenticate.return_value = user
                    with self.assertRaises(error):
                        await resolve_external_user("editor@example.com")

    async def test_delegated_saml_provisions_user_without_creating_session(self):
        auth_service = superdesk.get_resource_service("auth")
        before = await auth_service.count_async({})
        async with self.app.test_request_context("/"):
            session["session_token"] = "existing-session"
            with patch.dict(self.app.config, {"USER_EXTERNAL_CREATE": True}):
                user = await resolve_external_user("name-id", saml.get_userdata(SAML_DATA))
            created = self.app.data.find_one("users", req=None, email="foo.bar@example.com")
            self.assertEqual(user["_id"], created["_id"])
            self.assertEqual(session["session_token"], "existing-session")
            self.assertEqual(await auth_service.count_async({}), before)

    async def test_delegated_saml_requires_correlated_response_and_consumes_relay(self):
        relay = saml.OAUTH_RELAY_PREFIX + "x" * 43
        pending = {
            "request_id": "request-1",
            "transaction_id": "t" * 43,
            "browser_hash": "a" * 64,
            "return_path": "/api/auth_server/authorize",
        }
        auth = MagicMock()
        auth.get_settings.return_value.is_strict.return_value = True
        auth.get_errors.return_value = []
        auth.is_authenticated.return_value = True
        auth.get_last_response_in_response_to.return_value = "wrong"
        auth.get_last_response_xml.return_value = (
            '<Response xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion">'
            "<saml:Assertion><saml:Subject><saml:SubjectConfirmation>"
            '<saml:SubjectConfirmationData InResponseTo="request-1"/>'
            "</saml:SubjectConfirmation></saml:Subject></saml:Assertion></Response>"
        )
        collection = MagicMock()
        collection.find_one_and_delete = AsyncMock(return_value=pending)
        completion_collection = MagicMock()
        completion_collection.create_index = AsyncMock()
        completion_collection.insert_one = AsyncMock()
        store = MagicMock()
        store.authenticate_saml = AsyncMock(return_value={"user_id": "user-1"})
        async with self.app.test_request_context("/api/login/saml?acs", method="POST"):
            with (
                patch(
                    "superdesk.auth.saml.get_oauth_collection",
                    side_effect=lambda name: completion_collection
                    if name == "auth_server_saml_completions"
                    else collection,
                ),
                patch("superdesk.auth.saml.resolve_external_user", new_callable=AsyncMock) as authenticate,
                patch("superdesk.auth.saml.AuthorizationTransactionStore", return_value=store),
            ):
                result = await saml.finish_oauth_saml(auth, relay)
                self.assertEqual(result[1], 400)
                authenticate.assert_not_awaited()
                auth.get_last_response_in_response_to.return_value = "request-1"
                original_xml = auth.get_last_response_xml.return_value
                auth.get_last_response_xml.return_value = original_xml.replace('InResponseTo="request-1"', "")
                self.assertEqual((await saml.finish_oauth_saml(auth, relay))[1], 400)
                authenticate.assert_not_awaited()
                auth.get_last_response_xml.return_value = original_xml
                authenticate.return_value = {"_id": "user-1"}
                result = await saml.finish_oauth_saml(auth, relay)
                self.assertEqual(result.status_code, 303)
                self.assertIn("saml_completion=", result.headers["Location"])
                completion = completion_collection.insert_one.call_args.args[0]
                self.assertEqual(completion["transaction_id"], pending["transaction_id"])
                self.assertEqual(completion["browser_hash"], pending["browser_hash"])
                self.assertEqual(completion["user_id"], "user-1")
                store.authenticate_saml.assert_not_awaited()
                collection.find_one_and_delete.return_value = None
                self.assertEqual((await saml.finish_oauth_saml(auth, relay))[1], 400)

    async def test_delegated_saml_completion_requires_original_browser_and_is_single_use(self):
        import hashlib

        completion = "c" * 43
        transaction_id = "t" * 43
        browser_secret = "b" * 43
        pending = {
            "transaction_id": transaction_id,
            "browser_hash": hashlib.sha256(browser_secret.encode("ascii")).hexdigest(),
            "user_id": "user-1",
            "return_path": "/api/auth_server/authorize",
        }
        collection = MagicMock()
        collection.find_one = AsyncMock(return_value=pending)
        collection.find_one_and_delete = AsyncMock(return_value=pending)
        store = MagicMock()
        store.authenticate_saml = AsyncMock(return_value={"user_id": "user-1"})
        with (
            patch("superdesk.auth.saml.get_oauth_collection", return_value=collection),
            patch("superdesk.auth.saml.AuthorizationTransactionStore", return_value=store),
        ):
            async with self.app.test_request_context("/api/login/saml?saml_completion=" + completion):
                session["delegated_authorizations"] = {transaction_id: "x" * 43}
                self.assertEqual((await saml.finish_oauth_saml_completion(completion))[1], 400)
                collection.find_one_and_delete.assert_not_awaited()
                store.authenticate_saml.assert_not_awaited()

                session["delegated_authorizations"] = {transaction_id: browser_secret}
                response = await saml.finish_oauth_saml_completion(completion)
                self.assertEqual(response.status_code, 303)
                self.assertIn("transaction=" + transaction_id, response.headers["Location"])
                store.authenticate_saml.assert_awaited_once_with(
                    transaction_id=transaction_id, browser_hash=pending["browser_hash"], user_id="user-1"
                )
                collection.find_one_and_delete.return_value = None
                self.assertEqual((await saml.finish_oauth_saml_completion(completion))[1], 400)
                store.authenticate_saml.assert_awaited_once()

    async def test_delegated_saml_completion_route_requires_get(self):
        completion = "c" * 43
        with patch(
            "superdesk.auth.saml.finish_oauth_saml_completion", new_callable=AsyncMock, return_value=("done", 303)
        ) as finish:
            async with self.app.test_request_context(f"/api/login/saml?saml_completion={completion}"):
                self.assertEqual(await saml.index(), ("done", 303))
                finish.assert_awaited_once_with(completion)

            finish.reset_mock()
            async with self.app.test_request_context(f"/api/login/saml?saml_completion={completion}", method="POST"):
                self.assertEqual((await saml.index())[1], 400)
                finish.assert_not_awaited()

    async def test_delegated_saml_validates_signed_assertion_and_rejects_replay(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-idp")])
        now = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        key_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode()

        def timestamp(value):
            return value.strftime("%Y-%m-%dT%H:%M:%SZ")

        destination = "https://superdesk.example/api/login/saml?acs"
        assertion = f"""<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"
            ID="_assertion1" Version="2.0" IssueInstant="{timestamp(now)}">
          <saml:Issuer>https://idp.example/metadata</saml:Issuer>
          <saml:Subject><saml:NameID>editor@example.com</saml:NameID>
            <saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">
              <saml:SubjectConfirmationData InResponseTo="_request1" Recipient="{destination.replace("&", "&amp;")}"
                NotOnOrAfter="{timestamp(now + timedelta(minutes=5))}"/>
            </saml:SubjectConfirmation>
          </saml:Subject>
          <saml:Conditions NotBefore="{timestamp(now - timedelta(minutes=1))}"
            NotOnOrAfter="{timestamp(now + timedelta(minutes=5))}">
            <saml:AudienceRestriction><saml:Audience>https://superdesk.example/metadata</saml:Audience>
            </saml:AudienceRestriction>
          </saml:Conditions>
          <saml:AuthnStatement AuthnInstant="{timestamp(now)}" SessionIndex="_session1">
            <saml:AuthnContext><saml:AuthnContextClassRef>
              urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport
            </saml:AuthnContextClassRef></saml:AuthnContext>
          </saml:AuthnStatement>
          <saml:AttributeStatement>
            <saml:Attribute Name="email"><saml:AttributeValue>editor@example.com</saml:AttributeValue></saml:Attribute>
          </saml:AttributeStatement>
        </saml:Assertion>"""
        signed = OneLogin_Saml2_Utils.add_sign(assertion, key_pem, cert_pem).decode()
        response_xml = f"""<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
            xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_response1" Version="2.0"
            IssueInstant="{timestamp(now)}" Destination="{destination}" InResponseTo="_request1">
          <saml:Issuer>https://idp.example/metadata</saml:Issuer>
          <samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>
          {signed}
        </samlp:Response>"""
        settings = {
            "strict": True,
            "sp": {
                "entityId": "https://superdesk.example/metadata",
                "assertionConsumerService": {"url": destination},
            },
            "idp": {
                "entityId": "https://idp.example/metadata",
                "singleSignOnService": {"url": "https://idp.example/sso"},
                "x509cert": cert_pem,
            },
            "security": {"wantAssertionsSigned": True},
        }
        relay = saml.OAUTH_RELAY_PREFIX + "x" * 43
        pending = {
            "request_id": "_request1",
            "transaction_id": "t" * 43,
            "browser_hash": "a" * 64,
            "return_path": "/api/auth_server/authorize",
        }

        def make_auth(xml):
            return OneLogin_Saml2_Auth(
                {
                    "https": "on",
                    "http_host": "superdesk.example",
                    "server_port": None,
                    "script_name": "/api/login/saml",
                    "get_data": {"acs": ""},
                    "post_data": {"SAMLResponse": base64.b64encode(xml.encode()).decode()},
                },
                old_settings=settings,
            )

        collection = MagicMock()
        collection.find_one_and_delete = AsyncMock(side_effect=[pending, pending, pending, None])
        completion_collection = MagicMock()
        completion_collection.create_index = AsyncMock()
        completion_collection.insert_one = AsyncMock()
        store = MagicMock()
        store.authenticate_saml = AsyncMock(return_value={"user_id": "user-1"})
        async with self.app.test_request_context("/api/login/saml?acs", method="POST"):
            with (
                patch(
                    "superdesk.auth.saml.get_oauth_collection",
                    side_effect=lambda name: completion_collection
                    if name == "auth_server_saml_completions"
                    else collection,
                ),
                patch("superdesk.auth.saml.resolve_external_user", new_callable=AsyncMock) as resolve,
                patch("superdesk.auth.saml.AuthorizationTransactionStore", return_value=store),
            ):
                resolve.return_value = {"_id": "user-1"}
                tampered = response_xml.replace("editor@example.com", "attacker@example.com")
                self.assertEqual((await saml.finish_oauth_saml(make_auth(tampered), relay))[1], 400)
                wrong_request = response_xml.replace('InResponseTo="_request1"', 'InResponseTo="_wrong"', 1)
                self.assertEqual((await saml.finish_oauth_saml(make_auth(wrong_request), relay))[1], 400)
                resolve.assert_not_awaited()
                auth = make_auth(response_xml)
                response = await saml.finish_oauth_saml(auth, relay)
                self.assertEqual(getattr(response, "status_code", None), 303, auth.get_last_error_reason())
                self.assertEqual((await saml.finish_oauth_saml(make_auth(response_xml), relay))[1], 400)
                store.authenticate_saml.assert_not_awaited()

    @patch("superdesk.auth.saml.init_saml_auth")
    async def test_create_missing_user(self, init_mock):
        async with self.app.test_request_context("/"):
            session[saml.SESSION_NAME_ID] = "foo.bar@example.com"
            session[saml.SESSION_USERDATA_KEY] = SAML_DATA

            resp = await saml.index()
            self.assertIn(ERROR, resp)

            with patch.dict(
                self.app.config,
                {
                    "USER_EXTERNAL_CREATE": True,
                    "USER_EXTERNAL_DESK": "sports",
                    "USER_EXTERNAL_USERNAME_STRIP_DOMAIN": True,
                },
            ):
                resp = await saml.index()
            self.assertNotIn(ERROR, resp)

            user = self.app.data.find_one("users", req=None, email="foo.bar@example.com")
            self.assertTrue(user.get("is_active"))
            self.assertTrue(user.get("is_enabled"))
            self.assertFalse(user.get("needs_activation"))
            self.assertEqual("user", user.get("user_type"))
            self.assertEqual("foo", user["username"])

            self.assertIsNotNone(user.get("role"))
            role = self.app.data.find_one("roles", req=None, _id=user["role"])
            self.assertEqual("Editor", role["name"])

            self.assertIsNotNone(user.get("desk"))
            desk = self.app.data.find_one("desks", req=None, _id=user["desk"])
            self.assertIn({"user": user["_id"]}, desk.get("members"))

    @patch("superdesk.auth.saml.init_saml_auth")
    async def test_create_missing_user_missing_userdata(self, init_mock):
        async with self.app.test_request_context("/"):
            # with missing data it can't work
            session[saml.SESSION_NAME_ID] = "foo.bar@example.com"
            session[saml.SESSION_USERDATA_KEY] = SAML_DATA.copy()
            session[saml.SESSION_USERDATA_KEY].update(
                {
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name": [],
                }
            )
            with patch.dict(self.app.config, {"USER_EXTERNAL_CREATE": True}):
                resp = await saml.index()
            self.assertIn(ERROR, resp)

    @patch("superdesk.auth.saml.init_saml_auth")
    async def test_handle_saml_name_id_not_email(self, init_mock):
        async with self.app.test_request_context("/"):
            # with missing data it can't work
            session[saml.SESSION_NAME_ID] = "something_weird_like_guid"
            session[saml.SESSION_USERDATA_KEY] = SAML_DATA.copy()
            with patch.dict(self.app.config, {"USER_EXTERNAL_CREATE": True}):
                resp = await saml.index()
            self.assertNotIn(ERROR, resp)

    @patch("superdesk.auth.saml.init_saml_auth")
    async def test_update_user_data_when_it_changes(self, init_mock):
        async with self.app.test_request_context("/"):
            # with missing data it can't work
            session[saml.SESSION_NAME_ID] = "nameId"
            session[saml.SESSION_USERDATA_KEY] = SAML_DATA.copy()
            with patch.dict(
                self.app.config,
                {
                    "USER_EXTERNAL_CREATE": True,
                    "USER_EXTERNAL_DESK": "sports",
                },
            ):
                resp = await saml.index()

            user = self.app.data.find_one("users", req=None, email="foo.bar@example.com")
            self.assertIsNotNone(user)
            self.assertEqual(self.desks[0]["_id"], user["desk"])

            self.app.data.update(
                "users",
                user["_id"],
                {
                    "user_type": "administrator",
                    "desk": self.desks[1]["_id"],
                },
                user,
            )

            session[saml.SESSION_USERDATA_KEY].update(
                {
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname": ["John"],
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname": ["Doe"],
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress": ["foo.bar@example.com"],
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name": ["john"],
                    "displayname": ["Doe, John"],
                }
            )

            with patch.dict(
                self.app.config,
                {
                    "USER_EXTERNAL_CREATE": True,
                    "USER_EXTERNAL_DESK": "sports",
                },
            ):
                resp = await saml.index()

        user = self.app.data.find_one("users", req=None, email="foo.bar@example.com")
        self.assertEqual("John", user["first_name"])
        self.assertEqual("Doe", user["last_name"])
        self.assertEqual("Doe, John", user["display_name"])
        self.assertEqual("administrator", user["user_type"])
        self.assertEqual(self.desks[1]["_id"], user["desk"])
