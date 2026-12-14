# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import logging
from bson import ObjectId
from quart_babel import gettext as _

from superdesk.resource_fields import ID_FIELD, VERSION, LAST_UPDATED
from superdesk.core import get_app_config
from superdesk.types import DesksResourceModel
from superdesk.flask import g
from superdesk.activity import add_activity, ACTIVITY_CREATE, ACTIVITY_UPDATE
from superdesk.metadata.item import SIGN_OFF
from superdesk.eve_async.service import AsyncBaseService
from superdesk.utils import is_hashed, get_hash, compare_preferences
from superdesk import get_resource_service
from superdesk.emails import send_user_status_changed_email, send_activate_account_email, send_user_type_changed_email
from superdesk.utc import utcnow
from superdesk.privilege import get_item_privilege_name, get_privilege_list
from superdesk.errors import SuperdeskApiError
from superdesk.users.errors import UserInactiveError, UserNotRegisteredException
from superdesk.notification import push_notification
from superdesk.validation import ValidationError
from superdesk.utils import ignorecase_query
from apps.desks_async import add_member_to_desk

logger = logging.getLogger(__name__)


def get_display_name(user):
    if user.get("first_name") or user.get("last_name"):
        display_name = "%s %s" % (user.get("first_name", ""), user.get("last_name", ""))
        return display_name.strip()
    else:
        return user.get("username")


def is_admin(user):
    """Test if given user is admin.

    :param user
    """
    return user.get("user_type", "user") == "administrator"


def get_admin_privileges():
    """Get privileges for admin user."""
    return dict.fromkeys([p["name"] for p in get_privilege_list()], 1)


def get_privileges(user, role):
    """Get privileges for given user and role.

    :param user
    :param role
    """
    if is_admin(user):
        return get_admin_privileges()

    if role:
        role_privileges = role.get("privileges", {})
        return dict(list(role_privileges.items()) + list(user.get("privileges", {}).items()))

    return user.get("privileges", {})


def current_user_has_privilege(privilege):
    """Test if current user has given privilege.

    In case there is no current user we assume it's system (via worker/manage.py)
    and let it pass.

    :param privilege
    """
    if not getattr(g, "user", None):  # no user - worker can do it
        return True
    privileges = get_privileges(g.user, getattr(g, "role", None))
    return privileges.get(privilege, False)


def current_user_has_item_privilege(resource: str, item):
    """Check if current user has privilege for item."""
    return current_user_has_privilege(get_item_privilege_name(resource, item))


def is_sensitive_update(updates):
    """Test if given update is sensitive and might change user privileges."""
    return "role" in updates or "privileges" in updates or "user_type" in updates


def get_invisible_stages(user_id):
    # TODO-ASYNC[users]: Remove this once it's no longer needed
    user_desks = list(get_resource_service("user_desks").get(req=None, lookup={"user_id": user_id}))
    user_desk_ids = [d["_id"] for d in user_desks]
    return get_resource_service("stages").get_stages_by_visibility(False, user_desk_ids)


async def get_invisible_stages_async(user_id):
    user_desks = await get_resource_service("user_desks").get_async(req=None, lookup={"user_id": user_id})
    user_desk_ids = [d["_id"] async for d in user_desks]
    return await get_resource_service("stages").get_stages_by_visibility_async(False, user_desk_ids)


def set_sign_off(user):
    """
    Set sign_off property on user if it's not set already.
    """

    if SIGN_OFF not in user or user[SIGN_OFF] is None:
        sign_off_mapping = get_app_config("SIGN_OFF_MAPPING", None)
        if sign_off_mapping and sign_off_mapping in user:
            user[SIGN_OFF] = user[sign_off_mapping]
        elif SIGN_OFF in user and user[SIGN_OFF] is None:
            user[SIGN_OFF] = ""
        elif "first_name" not in user or "last_name" not in user:
            user[SIGN_OFF] = user["username"][:3].upper()
        else:
            user[SIGN_OFF] = "{first_name[0]}{last_name[0]}".format(**user)


def update_sign_off(updates):
    """
    Update sign_off property on user if the mapped field is changed.
    """

    sign_off_mapping = get_app_config("SIGN_OFF_MAPPING", None)
    if sign_off_mapping and sign_off_mapping in updates:
        updates[SIGN_OFF] = updates[sign_off_mapping]


def get_sign_off(user):
    """
    Gets sign_off property on user if it's not set already.
    """

    if SIGN_OFF not in user or user[SIGN_OFF] is None:
        set_sign_off(user)

    return user[SIGN_OFF]


class UsersService(AsyncBaseService):
    _updating_stage_visibility = True

    def __is_invalid_operation(self, user, updates, method):
        """Checks if the requested 'PATCH' or 'DELETE' operation is Invalid.

        Operation is invalid if one of the below is True:
            1. Check if the user is updating his/her own status.
            2. Check if the user is changing the role/user_type/privileges of other logged-in users.
            3. A user without 'User Management' privilege is changing status/role/user_type/privileges

        :return: error message if invalid.
        """

        if "user" in g:
            if method == "PATCH":
                if "is_active" in updates or "is_enabled" in updates:
                    if str(user["_id"]) == str(g.user["_id"]):
                        return "Not allowed to change your own status"
                    elif not current_user_has_privilege("users"):
                        return "Insufficient privileges to change user state"
                if (
                    str(user["_id"]) != str(g.user["_id"])
                    and user.get("session_preferences")
                    and is_sensitive_update(updates)
                ):
                    return "Not allowed to change the role/user_type/privileges of a logged-in user"
            elif method == "DELETE" and str(user["_id"]) == str(g.user["_id"]):
                return "Not allowed to disable your own profile."

        if method == "PATCH" and is_sensitive_update(updates) and not current_user_has_privilege("users"):
            return "Insufficient privileges to update role/user_type/privileges"

    async def is_authorized(self, **kwargs):
        if kwargs.get("method") != "PATCH" or current_user_has_privilege("users"):
            return True

        user_id = kwargs.get("user_id")
        target_user_id = kwargs.get("_id")
        return user_id is not None and target_user_id is not None and str(user_id) == str(target_user_id)

    async def __handle_status_changed_async(self, updates, user):
        enabled = updates.get("is_enabled", None)
        active = updates.get("is_active", None)

        if enabled is not None or active is not None:
            # remove active tokens
            await get_resource_service("auth").delete_action_async({"username": user.get("username")})
            updates["session_preferences"] = {}

            # send email notification
            can_send_mail = await get_resource_service("preferences").email_notification_is_enabled_async(
                user_id=user["_id"]
            )

            status = ""

            if enabled is not None:
                status = "enabled" if enabled else "disabled"

            if (status == "" or status == "enabled") and active is not None:
                status = "enabled and active" if active else "enabled but inactive"

            if can_send_mail:
                await send_user_status_changed_email([user.get("email")], status)

    async def __send_notification(self, updates, user):
        user_id = user["_id"]

        if "is_enabled" in updates and not updates["is_enabled"]:
            push_notification("user_disabled", updated=1, user_id=str(user_id))
        elif "is_active" in updates and not updates["is_active"]:
            push_notification("user_inactivated", updated=1, user_id=str(user_id))
        elif "role" in updates:
            push_notification("user_role_changed", updated=1, user_id=str(user_id))
        elif "privileges" in updates:
            added, removed, modified = compare_preferences(user.get("privileges", {}), updates["privileges"])
            if len(removed) > 0 or (1, 0) in modified.values():
                push_notification("user_privileges_revoked", updated=1, user_id=str(user_id))
            if len(added) > 0:
                await add_activity(
                    ACTIVITY_UPDATE,
                    "user {{user}} has been granted new privileges: Please re-login.",
                    self.datasource,
                    notify=[user_id],
                    user=user.get("display_name", user.get("username")),
                )
        elif "user_type" in updates:
            if not is_admin(updates):
                push_notification("user_type_changed", updated=1, user_id=str(user_id))
            else:
                await add_activity(
                    ACTIVITY_UPDATE,
                    "user {{user}} is updated to administrator: Please re-login.",
                    self.datasource,
                    notify=[user_id],
                    user=user.get("display_name", user.get("username")),
                )
        else:
            push_notification("user", updated=1, user_id=str(user_id))

    async def get_avatar_renditions(self, doc):
        # TODO-ASYNC[upload]: Upgrade to async when updating the ``upload`` module
        renditions = await get_resource_service("upload").find_one_async(req=None, _id=doc)
        return renditions.get("renditions") if renditions is not None else None

    async def handle_user_type_changed_async(self, updates, user):
        user_type = updates.get("user_type", None)

        if user_type is not None and user_type == "external":
            can_send_mail = await get_resource_service("preferences").email_notification_is_enabled_async(
                user_id=user["_id"]
            )
            if can_send_mail:
                await send_user_type_changed_email([user.get("email")])

    async def on_create_async(self, docs):
        for user_doc in docs:
            user_doc.setdefault("password_changed_on", utcnow())
            user_doc.setdefault("display_name", get_display_name(user_doc))
            user_doc.setdefault(SIGN_OFF, set_sign_off(user_doc))
            user_doc.setdefault("role", await get_resource_service("roles").get_default_role_id_async())
            if user_doc.get("avatar"):
                user_doc.setdefault("avatar_renditions", await self.get_avatar_renditions(user_doc["avatar"]))

            get_resource_service("preferences").set_user_initial_prefs(user_doc)

    async def on_created_async(self, docs):
        for user_doc in docs:
            self.__update_user_defaults(user_doc)
            await add_activity(
                ACTIVITY_CREATE,
                "created user {{user}}",
                self.datasource,
                user=user_doc.get("display_name", user_doc.get("username")),
            )
            await self.update_stage_visibility_for_user_async(user_doc)

    async def on_update_async(self, updates, original):
        """Overriding the method to:

        1. Prevent user from the below:
            a. Check if the user is updating his/her own status.
            b. Check if the user is changing the status of other logged-in users.
            c. A user without 'User Management' privilege is changing role/user_type/privileges
        2. Set Sign Off property if it's not been set already
        """
        error_message = self.__is_invalid_operation(original, updates, "PATCH")
        if error_message:
            raise SuperdeskApiError.forbiddenError(message=error_message)

        if updates.get("is_enabled", False):
            updates["is_active"] = True

        update_sign_off(updates)

        if updates.get("avatar"):
            updates["avatar_renditions"] = await self.get_avatar_renditions(updates["avatar"])

    async def on_updated_async(self, updates, user):
        if "role" in updates or "privileges" in updates:
            await get_resource_service("preferences").on_update_async(updates, user)
        await self.__handle_status_changed_async(updates, user)
        await self.handle_user_type_changed_async(updates, user)
        await self.__send_notification(updates, user)

    async def on_delete_async(self, user):
        """Overriding the method to prevent user from the below:

        1. Check if the user is updating his/her own status.
        2. Check if the user is changing the status of other logged-in users.
        3. A user without 'User Management' privilege is changing role/user_type/privileges
        """
        updates = {"is_enabled": False, "is_active": False}
        error_message = self.__is_invalid_operation(user, updates, "DELETE")
        if error_message:
            raise SuperdeskApiError.forbiddenError(message=error_message)

    async def delete_async(self, lookup):
        """
        Overriding the method to prevent from hard delete
        """
        user = super().find_one(req=None, _id=str(lookup["_id"]))
        return super().update(
            id=ObjectId(lookup["_id"]), updates={"is_enabled": False, "is_active": False}, original=user
        )

    async def __clear_locked_items(self, user_id):
        archive_service = get_resource_service("archive")
        archive_autosave_service = get_resource_service("archive_autosave")

        doc_to_unlock = {
            "lock_user": None,
            "lock_session": None,
            "lock_time": None,
            "lock_action": None,
            "force_unlock": True,
        }
        user = ObjectId(user_id) if isinstance(user_id, str) else user_id
        query = {"$or": [{"lock_user": user}, {"task.user": user, "task.desk": {"$exists": False}}]}

        items_locked_by_user = await archive_service.get_from_mongo_async(req=None, lookup=query)

        if items_locked_by_user and await items_locked_by_user.count():
            async for item in items_locked_by_user:
                # delete the item if nothing is saved so far
                if item[VERSION] == 0 and item["state"] == "draft":
                    await archive_service.delete_async(lookup={"_id": item["_id"]})
                else:
                    await archive_service.update_async(item["_id"], doc_to_unlock, item)
                    await archive_autosave_service.delete_async(lookup={"_id": item["_id"]})

    async def on_deleted_async(self, doc):
        """Overriding to add to activity stream and handle user clean up.

        1. Authenticated Sessions
        2. Locked Articles
        3. Reset Password Tokens
        """

        await add_activity(
            ACTIVITY_UPDATE,
            "disabled user {{user}}",
            self.datasource,
            user=doc.get("display_name", doc.get("username")),
        )
        await self.__clear_locked_items(str(doc["_id"]))
        await self.__handle_status_changed_async(updates={"is_enabled": False, "is_active": False}, user=doc)

    async def on_fetched_async(self, document):
        for doc in document["_items"]:
            self.__update_user_defaults(doc)

    async def on_fetched_item_async(self, doc):
        self.__update_user_defaults(doc)

    def __update_user_defaults(self, doc):
        """Set default fields for users"""
        doc.pop("password", None)

        doc.setdefault("display_name", get_display_name(doc))
        doc.setdefault("is_enabled", doc.get("is_active"))
        doc.setdefault(SIGN_OFF, set_sign_off(doc))
        doc["dateline_source"] = get_app_config("ORGANIZATION_NAME_ABBREVIATION")

    def user_is_waiting_activation(self, doc):
        return doc.get("needs_activation", False)

    def is_user_active(self, doc):
        return doc.get("is_active", False)

    async def get_role(self, user):
        if user:
            role_id = user.get("role", None)
            if role_id:
                return await get_resource_service("roles").find_one_async(_id=role_id, req=None)
        return None

    def set_privileges(self, user, role):
        user["active_privileges"] = get_privileges(user, role)

    async def get_async(self, req, lookup):
        try:
            is_author = req.args["is_author"]
        except (AttributeError, TypeError, KeyError):
            pass
        else:
            if is_author in ("0", "1"):
                lookup["is_author"] = bool(int(is_author))
            else:
                logger.warning("bad value of is_author argument ({value})".format(value=is_author))

        """filtering out inactive users and disabled users"""

        args = req.args if req and req.args else {}

        # Filtering inactive users
        if not args.get("show_inactive"):
            if lookup is not None:
                lookup["is_active"] = True
            else:
                lookup = {"is_active": True}

        # Filtering disabled users
        if not args.get("show_disabled"):
            if lookup is not None:
                lookup["is_enabled"] = True
            else:
                lookup = {"is_enabled": True}

        return await super().get_async(req, lookup)

    # TODO-ASYNC[users]: Remove this once it's no longer needed
    def get_invisible_stages(self, user_id):
        return get_invisible_stages(user_id) if user_id else []

    async def get_invisible_stages_async(self, user_id):
        return await get_invisible_stages_async(user_id) if user_id else []

    # TODO-ASYNC[users]: Remove this once it's no longer needed
    def get_invisible_stages_ids(self, user_id):
        return [str(stage["_id"]) for stage in self.get_invisible_stages(user_id)]

    async def get_invisible_stages_ids_async(self, user_id):
        return [str(stage["_id"]) for stage in await self.get_invisible_stages_async(user_id)]

    # TODO-ASYNC[users]: Upgrade this to async when updating the ``EMailRFC822FeedParser`` module
    def get_user_by_email(self, email_address):
        """Finds a user by the given email_address.

        Does a exact match.

        :param email_address:
        :type email_address: str with valid email format
        :return: user object if found.
        :rtype: dict having user details :py:class: `superdesk.users.users.UsersResource`
        :raises: UserNotRegisteredException if no user found with the given email address.
        """
        user = self.find_one(req=None, email=email_address)
        if not user:
            raise UserNotRegisteredException("No user registered with email %s" % email_address)

        return user

    # TODO-ASYNC[users]: Remove this once it's no longer needed
    def update_stage_visibility_for_users(self):
        if not self._updating_stage_visibility:
            return
        logger.info("Updating Stage Visibility Started")
        users = list(self.get(req=None, lookup=None))
        for user in users:
            self.update_stage_visibility_for_user(user)

        logger.info("Updating Stage Visibility Completed")

    async def update_stage_visibility_for_users_async(self):
        if not self._updating_stage_visibility:
            return
        logger.info("Updating Stage Visibility Started")
        users_cursor = await self.get_async(req=None, lookup=None)
        async for user in users_cursor:
            await self.update_stage_visibility_for_user_async(user)

        logger.info("Updating Stage Visibility Completed")

    # TODO-ASYNC[users]: Remove this once it's no longer needed
    def update_stage_visibility_for_user(self, user):
        if not self._updating_stage_visibility:
            return
        try:
            logger.info("Updating Stage Visibility for user {}.".format(user.get(ID_FIELD)))
            stages = self.get_invisible_stages_ids(user.get(ID_FIELD))
            self.system_update(user.get(ID_FIELD), {"invisible_stages": stages}, user)
            user["invisible_stages"] = stages
            logger.info("Updated Stage Visibility for user {}.".format(user.get(ID_FIELD)))
        except Exception:
            logger.exception("Failed to update the stage visibility " "for user: {}".format(user.get(ID_FIELD)))

    async def update_stage_visibility_for_user_async(self, user):
        if not self._updating_stage_visibility:
            return
        try:
            logger.info("Updating Stage Visibility for user {}.".format(user.get(ID_FIELD)))
            stages = await self.get_invisible_stages_ids_async(user.get(ID_FIELD))
            self.system_update(user.get(ID_FIELD), {"invisible_stages": stages}, user)
            user["invisible_stages"] = stages
            logger.info("Updated Stage Visibility for user {}.".format(user.get(ID_FIELD)))
        except Exception:
            logger.exception("Failed to update the stage visibility " "for user: {}".format(user.get(ID_FIELD)))

    def stop_updating_stage_visibility(self):
        if not get_app_config("SUPERDESK_TESTING"):
            raise RuntimeError("Only allowed during testing")
        self._updating_stage_visibility = False

    def start_updating_stage_visibility(self):
        self._updating_stage_visibility = True


class DBUsersService(UsersService):
    """
    Service class for UsersResource and should be used when AD is inactive.
    """

    async def on_create_async(self, docs):
        await super().on_create_async(docs)
        for doc in docs:
            if doc.get("password", None) and not is_hashed(doc.get("password")):
                doc["password"] = get_hash(doc.get("password"), get_app_config("BCRYPT_GENSALT_WORK_FACTOR", 12))

    async def on_created_async(self, docs):
        """Send email to user with reset password token."""
        await super().on_created_async(docs)
        reset_service = get_resource_service("reset_user_password")
        activate_ttl = get_app_config("ACTIVATE_ACCOUNT_TOKEN_TIME_TO_LIVE")
        for doc in docs:
            if self.user_is_waiting_activation(doc) and doc["user_type"] != "external":
                tokenDoc = {"user": doc["_id"], "email": doc["email"]}
                id = await reset_service.store_reset_password_token(tokenDoc, doc["email"], activate_ttl, doc["_id"])
                if not id:
                    raise SuperdeskApiError.internalError(_("Failed to send account activation email."))
                tokenDoc.update({"username": doc["username"]})

                await send_activate_account_email(tokenDoc, activate_ttl)

    async def on_update_async(self, updates, user):
        await super().on_update_async(updates, user)
        password = updates.get("password")
        if password and not is_hashed(password):
            updates["password"] = get_hash(password, get_app_config("BCRYPT_GENSALT_WORK_FACTOR", 12))

        if updates.get("first_name") or updates.get("last_name"):
            updated_user = {
                "first_name": user.get("first_name", ""),
                "last_name": user.get("last_name", ""),
                "username": user.get("username", ""),
            }
            if updates.get("first_name"):
                updated_user["first_name"] = updates.get("first_name")
            if updates.get("last_name"):
                updated_user["last_name"] = updates.get("last_name")
            updates["display_name"] = get_display_name(updated_user)

    async def update_password(self, user_id, password):
        """Update the user password.

        Returns true if successful.
        """
        user = await self.find_one_async(req=None, _id=user_id)

        if not user:
            raise SuperdeskApiError.unauthorizedError(_("User not found"))

        if not self.is_user_active(user):
            raise UserInactiveError()

        updates = {
            "password": get_hash(password, get_app_config("BCRYPT_GENSALT_WORK_FACTOR", 12)),
            "password_changed_on": utcnow(),
            LAST_UPDATED: utcnow(),
        }

        if self.user_is_waiting_activation(user):
            updates["needs_activation"] = False

        await self.patch_async(user_id, updates=updates)

    async def on_deleted_async(self, doc):
        """
        Overriding clean up reset password tokens:
        """

        await super().on_deleted_async(doc)
        await get_resource_service("reset_user_password").remove_all_tokens_for_email(doc.get("email"))

    async def _process_external_data_async(self, _data, update=False):
        data = _data.copy()
        if data.get("role"):
            role_name = data.pop("role")
            role = await get_resource_service("roles").find_one_async(req=None, name=ignorecase_query(role_name))
            if role:
                data["role"] = role["_id"]
        if not update and (data.get("desk") or get_app_config("USER_EXTERNAL_DESK")):
            desk_name = data.pop("desk", None) or get_app_config("USER_EXTERNAL_DESK")
            desk = await DesksResourceModel.get_service().find_one_raw(name=ignorecase_query(desk_name))
            if desk:
                data["desk"] = desk["_id"]
        data["needs_activation"] = False
        if update:
            data.pop("desk", None)
            data.pop("email", None)
            data.pop("username", None)
        elif data.get("username"):
            if get_app_config("USER_EXTERNAL_USERNAME_STRIP_DOMAIN"):
                data["username"] = data["username"].split("@")[0]
            data["username"] = data["username"].replace("@", ".")  # @ breaks mentioning
        validator = self._validator()
        if not validator.validate(data, update=update):
            raise ValidationError(validator.errors)
        return validator.normalized(data) if not update else data

    async def create_external_user_async(self, data):
        docs = [await self._process_external_data_async(data)]
        await self.on_create_async(docs)
        await self.create_async(docs)
        for user in docs:
            if user.get("desk"):
                await add_member_to_desk(user["desk"], user["_id"])
        return docs[0]

    async def update_external_user_async(self, _id, data):
        orig = await self.find_one_async(req=None, _id=ObjectId(_id))
        updates = await self._process_external_data_async(data, update=True)
        await self.system_update_async(ObjectId(_id), updates, orig)
