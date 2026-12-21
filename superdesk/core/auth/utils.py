from datetime import timedelta

import arrow
from quart import g, session, Request as QuartRequest
from werkzeug.http import parse_options_header

from superdesk.core.types import Request as SuperdeskRequest
from superdesk.core import get_config
from superdesk import get_resource_service
from superdesk.utc import utcnow
from superdesk.resource_fields import LAST_UPDATED
from superdesk.errors import SuperdeskApiError
from superdesk.auth_server.delegated_tokens import ACCESS_PREFIX, DelegatedTokenStore, get_oauth_collection
from superdesk.auth_server.delegated_scopes import PUBLISH_SCOPE, parse_delegated_scopes
from superdesk.core.auth.delegated_scopes import is_archive_item_path, required_delegated_scopes


async def set_user_request_auth_data(auth_token: str | None, request: SuperdeskRequest | QuartRequest) -> dict:
    """Set user, role and auth data on the request and session storage.

    :param auth_token: Auth token, from the Authorization header or the session cookie.
    :param request: Superdesk Core or Quart request instance
    :returns: A dictionary of the ``user`` resource for the current user
    :raises SuperdeskApiError.unauthorizedError: If the auth token is invalid or the user is not found.
    """

    if not auth_token:
        raise SuperdeskApiError.unauthorizedError()

    user_service = get_resource_service("users")
    auth_service = get_resource_service("auth")

    delegated = auth_token.startswith(ACCESS_PREFIX)
    if delegated:
        from bson import ObjectId
        from bson.errors import InvalidId

        grant = await DelegatedTokenStore(get_oauth_collection("auth_server_delegated_grants")).use_access(auth_token)
        if not grant:
            raise SuperdeskApiError.unauthorizedError()
        scopes = parse_delegated_scopes(grant.get("scope"))
        prefix = get_config(str, "URL_PREFIX", "")
        version = get_config(str, "API_VERSION", "")
        required = required_delegated_scopes(request.method, request.path, prefix, version)
        if not scopes or required is None or not required <= scopes:
            raise SuperdeskApiError.forbiddenError(message="The delegated token does not allow this operation")
        embedded = (
            request.args.get("embedded") if isinstance(request, QuartRequest) else request.get_url_arg("embedded")
        )
        if embedded is not None:
            raise SuperdeskApiError.forbiddenError(message="Embedded resources are not allowed for delegated tokens")
        if (
            request.method in {"PATCH", "PUT"}
            and PUBLISH_SCOPE not in scopes
            and is_archive_item_path(request.path, prefix, version)
        ):
            content_type = (
                request.headers.get("Content-Type", "")
                if isinstance(request, QuartRequest)
                else (request.get_header("Content-Type") or "")
            )
            mimetype, _ = parse_options_header(content_type)
            if mimetype == "application/json" or mimetype.endswith("+json"):
                body = await request.get_json()
                if isinstance(body, dict) and "publish_schedule" in body:
                    raise SuperdeskApiError.forbiddenError(message="A publish scope is required to change scheduling")
            else:
                form = await request.form if isinstance(request, QuartRequest) else await request.get_form()
                if "publish_schedule" in form:
                    raise SuperdeskApiError.forbiddenError(message="A publish scope is required to change scheduling")
        if request.method == "POST" and request.path.rstrip("/").endswith("/archive") and PUBLISH_SCOPE not in scopes:
            is_json = request.is_json if isinstance(request, QuartRequest) else request.is_json_request()
            if is_json:
                body = await request.get_json()
                documents = body if isinstance(body, list) else [body]
                if any(not isinstance(doc, dict) or doc.get("macro") for doc in documents):
                    raise SuperdeskApiError.forbiddenError(message="A publish scope is required to run macros")
            else:
                form = await request.form if isinstance(request, QuartRequest) else await request.get_form()
                if form.get("macro"):
                    raise SuperdeskApiError.forbiddenError(message="A publish scope is required to run macros")
        try:
            user_id = ObjectId(grant["user_id"])
        except (InvalidId, TypeError):
            raise SuperdeskApiError.unauthorizedError() from None
        user_dict = await user_service.find_one_async(req=None, _id=user_id)
        if not user_dict or not user_dict.get("is_active") or not user_dict.get("is_enabled", True):
            raise SuperdeskApiError.unauthorizedError()
        auth_data = {
            "_id": grant["_id"],
            "user": user_id,
            "token": auth_token,
            "client_id": grant["client_id"],
            "delegated": True,
            "scope": grant["scope"],
            LAST_UPDATED: utcnow(),
        }
    else:
        # Using the supplied token, get the ``auth`` and ``user`` docs
        auth_data = await auth_service.find_one_async(token=auth_token, req=None)
        if not auth_data:
            raise SuperdeskApiError.unauthorizedError()

        user_id = auth_data.get("user")
        if not user_id:
            raise SuperdeskApiError.unauthorizedError()

        user_dict = await user_service.find_one_async(req=None, _id=user_id)
        if not user_dict:
            raise SuperdeskApiError.unauthorizedError()

    # Get the user role and apply privileges to the user doc
    user_role = await user_service.get_role(user_dict)
    user_service.set_privileges(user_dict, user_role)

    # Store user, role and auth data on the request and session storage
    if isinstance(request, QuartRequest):
        # Superdesk Core request instance not available, use Quart directly
        if not delegated and session.get("session_token") != auth_token:
            session["session_token"] = auth_token

        # Ignore types here, as quart.g is a proxy object and doesn't support type hints
        g.user = user_dict  # type: ignore[attr-defined]
        g.role = user_role  # type: ignore[attr-defined]
        g.auth = auth_data  # type: ignore[attr-defined]
        g.auth_value = user_id  # type: ignore[attr-defined]
        g.mcp = delegated  # type: ignore[attr-defined]
    else:
        # Use a Superdesk Core request instance (which indirectly uses Quart)
        if not delegated and request.storage.session.get("session_token") != auth_token:
            request.storage.session.set("session_token", auth_token)

        request.storage.request.set("user", user_dict)
        request.storage.request.set("role", user_role)
        request.storage.request.set("auth", auth_data)
        request.storage.request.set("auth_value", user_id)
        request.storage.request.set("mcp", delegated)

    # Update the user's last activity time if necessary
    auto = request.args.get("auto") if isinstance(request, QuartRequest) else request.get_url_arg("auto")
    if request.method in ("POST", "PUT", "PATCH") or (request.method == "GET" and not auto):
        now = utcnow()
        auth_updated = False
        session_update_seconds = get_config(int, "SESSION_UPDATE_SECONDS")
        if not delegated:
            auth_last_updated = arrow.get(auth_data[LAST_UPDATED])

            if auth_last_updated + timedelta(seconds=session_update_seconds) < now:
                await auth_service.update_session({LAST_UPDATED: now})
                auth_updated = True

        if auth_updated or not user_dict.get("last_activity_at"):
            user_service.system_update(user_id, {"last_activity_at": now, "_updated": now}, user_dict)

    return user_dict


def clear_user_request_auth_data(request: SuperdeskRequest | QuartRequest) -> None:
    """Clear user, role and auth data from the request and session storage.

    Removes all session and request data stored by ``set_user_request_auth_data``.

    :param request: Superdesk Core or Quart request instance
    """

    if isinstance(request, QuartRequest):
        session.pop("session_token", None)
        g.pop("user", None)
        g.pop("role", None)
        g.pop("auth", None)
        g.pop("auth_value", None)
        g.pop("mcp", None)
    else:
        request.storage.session.pop("session_token", None)
        request.storage.request.pop("user", None)
        request.storage.request.pop("role", None)
        request.storage.request.pop("auth", None)
        request.storage.request.pop("auth_value", None)
        request.storage.request.pop("mcp", None)
