# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013, 2014 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

from typing import cast
import logging
import superdesk

from superdesk.flask import request
from superdesk.resource_fields import ETAG, ID_FIELD, LAST_UPDATED
from superdesk.preferences import get_user_notification_preferences
from superdesk.resource import Resource
from superdesk.eve_async.service import AsyncBaseService
from superdesk import get_backend, get_resource_service
from superdesk.types import UsersResourceModel, User
from superdesk.workflow import get_privileged_actions
from superdesk.validation import ValidationError
from quart_babel import gettext as _, lazy_gettext


_preferences_key = "preferences"
_user_preferences_key = "user_preferences"
_session_preferences_key = "session_preferences"
_privileges_key = "active_privileges"
_action_key = "allowed_actions"
logger = logging.getLogger(__name__)


def init_app(app) -> None:
    endpoint_name = "preferences"
    service = PreferencesService(endpoint_name, backend=get_backend())
    PreferencesResource(endpoint_name, app=app, service=service)
    app.on_session_end -= service.on_session_end_async
    app.on_session_end += service.on_session_end_async
    app.on_role_privileges_updated -= service.on_role_privileges_updated_async
    app.on_role_privileges_updated += service.on_role_privileges_updated_async
    superdesk.intrinsic_privilege(resource_name=endpoint_name, method=["PATCH"])


def available_user_preferences():
    available = {}
    for key, pref in superdesk.default_user_preferences.items():
        available[key] = dict()
        available[key].update(pref.value)
        for field in ("label", "category"):
            if getattr(pref, field, None):
                available[key][field] = str(getattr(pref, field))
    return available


def enhance_document_with_default_prefs(doc):
    user_prefs = doc.get(_user_preferences_key, {})
    available = available_user_preferences()
    available.update(user_prefs)

    def sync_field(field, dest, value=None):
        if not isinstance(dest, dict):
            return
        if value:
            dest[field] = str(value)
        elif dest.get(field):
            dest.pop(field, None)

    # make sure label and category are up-to-date
    for k, v in available.items():
        default = superdesk.default_user_preferences.get(k)
        if default:
            sync_field("label", v, default.label)
            sync_field("category", v, default.category)

    doc[_user_preferences_key] = available


class PreferencesResource(Resource):
    datasource = {
        "source": "users",
        "projection": {
            _session_preferences_key: 1,
            _user_preferences_key: 1,
            _privileges_key: 1,
            _action_key: 1,
            "_etag": 1,
            "role": 1,
            "user_type": 1,
            "privileges": 1,
        },
    }
    schema = {
        _session_preferences_key: {"type": "dict", "required": True, "allow_unknown": True},
        _user_preferences_key: {"type": "dict", "required": True, "allow_unknown": True},
        _privileges_key: {"type": "dict", "allow_unknown": True, "readonly": True},
        _action_key: {"type": "list", "readonly": True},
        # we need these to get user/role info
        "role": {"type": "string", "readonly": True},
        "user_type": {"type": "string", "readonly": True},
        "privileges": {"type": "dict", "readonly": True},
    }
    allow_unknown = False
    resource_methods = []
    item_methods = ["GET", "PATCH"]
    merge_nested_documents = True

    superdesk.register_default_user_preference(
        "feature:preview",
        {
            "type": "bool",
            "enabled": False,
            "default": False,
            "privileges": ["feature_preview"],
        },
        label=lazy_gettext("Enable Feature Preview"),
        category=lazy_gettext("feature"),
    )

    superdesk.register_default_user_preference(
        "archive:view",
        {
            "type": "string",
            "allowed": ["mgrid", "compact"],
            "view": "mgrid",
            "default": "mgrid",
        },
        label=lazy_gettext("Users archive view format"),
        category=lazy_gettext("archive"),
    )

    superdesk.register_default_user_preference(
        "application:theme",
        {
            "type": "string",
            "allowed": ["light-ui", "dark-ui"],
            "theme": "light-ui",
        },
    )

    superdesk.register_default_user_preference(
        "singleline:view",
        {
            "type": "bool",
            "enabled": None,
            "default": False,
        },
        label=lazy_gettext("Enable Single Line View"),
        category=lazy_gettext("rows"),
    )

    superdesk.register_default_user_preference(
        "editor:theme",
        {
            "type": "string",
            "theme": "",
        },
    )

    superdesk.register_default_user_preference("workqueue:items", {"items": []})

    superdesk.register_default_user_preference("dashboard:ingest", {"providers": []})

    superdesk.register_default_user_preference(
        "agg:view",
        {
            "active": {},
        },
    )

    superdesk.register_default_user_preference("templates:recent", {})

    superdesk.register_default_user_preference(
        "dateline:located",
        {
            "type": "dict",
        },
        label=lazy_gettext("Located"),
        category=lazy_gettext("article_defaults"),
    )

    superdesk.register_default_user_preference(
        "categories:preferred",
        {
            "type": "dict",
            "selected": {},
        },
        label=lazy_gettext("Preferred Categories"),
        category=lazy_gettext("categories"),
    )

    superdesk.register_default_user_preference(
        "desks:preferred",
        {
            "type": "dict",
            "selected": {},
        },
        label=lazy_gettext("Preferred Desks"),
        category=lazy_gettext("desks"),
    )

    superdesk.register_default_user_preference(
        "article:default:place",
        {"type": "list", "place": []},
        label=lazy_gettext("Place"),
        category=lazy_gettext("article_defaults"),
    )

    superdesk.register_default_user_preference(
        "spellchecker:status", {"type": "bool", "enabled": True, "default": True}
    )

    superdesk.register_default_user_preference(
        "contacts:view",
        {
            "type": "string",
            "allowed": ["mgrid", "compact"],
            "view": "mgrid",
            "default": "mgrid",
        },
        label=lazy_gettext("Users contacts view format"),
        category=lazy_gettext("contacts"),
    )

    superdesk.register_default_user_preference("destination:active", {})

    superdesk.register_default_user_preference("extensions", {})

    superdesk.register_default_user_preference(
        "search:filters_panel_open", {"type": "bool", "enabled": True, "default": True}
    )

    superdesk.register_default_user_preference("masterdesk:desks", {})

    superdesk.register_default_user_preference("editor:char_limit_ui", {})
    superdesk.register_default_user_preference("editor:pinned_widget", {})

    superdesk.register_default_session_preference("scratchpad:items", [])
    superdesk.register_default_session_preference("desk:last_worked", "")
    superdesk.register_default_session_preference("desk:items", [])
    superdesk.register_default_session_preference("stage:items", [])
    superdesk.register_default_session_preference("pinned:items", [])

    # @deprecated, keep to avoid validation error
    superdesk.register_default_user_preference("mark_for_user:notification", {})
    superdesk.register_default_user_preference("assignment:notification", {})


class PreferencesService(AsyncBaseService):
    async def on_session_end_async(self, user_id, session_id, is_last_session):
        users_service = UsersResourceModel.get_service()

        if is_last_session:
            await users_service.system_update(user_id, {_session_preferences_key: {}})
        else:
            user_doc = await users_service.find_by_id_raw(user_id)
            session_prefs = user_doc.get(_session_preferences_key, {}).copy()

            if not isinstance(session_id, str):
                session_id = str(session_id)

            if session_id in session_prefs:
                del session_prefs[session_id]
                await users_service.system_update(user_id, {_session_preferences_key: session_prefs})

    async def set_session_based_prefs(self, session_id, user_id):
        service = get_resource_service("users")
        user_doc = await service.find_one_async(req=None, _id=user_id)

        session_prefs = user_doc.get(_session_preferences_key, {})
        available = dict(superdesk.default_session_preferences)
        if available.get("desk:last_worked") == "" and user_doc.get("desk"):
            available["desk:last_worked"] = user_doc.get("desk")

        session_prefs.setdefault(str(session_id), available)
        await service.system_update_async(user_id, {_session_preferences_key: session_prefs}, user_doc)

    def set_user_initial_prefs(self, user_doc):
        if isinstance(user_doc, UsersResourceModel):
            if not user_doc.user_preferences:
                orig_user_prefs = user_doc.preferences or {}
                available = available_user_preferences()
                available.update(orig_user_prefs)
                user_doc.user_preferences = available
        else:
            if _user_preferences_key not in user_doc:
                orig_user_prefs = user_doc.get(_preferences_key, {})
                available = available_user_preferences()
                available.update(orig_user_prefs)
                user_doc[_user_preferences_key] = available

    async def find_one_async(self, req, **lookup):
        session = await get_resource_service("sessions").find_one_async(req=None, _id=lookup["_id"])
        user_id = session["user"] if session else lookup["_id"]

        doc = await UsersResourceModel.get_service().find_by_id_raw(user_id)
        if doc:
            doc["_id"] = session["_id"] if session else user_id
        return doc

    async def on_fetched_item_async(self, doc):
        session_id = request.view_args["_id"]
        session_prefs = doc.get(_session_preferences_key, {}).get(session_id, {})
        doc[_session_preferences_key] = session_prefs
        await self.enhance_document_with_user_privileges_async(doc)
        enhance_document_with_default_prefs(doc)
        self._filter_preferences_by_privileges(doc)

    async def on_update_async(self, updates, original):
        existing_user_preferences = original.get(_user_preferences_key, {}).copy()
        existing_session_preferences = original.get(_session_preferences_key, {}).copy()

        self.update_user_prefs(updates, existing_user_preferences)
        session_id = request.view_args["_id"]
        self.update_session_prefs(updates, existing_session_preferences, session_id)

    def update_session_prefs(self, updates, existing_session_preferences, session_id):
        session_prefs = updates.get(_session_preferences_key)
        if session_prefs is not None:
            for k in (k for k, v in session_prefs.items() if k not in superdesk.default_session_preferences):
                raise ValidationError(_("Invalid preference: {preference}").format(preference=k))

            existing = existing_session_preferences.get(session_id, {})
            existing.update(session_prefs)
            existing_session_preferences[session_id] = existing
            updates[_session_preferences_key] = existing_session_preferences

    def update_user_prefs(self, updates, existing_user_preferences):
        user_prefs = updates.get(_user_preferences_key)
        if user_prefs is not None:
            # check if the input is validated against the default values
            for k in (k for k in user_prefs if k not in superdesk.default_user_preferences):
                raise ValidationError(_("Invalid preference: {preference}").format(preference=k))

            existing_user_preferences.update(user_prefs)
            updates[_user_preferences_key] = existing_user_preferences

    async def update_async(self, id, updates, original):
        session = await get_resource_service("sessions").find_one_async(req=None, _id=original["_id"])
        original_unpatched = self.backend.find_one(self.datasource, req=None, _id=session["user"])
        updated = original_unpatched.copy()
        for key in (_session_preferences_key, _user_preferences_key):
            if key in updates:
                updated[key] = updates[key]
        updated.pop(ETAG, None)
        updated.pop(LAST_UPDATED, None)
        del updated["_id"]
        res = await super().update_async(original_unpatched["_id"], updated, original_unpatched)
        updates.update(updated)
        # Return only the patched session prefs
        session_prefs = updates.get(_session_preferences_key, {}).get(str(original["_id"]), {})
        updates[_session_preferences_key] = session_prefs
        await self.enhance_document_with_user_privileges_async(updates)
        enhance_document_with_default_prefs(updates)
        return res

    async def enhance_document_with_user_privileges_async(self, user_doc):
        users_service = get_resource_service("users")
        role_doc = await users_service.get_role(user_doc)
        users_service.set_privileges(user_doc, role_doc)
        user_doc[_action_key] = get_privileged_actions(user_doc[_privileges_key])

    async def get_user_preference_async(self, user_id):
        """
        This function returns preferences for the user.
        """
        doc = await UsersResourceModel.get_service().find_by_id_raw(user_id)
        if doc is None:
            return {}
        prefs = doc.get(_user_preferences_key, {})
        return prefs

    async def email_notification_is_enabled_async(self, user_id=None) -> bool:
        """
        This function checks if email notification is enabled or not based on the preferences.
        """
        if user_id:
            user = await UsersResourceModel.get_service().find_by_id_raw(user_id)
            if not user:
                return False
            return get_user_notification_preferences(cast(User, user))["email"]
        return False

    async def is_authorized(self, **kwargs):
        """
        Returns False if logged-in user is trying to update other user's or session's privileges.

        :param kwargs:
        :return: True if authorized, False otherwise
        """
        if not kwargs.get("_id") or not kwargs.get("user_id"):
            return False

        session = await get_resource_service("sessions").find_one_async(req=None, _id=kwargs.get("_id"))
        if not session:
            return False

        return str(kwargs.get("user_id")) == str(session.get("user"))

    async def on_role_privileges_updated_async(self, role, role_users):
        """Runs when user privilage has been updated.

        Update the session for active user so that preferences can be reloaded.

        :param dict role: role getting updated
        :param list role_users: list of user belonging to the role.
        """
        if not role_users or not role:
            return

        logger.info("On_Role_Privileges_Updated: Updating Users for Role:{}.".format(role.get(ID_FIELD)))
        for user in role_users:
            try:
                await super().update_async(user[ID_FIELD], {}, user)
            except Exception:
                logger.warning(
                    "On_Role_Privileges_Updated:Failed to update user:{} with role:{}.".format(
                        user.get(ID_FIELD), role.get(ID_FIELD)
                    ),
                    exc_info=True,
                )

    def _filter_preferences_by_privileges(self, doc):
        privileges = doc[_privileges_key]
        preferences = doc[_user_preferences_key]

        def has_missing_privileges(prefs):
            prefs = prefs if isinstance(prefs, list) else [prefs]
            return [priv for pref in prefs for priv in pref.get("privileges", []) if not privileges.get(priv)]

        doc[_user_preferences_key] = {k: v for k, v in preferences.items() if not has_missing_privileges(v)}
