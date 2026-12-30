from unittest.mock import AsyncMock, patch
from bson import ObjectId
from datetime import timedelta

from superdesk.flask import g, session
from superdesk.flask import request
from superdesk.utc import utcnow
from superdesk.tests import TestCase
from superdesk.core.auth.token_auth import TokenAuthorization
from superdesk.core.auth.utils import clear_user_request_auth_data, set_user_request_auth_data
from superdesk.core.auth.delegated_scopes import required_delegated_scopes
from superdesk.auth_server.oauth2 import SuperdeskOAuth2Server
from superdesk.core.web import NullEndpoint
from superdesk.factory.app import HttpFlaskRequest
from apps.auth.session_purge import RemoveExpiredSessions
from apps.auth import is_current_user_admin
from superdesk.errors import SuperdeskApiError
from superdesk.resource_locking import on_update
from apps.archive.archive_lock import ArchiveLockService
from superdesk import get_resource_service
from superdesk.archive_async.service import AsyncArchiveService
from superdesk.types import ArchiveResourceModel


class AuthTestCase(TestCase):
    test_context = False  # avoid request context

    async def test_delegated_access_cannot_create_locks(self):
        async with self.app.test_request_context("/"):
            g.auth = {"_id": "grant", "user": "user", "delegated": True}
            with self.assertRaises(SuperdeskApiError) as error:
                await ArchiveLockService.create_async(None, [{}])
            self.assertEqual(error.exception.status_code, 403)
            for action in ("lock", "force-lock"):
                with self.assertRaises(SuperdeskApiError):
                    on_update({"_lock_action": action}, {})
            updates = {"_lock_action": "unlock"}
            on_update(updates, {})
            self.assertFalse(updates["_lock"])
            g.auth = {"_id": "session", "user": "user"}
            updates = {"_lock_action": "lock"}
            on_update(updates, {})
            self.assertEqual(updates["_lock_session"], "session")

    async def test_delegated_archive_writes_cannot_set_lock_metadata(self):
        user_id = self.app.data.insert(
            "users", [{"username": "lock-editor", "user_type": "administrator", "is_active": True}]
        )[0]
        archive = get_resource_service("archive")
        original = {
            "_id": "lock-test",
            "guid": "lock-test",
            "unique_name": "lock-test",
            "type": "text",
            "state": "draft",
            "_current_version": 1,
            "headline": "Original",
        }
        await archive.create_async([original])
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:write"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
        ):
            response = await self.app.test_client().patch(
                "/api/archive/lock-test",
                headers={"Authorization": "Bearer " + "sdmcp_a_" + "x" * 43, "If-Match": original["_etag"]},
                json={"lock_user": str(user_id)},
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("Delegated access cannot create locks", await response.get_data(as_text=True))

        async with self.app.test_request_context("/api/archive/lock-test", method="PATCH"):
            g.user = {"_id": user_id, "username": "lock-editor", "user_type": "administrator"}
            g.auth = {"_id": "grant", "user": user_id, "delegated": True}
            for field, value in (
                ("lock_user", user_id),
                ("lock_session", ObjectId()),
                ("lock_time", utcnow()),
                ("lock_action", "edit"),
            ):
                with self.subTest(field=field):
                    with self.assertRaises(SuperdeskApiError) as error:
                        await archive.patch_async("lock-test", {field: value})
                    self.assertEqual(error.exception.status_code, 403)
            stored = await archive.find_one_async(None, _id="lock-test")
            self.assertFalse(stored.get("lock_user"))

            with self.assertRaises(SuperdeskApiError) as error:
                await archive.on_replace_async({**original, "lock_user": user_id}, original)
            self.assertEqual(error.exception.status_code, 403)

            await archive.patch_async("lock-test", {"headline": "Updated", "lock_user": None})
            stored = await archive.find_one_async(None, _id="lock-test")
            self.assertEqual(stored["headline"], "Updated")
            self.assertIsNone(stored.get("lock_user"))

            async def add_lock(updates, original):
                updates["lock_user"] = user_id

            with patch("apps.archive.archive.update_refs", side_effect=add_lock):
                with self.assertRaises(SuperdeskApiError) as error:
                    await archive.patch_async("lock-test", {"headline": "Should not persist"})
            self.assertEqual(error.exception.status_code, 403)
            stored = await archive.find_one_async(None, _id="lock-test")
            self.assertEqual(stored["headline"], "Updated")

            g.auth = {"_id": "session", "user": user_id}
            await archive.on_replace_async({**original, "lock_user": user_id}, original)

    async def test_delegated_archive_create_rejects_template_lock_metadata(self):
        user_id = ObjectId()
        archive = get_resource_service("archive")

        async def render_template(item, template_id, update=False):
            item["lock_user"] = user_id

        async with self.app.test_request_context("/api/archive", method="POST"):
            g.user = {"_id": user_id, "username": "lock-editor", "user_type": "administrator"}
            g.auth = {"_id": "grant", "user": user_id, "delegated": True}
            with self.assertRaises(SuperdeskApiError) as error:
                await archive.on_create_async([{"type": "text", "lock_user": user_id}])
            self.assertEqual(error.exception.status_code, 403)
            with patch("apps.templates.content_templates.render_content_template_by_id", side_effect=render_template):
                with self.assertRaises(SuperdeskApiError) as error:
                    await archive.on_create_async([{"type": "text", "template": str(ObjectId())}])
            self.assertEqual(error.exception.status_code, 403)

    async def test_delegated_typed_archive_hooks_reject_lock_metadata(self):
        user_id = ObjectId()
        archive = AsyncArchiveService()
        item = ArchiveResourceModel.model_construct(lock_user=user_id)
        async with self.app.test_request_context("/api/archive", method="POST"):
            g.user = {"_id": user_id, "username": "lock-editor", "user_type": "administrator"}
            g.auth = {"_id": "grant", "user": user_id, "delegated": True}
            with patch("superdesk.archive_async.service.on_create_item", new_callable=AsyncMock):
                with self.assertRaises(SuperdeskApiError) as error:
                    await archive.on_create([item])
                self.assertEqual(error.exception.status_code, 403)
            for operation in (archive.on_update, archive.on_replace):
                with self.assertRaises(SuperdeskApiError) as error:
                    await operation({"lock_user": user_id}, {})
                self.assertEqual(error.exception.status_code, 403)

    async def test_oauth_internal_collections_do_not_require_eve_resources(self):
        oauth = SuperdeskOAuth2Server("token")
        async with self.app.test_request_context("/api/auth_server/authorize"):
            for store, expected in (
                (oauth.transaction_store, "auth_server_authorization_transactions"),
                (oauth.code_store, "auth_server_authorization_codes"),
                (oauth.token_store, "auth_server_delegated_grants"),
            ):
                self.assertEqual(store().collection.name, expected)

    async def test_remove_expired_sessions_syncs_online_users(self):
        sess_id = ObjectId()
        user_ids = self.app.data.insert(
            "users",
            [
                {"name": "foo", "username": "foo", "session_preferences": {"test": {}}},
                {"name": "bar", "username": "bar", "session_preferences": {"bar": {}, str(sess_id): {}}},
            ],
        )
        self.assertEqual(2, len(user_ids))
        sessions = [
            {"user": user_ids[0], "_updated": utcnow() - timedelta(days=50)},
            {"user": user_ids[1], "_updated": utcnow()},
            {"_id": sess_id, "user": user_ids[1], "_updated": utcnow()},
        ]

        self.app.data.insert("auth", sessions)
        _ids = [_auth["user"] for _auth in self.app.data.find_all("auth")]
        self.assertEqual(3, len(_ids))

        self.app.data.insert(
            "archive",
            [
                {
                    "_id": "locked-item",
                    "lock_session": str(sessions[0]["_id"]),
                    "lock_user": str(user_ids[0]),
                    "state": "in_progress",
                    "task": {"desk": ObjectId()},
                }
            ],
        )

        await RemoveExpiredSessions().run()

        # don't expose user preferences
        users = self.app.data.find_list_of_ids("users", user_ids)
        self.assertNotIn("session_preferences", users[0])
        self.assertNotIn("session_preferences", users[1])
        # ensure that expired auth tokens were removed
        _ids = [_auth["user"] for _auth in self.app.data.find_all("auth")]
        self.assertEqual(2, len(_ids))
        self.assertEqual(user_ids[1], _ids[0])
        self.assertEqual(user_ids[1], _ids[1])
        items = self.app.data.find_all("archive")
        assert items[0]["lock_user"] is None
        assert items[0]["lock_session"] is None

    def test_is_current_user_admin(self):
        with patch("apps.auth.get_user", return_value={}):
            self.assertFalse(is_current_user_admin())

        with patch("apps.auth.get_user", return_value={"user_type": "administrator"}):
            self.assertTrue(is_current_user_admin())

    async def test_session_expiry_date_update(self):
        user_ids = self.app.data.insert(
            "users",
            [
                {"username": "foo", "user_type": "administrator"},
            ],
        )
        initial_updated = utcnow() - timedelta(minutes=5)
        self.app.data.insert(
            "auth",
            [
                {"user": user_ids[0], "_updated": initial_updated, "token": "foo"},
            ],
        )

        async with self.app.test_request_context("/users", method="POST"):
            await self.app.auth.check_auth("foo", [], "users", "POST")
            self.assertIs(g.get("mcp"), False)
            auth = self.app.data.find_one("auth", None, token="foo")
            self.assertGreaterEqual(auth["_updated"], utcnow() - timedelta(seconds=1))
            user = self.app.data.find_one("users", req=None, username="foo")
            self.assertEqual(user["last_activity_at"], auth["_updated"])

            self.app.data.update("auth", auth["_id"], {"_updated": utcnow() - timedelta(seconds=5)}, auth)

            await self.app.auth.check_auth("foo", [], "users", "POST")
            auth = self.app.data.find_one("auth", None, token="foo")
            self.assertLess(auth["_updated"], utcnow() - timedelta(seconds=1))

    async def test_session_with_auth_token(self):
        user_ids = self.app.data.insert(
            "users",
            [
                {"username": "foo", "user_type": "administrator"},
                {"username": "bar", "user_type": "user"},
            ],
        )
        auth_ids = self.app.data.insert(
            "auth",
            [
                {"user": user_ids[0], "_updated": utcnow(), "token": "foo"},
                {"user": user_ids[1], "_updated": utcnow(), "token": "bar"},
            ],
        )
        headers = {"Authorization": "token foo"}

        client = self.app.test_client()
        async with client.session_transaction() as sess:
            sess["session_token"] = "bar"

        async with client:
            response = await client.get("/api/users", headers=headers)
            self.assertEqual(200, response.status_code)
            assert session["session_token"] == "foo"

    def test_bearer_tokens_are_not_decoded_as_basic_credentials(self):
        authorization = TokenAuthorization()
        token = "sdmcp_a_" + "x" * 43

        self.assertEqual(
            authorization._get_auth_token_from_request(
                type(
                    "Request",
                    (),
                    {
                        "get_header": lambda self, key: f"Bearer {token}",
                    },
                )()
            ),
            token,
        )

    async def test_delegated_bearer_resolves_to_the_consenting_user(self):
        user_id = self.app.data.insert(
            "users",
            [{"username": "delegated-editor", "user_type": "administrator", "is_active": True, "is_enabled": True}],
        )[0]
        token = "sdmcp_a_" + "x" * 43
        grant = {"_id": "grant-1", "user_id": str(user_id), "client_id": "mcp-client", "scope": "superdesk:read"}
        delegated_store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        with (
            patch(
                "superdesk.core.auth.utils.DelegatedTokenStore",
                return_value=delegated_store,
            ) as use_access,
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
        ):
            async with self.app.test_request_context("/api/users", method="GET"):
                user = await set_user_request_auth_data(token, request)
                self.assertIs(g.get("mcp"), True)
                clear_user_request_auth_data(request)
                self.assertNotIn("mcp", g)

                core_request = HttpFlaskRequest(NullEndpoint, request._get_current_object())
                await set_user_request_auth_data(token, core_request)
                self.assertIs(core_request.storage.request.get("mcp"), True)
                clear_user_request_auth_data(core_request)
                self.assertNotIn("mcp", g)

        self.assertEqual(user["_id"], user_id)
        self.assertEqual(user["username"], "delegated-editor")
        self.assertEqual(delegated_store.use_access.await_count, 2)
        delegated_store.use_access.assert_awaited_with(token)
        self.assertEqual(use_access.call_count, 2)
        use_access.assert_called_with("auth_server_delegated_grants")

    async def test_delegated_scope_applies_to_both_request_types(self):
        user_id = self.app.data.insert(
            "users", [{"username": "scope-editor", "user_type": "administrator", "is_active": True}]
        )[0]
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:read"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
        ):
            async with self.app.test_request_context("/api/archive/publish/item", method="PATCH"):
                for req in (request, HttpFlaskRequest(NullEndpoint, request._get_current_object())):
                    with self.assertRaises(SuperdeskApiError) as error:
                        await set_user_request_auth_data("sdmcp_a_" + "x" * 43, req)
                    self.assertEqual(error.exception.status_code, 403)

    async def test_delegated_requests_cannot_embed_related_resources(self):
        user_id = self.app.data.insert(
            "users", [{"username": "embedded-editor", "user_type": "administrator", "is_active": True}]
        )[0]
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:read"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        token = "sdmcp_a_" + "x" * 43
        path = "/api/archive/item?embedded=%7B%22ingest_provider%22%3A1%7D"
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
        ):
            async with self.app.test_request_context(path, method="GET"):
                requests = (request, HttpFlaskRequest(NullEndpoint, request._get_current_object()))
                for req in requests:
                    with self.assertRaises(SuperdeskApiError) as error:
                        await set_user_request_auth_data(token, req)
                    self.assertEqual(error.exception.status_code, 403)

    async def test_delegated_scope_does_not_replace_user_permissions(self):
        user_id = self.app.data.insert("users", [{"username": "no-publish", "user_type": "user", "is_active": True}])[0]
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:publish"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
            patch("apps.auth.auth.get_resource_privileges", return_value={"PATCH": "publish"}),
        ):
            async with self.app.test_request_context("/api/archive/publish/item", method="PATCH"):
                with self.assertRaises(SuperdeskApiError) as error:
                    await self.app.auth.check_auth("sdmcp_a_" + "x" * 43, [], "archive_publish", "PATCH")
                self.assertEqual(error.exception.status_code, 403)

    async def test_delegated_scope_is_enforced_on_api_requests(self):
        user_id = self.app.data.insert(
            "users", [{"username": "api-scope", "user_type": "administrator", "is_active": True}]
        )[0]
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:read"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        headers = {"Authorization": "Bearer " + "sdmcp_a_" + "x" * 43}
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
        ):
            client = self.app.test_client()
            response = await client.get("/api/users", headers=headers)
            self.assertEqual(response.status_code, 200)
            response = await client.get("/api/archive/item?embedded=%7B%22ingest_provider%22%3A1%7D", headers=headers)
            self.assertEqual(response.status_code, 403)
            response = await client.post("/api/archive", headers=headers, json={"headline": "draft"})
            self.assertEqual(response.status_code, 403)

    def test_delegated_scope_routes_are_explicit_and_prefix_aware(self):
        for method, path, expected in (
            ("GET", "/api/archive/item", {"superdesk:read"}),
            ("POST", "/api/validate", {"superdesk:read"}),
            ("PATCH", "/api/archive/item", {"superdesk:write"}),
            ("PATCH", "/api/archive/publish/item", {"superdesk:publish"}),
            ("PATCH", "/api/archive/kill/item", {"superdesk:publish"}),
            ("PATCH", "/api/events/event", {"superdesk:write", "superdesk:publish"}),
            ("POST", "/api/archive/item/move", {"superdesk:write", "superdesk:publish"}),
            ("POST", "/api/archive/item/resend", {"superdesk:publish"}),
            ("GET", "/api/custom_resource", None),
            ("GET", "/api/ingest_providers", None),
            ("GET", "/api/publish_queue", None),
            ("GET", "/api/subscribers", None),
            ("POST", "/api/archive/item/lock", None),
            ("PATCH", "/api/archive/unknown/item", None),
            ("PATCH", "/archive/item", None),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(required_delegated_scopes(method, path, "api"), expected)
        self.assertEqual(required_delegated_scopes("GET", "/api/v1/archive/item", "/api", "v1"), {"superdesk:read"})

    async def test_delegated_scope_checks_grant_and_macro_before_request(self):
        user_id = self.app.data.insert(
            "users", [{"username": "scoped-editor", "user_type": "administrator", "is_active": True}]
        )[0]
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:write"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        token = "sdmcp_a_" + "x" * 43
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
        ):
            async with self.app.test_request_context("/api/archive", method="POST", json={"headline": "draft"}):
                self.assertEqual((await set_user_request_auth_data(token, request))["_id"], user_id)
            async with self.app.test_request_context("/api/archive", method="POST", json={"macro": "publish"}):
                with self.assertRaises(SuperdeskApiError) as error:
                    await set_user_request_auth_data(token, request)
                self.assertEqual(error.exception.status_code, 403)
            for value in (None, "2030-01-01T00:00:00Z"):
                async with self.app.test_request_context(
                    "/api/archive/item", method="PATCH", json={"publish_schedule": value}
                ):
                    for req in (request, HttpFlaskRequest(NullEndpoint, request._get_current_object())):
                        with self.assertRaises(SuperdeskApiError) as error:
                            await set_user_request_auth_data(token, req)
                        self.assertEqual(error.exception.status_code, 403)
            async with self.app.test_request_context("/api/archive/item", method="PUT", form={"publish_schedule": ""}):
                for req in (request, HttpFlaskRequest(NullEndpoint, request._get_current_object())):
                    with self.assertRaises(SuperdeskApiError) as error:
                        await set_user_request_auth_data(token, req)
                    self.assertEqual(error.exception.status_code, 403)
            async with self.app.test_request_context("/api/archive/item", method="PATCH", json={"headline": "edit"}):
                self.assertEqual((await set_user_request_auth_data(token, request))["_id"], user_id)
            grant["scope"] = "superdesk:write superdesk:publish"
            async with self.app.test_request_context(
                "/api/archive/item", method="PATCH", json={"publish_schedule": None}
            ):
                self.assertEqual((await set_user_request_auth_data(token, request))["_id"], user_id)
            grant["scope"] = "unsupported:read"
            async with self.app.test_request_context("/api/archive", method="GET"):
                with self.assertRaises(SuperdeskApiError):
                    await set_user_request_auth_data(token, request)

    async def test_delegated_descheduling_requires_publish_scope_after_processing(self):
        user_id = ObjectId()
        original = {"_id": "scheduled", "state": "scheduled"}
        async with self.app.test_request_context("/api/archive/scheduled", method="PATCH"):
            g.user = {"_id": user_id, "username": "editor", "user_type": "administrator"}
            g.auth = {"_id": "grant", "user": user_id, "delegated": True, "scope": "superdesk:write"}
            for archive in (get_resource_service("archive"), AsyncArchiveService()):
                with patch.object(archive, "deschedule_item", new_callable=AsyncMock) as deschedule:
                    with self.assertRaises(SuperdeskApiError) as error:
                        if isinstance(archive, AsyncArchiveService):
                            await archive.update("scheduled", {"publish_schedule": None}, original)
                        else:
                            await archive.update_async("scheduled", {"publish_schedule": None}, original)
                    self.assertEqual(error.exception.status_code, 403)
                    deschedule.assert_not_awaited()
                    g.auth["scope"] = "superdesk:write superdesk:publish"
                    deschedule.side_effect = RuntimeError("deschedule reached")
                    with self.assertRaisesRegex(RuntimeError, "deschedule reached"):
                        if isinstance(archive, AsyncArchiveService):
                            await archive.update("scheduled", {"publish_schedule": None}, original)
                        else:
                            await archive.update_async("scheduled", {"publish_schedule": None}, original)
                    deschedule.assert_awaited_once()
                    g.auth["scope"] = "superdesk:write"

    async def test_write_only_token_can_edit_but_not_deschedule_a_scheduled_item(self):
        user_id = self.app.data.insert(
            "users", [{"username": "schedule-editor", "user_type": "administrator", "is_active": True}]
        )[0]
        schedule = utcnow() + timedelta(hours=1)
        original = {
            "_id": "scheduled-test",
            "guid": "scheduled-test",
            "unique_name": "scheduled-test",
            "type": "text",
            "state": "scheduled",
            "_current_version": 1,
            "headline": "Original",
            "publish_schedule": schedule,
            "schedule_settings": {"utc_publish_schedule": schedule, "time_zone": None},
        }
        archive = get_resource_service("archive")
        await archive.create_async([original])
        grant = {"_id": "grant", "user_id": str(user_id), "client_id": "client", "scope": "superdesk:write"}
        store = type("Store", (), {"use_access": AsyncMock(return_value=grant)})()
        headers = {"Authorization": "Bearer " + "sdmcp_a_" + "x" * 43, "If-Match": original["_etag"]}
        with (
            patch("superdesk.core.auth.utils.DelegatedTokenStore", return_value=store),
            patch("superdesk.core.auth.utils.get_oauth_collection", side_effect=lambda name: name),
            patch.object(archive, "deschedule_item", new_callable=AsyncMock) as deschedule,
        ):
            client = self.app.test_client()
            response = await client.patch(
                "/api/archive/scheduled-test", headers=headers, json={"publish_schedule": None}
            )
            self.assertEqual(response.status_code, 403)
            deschedule.assert_not_awaited()
            response = await client.patch("/api/archive/scheduled-test", headers=headers, json={"headline": "Edited"})
            self.assertEqual(response.status_code, 200, await response.get_data(as_text=True))
            stored = await archive.find_one_async(None, _id="scheduled-test")
            self.assertEqual((stored["state"], stored["headline"]), ("scheduled", "Edited"))
            deschedule.assert_not_awaited()
