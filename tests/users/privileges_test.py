# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

from unittest.mock import patch

import bcrypt

from superdesk.flask import g
from superdesk import get_backend
from superdesk.tests import TestCase
from superdesk.users.services import DBUsersService, UsersService, compare_preferences


class PrivilegesTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service = UsersService("users", backend=get_backend())

    async def test_admin_has_all_privileges(self):
        user = {"user_type": "administrator"}
        self.service.set_privileges(user, None)
        self.assertEqual(user["active_privileges"]["users"], 1)

    def test_user_has_merged_privileges(self):
        user = {"user_type": "user", "privileges": {"users": 1}}
        role = {"privileges": {"archive": 1}}
        self.service.set_privileges(user, role)
        self.assertEqual(user["active_privileges"]["users"], 1)
        self.assertEqual(user["active_privileges"]["archive"], 1)

    async def test_user_with_privilege_can_change_his_role(self):
        g.user = {"user_type": "administrator"}
        ids = self.service.create([{"name": "user", "user_type": "administrator"}])
        doc_old = self.service.find_one(None, _id=ids[0])
        self.service.update(ids[0], {"role": "1"}, doc_old)
        self.assertIsNotNone(self.service.find_one(req=None, role="1"))

    async def test_patch_authorization_is_limited_to_self_or_user_managers(self):
        with patch("superdesk.users.services.current_user_has_privilege", return_value=False):
            self.assertTrue(await self.service.is_authorized(user_id="caller-id", _id="caller-id", method="PATCH"))
            self.assertFalse(await self.service.is_authorized(user_id="caller-id", _id="other-id", method="PATCH"))

        with patch("superdesk.users.services.current_user_has_privilege", return_value=True):
            self.assertTrue(await self.service.is_authorized(user_id="caller-id", _id="other-id", method="PATCH"))

    async def test_password_is_hashed_when_updated(self):
        service = DBUsersService("users", backend=get_backend())
        password = "$2not-a-valid-bcrypt-hash"
        updates = {"password": password}
        await service.on_update_async(updates, {"_id": "user-id"})
        self.assertNotEqual(updates["password"], password)
        self.assertTrue(bcrypt.checkpw(password.encode(), updates["password"].encode()))
        self.assertIn("password_changed_on", updates)

    def test_compare_preferences(self):
        original_preferences = {"unlock": 1, "archive": 1, "spike": 1, "unspike": 1, "ingest_move": 0}

        updated_preferences = {
            "unlock": 0,
            "archive": 1,
            "spike": 1,
            "ingest": 1,
            "ingest_move": 1,
        }

        added, removed, modified = compare_preferences(original_preferences, updated_preferences)
        self.assertEqual(1, len(added))
        self.assertEqual(1, len(removed))
        self.assertEqual(2, len(modified))
        self.assertTrue((1, 0) in modified.values())
        self.assertTrue((0, 1) in modified.values())
