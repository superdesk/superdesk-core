"""
Superdesk OAuth support

.. versionadded:: 1.9

There is ``oauth`` resource for authenticating users by email.
Email must be provided by trusted identity service, eg. Google.

The authentication flow with js client is:

- Client opens server api url in a new window,.
- There is a redirect to auth provider (eg. Google).
- Once authenticated user is redirected back to server api url.
- There user email from auth provider is used to authenticate user.
- Template is rendered with session data which sends message to parent window and popup is closed.

.. autofunction:: auth_user

"""

import logging
import superdesk
from typing import TYPE_CHECKING, cast

from superdesk.core import get_app_config
from superdesk.flask import render_template
from apps.auth.auth import AuthResource
from apps.auth.errors import UserDisabledError
from apps.auth.service import AuthService
from superdesk.users.errors import UserInactiveError
from superdesk.validation import ValidationError

if TYPE_CHECKING:
    from superdesk.users.services import DBUsersService


RESOURCE = "oauth"
AUTHORIZED_TEMPLATE = "oauth_authorized.html"
ERROR_TEMPLATE = "oauth_error.html"


logger = logging.getLogger(__name__)


class OAuthResource(AuthResource):
    internal_resource = True


class OAuthService(AuthService):
    async def authenticate(self, document):
        if not document.get("email"):
            return
        return await superdesk.get_resource_service("auth_users").find_one_async(
            req=None, email=document["email"].lower()
        )


async def auth_user(email, userdata=None):
    """Authenticate user via email.

    This will create new session for user and render template with session data
    which is used by client to setup authentication.

    :param email: user email address
    """
    data = await authenticate_external_user(email, userdata)
    return await render_template(AUTHORIZED_TEMPLATE, data=data or {"error": 404})


async def authenticate_external_user(email, userdata=None):
    """Create a Superdesk session for an identity verified by an external provider."""
    if userdata and userdata.get("email"):
        email = userdata["email"]
    elif userdata:
        userdata.setdefault("email", email)
    data = [{"email": email}]
    if not email:
        return None
    try:
        await superdesk.get_resource_service(RESOURCE).post_async(data)
        data[0]["_id"] = str(data[0]["_id"])
        data[0]["user"] = str(data[0]["user"])
        if userdata:
            await superdesk.get_resource_service("users").update_external_user_async(data[0]["user"], userdata)
        return data[0]
    except ValueError:
        if not get_app_config("USER_EXTERNAL_CREATE") or not userdata:
            return None

    # create new user using userdata
    # and re-run auth
    try:
        user = await superdesk.get_resource_service("users").create_external_user_async(userdata)
        return await authenticate_external_user(user["email"])
    except ValidationError as err:  # can't create user, so let it fail on next iteration
        logger.error(
            "can not create user automaticaly, userdata is not valid",
            extra={
                "userdata": userdata,
                "errors": err,
            },
        )

    return None


async def resolve_external_user(email, userdata=None):
    """Resolve a verified external identity without creating a login session."""
    if userdata and userdata.get("email"):
        email = userdata["email"]
    elif userdata:
        userdata.setdefault("email", email)
    if not email:
        return None

    service = cast(OAuthService, superdesk.get_resource_service(RESOURCE))
    users = cast("DBUsersService", superdesk.get_resource_service("users"))
    user = await service.authenticate({"email": email})
    if not user and get_app_config("USER_EXTERNAL_CREATE") and userdata:
        try:
            created = await users.create_external_user_async(userdata)
        except ValidationError as err:
            logger.error(
                "can not create user automaticaly, userdata is not valid",
                extra={"userdata": userdata, "errors": err},
            )
            return None
        user = await service.authenticate({"email": created["email"]})
        userdata = None
    if not user:
        return None
    if "is_enabled" in user and not user.get("is_enabled", False):
        raise UserDisabledError()
    if not user.get("is_active", False):
        raise UserInactiveError()
    if userdata:
        await users.update_external_user_async(str(user["_id"]), userdata)
    return user


def init_app(app) -> None:
    superdesk.register_resource(RESOURCE, OAuthResource, OAuthService, _app=app)
