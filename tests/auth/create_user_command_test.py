# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

from superdesk import get_resource_service
from os.path import dirname, join
from superdesk.tests import TestCase, markers
from superdesk.utc import utcnow
from apps.auth.db.commands import create_user_command_handler, HashUserPasswordsCommand, ImportUsersCommand


class CreateUserCommandTestCase(TestCase):
    async def test_create_user_command(self):
        if not self.app.config.get("LDAP_SERVER"):
            user = {"username": "foo", "password": "bar", "email": "baz", "password_changed_on": utcnow()}
            await create_user_command_handler(user["username"], user["password"], user["email"], admin=True)
            auth_user = await get_resource_service("auth_db").authenticate(user)
            self.assertEqual(auth_user["username"], user["username"])

            await create_user_command_handler(user["username"], user["password"], user["email"], admin=True)
            auth_user2 = await get_resource_service("auth_db").authenticate(user)
            self.assertEqual(auth_user2["username"], user["username"])
            self.assertEqual(auth_user2["_id"], auth_user["_id"])

    async def test_create_user_command_no_update(self):
        if not self.app.config.get("LDAP_SERVER"):
            user = {"username": "foo", "password": "bar", "email": "baz", "password_changed_on": utcnow()}
            cmd = create_user_command_handler
            await cmd(user["username"], user["password"], user["email"], admin=True)
            await cmd(user["username"], "new_password", user["email"], admin=True)
            await get_resource_service("auth_db").authenticate(user)

    async def test_hash_passwords_preserves_authentication(self):
        if self.app.config.get("LDAP_SERVER"):
            self.skipTest("Database authentication is disabled")

        await create_user_command_handler("legacy", "original-password", "legacy@example.com", admin=True)
        await create_user_command_handler("existing", "existing-password", "existing@example.com", admin=True)
        auth_users = get_resource_service("auth_users")
        legacy = await auth_users.find_one_async(req=None, username="legacy")
        existing = await auth_users.find_one_async(req=None, username="existing")
        auth_users.system_update(legacy["_id"], {"password": "original-password"}, legacy)

        await HashUserPasswordsCommand().run()

        migrated = await auth_users.find_one_async(req=None, username="legacy")
        unchanged = await auth_users.find_one_async(req=None, username="existing")
        self.assertNotEqual(migrated["password"], "original-password")
        self.assertEqual(unchanged["password"], existing["password"])
        auth_db = get_resource_service("auth_db")
        await auth_db.authenticate({"username": "legacy", "password": "original-password"})
        await auth_db.authenticate({"username": "existing", "password": "existing-password"})

        await HashUserPasswordsCommand().run()
        self.assertEqual(
            (await auth_users.find_one_async(req=None, username="legacy"))["password"], migrated["password"]
        )

    async def test_import_users(self):
        """users:import is working with JSON files"""
        roles = [
            {"name": "Writer", "privileges": {}},
            {"name": "Admin", "privileges": {}},
        ]

        self.app.data.insert("roles", roles)

        cmd = ImportUsersCommand()
        fixtures_path = join(dirname(__file__), "fixtures")
        import_file = join(fixtures_path, "import_users_test.json")
        await cmd.run(None, import_file)
        users_service = get_resource_service("users")
        roles_services = get_resource_service("roles")

        found_user = users_service.find_one(req=None, username="toto")
        self.assertIsNotNone(found_user)
        role_id = roles_services.find_one(req=None, name="Writer")["_id"]
        self.assertEqual(found_user["role"], role_id)

        found_user = users_service.find_one(req=None, username="titi")
        self.assertIsNotNone(found_user)
        role_id = roles_services.find_one(req=None, name="Admin")["_id"]
        self.assertEqual(found_user["role"], role_id)

        found_user = users_service.find_one(req=None, username="invalid_no_email")
        self.assertIsNone(found_user)

        found_user = users_service.find_one(req=None, username="invalid_unknown_role")
        self.assertIsNone(found_user)

    async def test_import_users_csv(self):
        """users:import is working with CSV files"""
        roles = [
            {"name": "Writer", "privileges": {}},
            {"name": "Admin", "privileges": {}},
        ]

        self.app.data.insert("roles", roles)

        cmd = ImportUsersCommand()
        fixtures_path = join(dirname(__file__), "fixtures")
        import_file = join(fixtures_path, "import_users_test.csv")
        await cmd.run(["username", "first_name", "last_name", "sign_off", "email", "role"], import_file)
        users_service = get_resource_service("users")
        roles_services = get_resource_service("roles")

        found_user = users_service.find_one(req=None, username="mr_x")
        self.assertIsNotNone(found_user)
        role_id = roles_services.find_one(req=None, name="Writer")["_id"]
        self.assertEqual(found_user["role"], role_id)

        found_user = users_service.find_one(req=None, username="ms_x")
        self.assertIsNotNone(found_user)
        role_id = roles_services.find_one(req=None, name="Admin")["_id"]
        self.assertEqual(found_user["role"], role_id)

    async def test_import_users_no_activation_email(self):
        """users:import does not send activation email"""
        roles = [
            {"name": "Writer", "privileges": {}},
            {"name": "Admin", "privileges": {}},
        ]

        self.app.data.insert("roles", roles)

        cmd = ImportUsersCommand()
        fixtures_path = join(dirname(__file__), "fixtures")
        import_file = join(fixtures_path, "import_users_test.json")

        with self.app.mail.record_messages() as outbox:
            assert len(outbox) == 0
            await cmd.run(None, import_file)
            assert len(outbox) == 0

    async def test_import_users_activation_email(self):
        """users:import sends activation link"""
        roles = [
            {"name": "Writer", "privileges": {}},
            {"name": "Admin", "privileges": {}},
        ]

        self.app.data.insert("roles", roles)

        cmd = ImportUsersCommand()
        fixtures_path = join(dirname(__file__), "fixtures")
        import_file = join(fixtures_path, "import_users_test.json")

        with self.app.mail.record_messages() as outbox:
            assert len(outbox) == 0
            await cmd.run(None, import_file, activation_email=True)
            assert len(outbox) == 2
