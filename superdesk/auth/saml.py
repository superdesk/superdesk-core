"""
Superdesk SAML Authentication

.. versionadded:: 1.9

Configuration
~~~~~~~~~~~~~

To enable SAML auth module, add ``superdesk.auth.saml`` into :ref:`settings.installed_apps` in settings.
Setting :ref:`settings.secret_key` is also required.

Finally you have to specify :ref:`settings.saml_path` in settings where your ``settings.json`` file and
``certs`` are located. See https://github.com/onelogin/python3-saml#how-it-works for more info.

Service provider config for superdesk in ``settings.json`` file example::

    "sp": {
        "entityId": "http://example.com/api/login/saml_metadata",
        "assertionConsumerService": {
            "url": "http://example.com/api/login/saml?acs",
            "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
        },
        "singleLogoutService": {
            "url": "http://example.com/api/login/saml?sls",
            "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
        },
        "NameIDFormat": "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress",
        "x509cert": "",
        "privateKey": ""
    }

"""

import superdesk
import hashlib
import hmac
import logging
import quart
import secrets
from datetime import timedelta

from lxml import etree

from urllib.parse import urlparse

from apps.auth.errors import UserDisabledError
from superdesk.core import get_app_config
from superdesk.flask import request, redirect, make_response, session, Blueprint
from superdesk.auth import auth_user, resolve_external_user
from superdesk.auth_server.authorization_transactions import AuthorizationTransactionStore
from superdesk.auth_server.delegated_tokens import get_oauth_collection
from superdesk.utc import utcnow
from superdesk.users.errors import UserInactiveError


try:
    from onelogin.saml2.auth import OneLogin_Saml2_Auth

    imported = True
except ImportError:
    imported = False


SESSION_NAME_ID = "samlNameId"
SESSION_SESSION_ID = "samlSessionIndex"
SESSION_USERDATA_KEY = "samlUserdata"

bp = Blueprint("saml", __name__)
logger = logging.getLogger(__name__)
OAUTH_RELAY_PREFIX = "sd-oauth-"


async def begin_oauth_saml(transaction_id, browser_secret, return_path):
    auth = init_saml_auth(await prepare_request(request))
    if not auth.get_settings().is_strict():
        raise RuntimeError("Delegated SAML login requires strict SAML validation")
    relay = OAUTH_RELAY_PREFIX + secrets.token_urlsafe(32)
    target = auth.login(return_to=relay, force_authn=get_app_config("AUTH_SERVER_DELEGATED_SAML_FORCE_AUTHN", True))
    request_id = auth.get_last_request_id()
    if not request_id:
        raise RuntimeError("SAML login did not produce a request ID")
    collection = get_oauth_collection("auth_server_saml_requests")
    await collection.create_index("expires_at", expireAfterSeconds=0)
    await collection.insert_one(
        {
            "_id": hashlib.sha256(relay.encode("ascii")).hexdigest(),
            "request_id": request_id,
            "transaction_id": transaction_id,
            "browser_hash": hashlib.sha256(browser_secret.encode("ascii")).hexdigest(),
            "return_path": return_path,
            "expires_at": utcnow() + timedelta(minutes=10),
        }
    )
    return target


async def finish_oauth_saml(auth, relay):
    if not relay.isascii() or len(relay) != len(OAUTH_RELAY_PREFIX) + 43:
        return "Invalid SAML login request.", 400
    collection = get_oauth_collection("auth_server_saml_requests")
    pending = await collection.find_one_and_delete(
        {"_id": hashlib.sha256(relay.encode("ascii")).hexdigest(), "expires_at": {"$gt": utcnow()}}
    )
    if not pending or not auth.get_settings().is_strict():
        return "This SAML login request has expired or is invalid.", 400
    auth.process_response(request_id=pending["request_id"])
    if (
        auth.get_errors()
        or not auth.is_authenticated()
        or auth.get_last_response_in_response_to() != pending["request_id"]
    ):
        logger.warning("Delegated SAML authentication failed: %s", auth.get_errors())
        return "SAML authentication failed.", 400
    response_xml = auth.get_last_response_xml()
    if not response_xml:
        return "SAML authentication failed.", 400
    response = etree.fromstring(response_xml.encode("utf-8"), parser=etree.XMLParser(resolve_entities=False))
    confirmation_ids = response.xpath(
        "//saml:Assertion/saml:Subject/saml:SubjectConfirmation/saml:SubjectConfirmationData/@InResponseTo",
        namespaces={"saml": "urn:oasis:names:tc:SAML:2.0:assertion"},
    )
    if pending["request_id"] not in confirmation_ids:
        return "SAML authentication failed.", 400
    try:
        user = await resolve_external_user(auth.get_nameid(), get_userdata(auth.get_attributes()))
    except (UserDisabledError, UserInactiveError):
        return "This account is not active.", 403
    if not user:
        return "SAML authentication failed.", 403
    completion = secrets.token_urlsafe(32)
    completion_collection = get_oauth_collection("auth_server_saml_completions")
    await completion_collection.create_index("expires_at", expireAfterSeconds=0)
    await completion_collection.insert_one(
        {
            "_id": hashlib.sha256(completion.encode("ascii")).hexdigest(),
            "transaction_id": pending["transaction_id"],
            "browser_hash": pending["browser_hash"],
            "user_id": str(user["_id"]),
            "return_path": pending["return_path"],
            "expires_at": utcnow() + timedelta(minutes=10),
        }
    )
    return redirect(f"{request.path}?saml_completion={completion}", code=303)


async def finish_oauth_saml_completion(completion):
    if not completion.isascii() or len(completion) != 43:
        return "Invalid SAML login request.", 400
    completion_hash = hashlib.sha256(completion.encode("ascii")).hexdigest()
    collection = get_oauth_collection("auth_server_saml_completions")
    pending = await collection.find_one({"_id": completion_hash, "expires_at": {"$gt": utcnow()}})
    if not pending:
        return "This SAML login request has expired or is invalid.", 400
    bindings = session.get("delegated_authorizations", {})
    browser_secret = bindings.get(pending["transaction_id"], "") if isinstance(bindings, dict) else ""
    if not isinstance(browser_secret, str) or not browser_secret.isascii():
        return "This SAML login request has expired or is invalid.", 400
    browser_hash = hashlib.sha256(browser_secret.encode("ascii")).hexdigest()
    if not hmac.compare_digest(browser_hash, pending["browser_hash"]):
        return "This SAML login request has expired or is invalid.", 400
    pending = await collection.find_one_and_delete(
        {"_id": completion_hash, "browser_hash": browser_hash, "expires_at": {"$gt": utcnow()}}
    )
    if not pending:
        return "This SAML login request has expired or is invalid.", 400
    transactions = AuthorizationTransactionStore(get_oauth_collection("auth_server_authorization_transactions"))
    transaction = await transactions.authenticate_saml(
        transaction_id=pending["transaction_id"], browser_hash=browser_hash, user_id=pending["user_id"]
    )
    if not transaction:
        return "This authorization request has expired or is invalid.", 400
    return redirect(f'{pending["return_path"]}?transaction={pending["transaction_id"]}', code=303)


def init_app(app) -> None:
    app.client_config["saml_auth"] = False
    if app.config.get("SAML_PATH"):
        assert imported, "onelogin module is not available"
        app.client_config["saml_auth"] = True
        app.client_config["saml_label"] = app.config["SAML_LABEL"]
        superdesk.blueprint(bp, app)


def init_saml_auth(req):
    auth = OneLogin_Saml2_Auth(req, custom_base_path=get_app_config("SAML_PATH"))
    return auth


async def prepare_request(request: quart.Request) -> dict:
    url_data = urlparse(request.url)
    scheme = request.scheme
    server_url = get_app_config("SERVER_URL")
    if server_url:
        scheme = urlparse(server_url).scheme or request.scheme
    return {
        "https": "on" if scheme == "https" else "off",
        "http_host": request.host,
        "server_port": url_data.port,
        "script_name": request.path,
        "get_data": request.args.copy(),
        "post_data": (await request.form).copy(),
    }


USERDATA_MAPPING = {
    "displayname": "display_name",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name": "username",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/givenname": "first_name",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/surname": "last_name",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress": "email",
    "http://schemas.xmlsoap.org/claims/Group": "desk",
    "http://schemas.microsoft.com/ws/2008/06/identity/claims/role": "role",
}


def get_userdata(saml_data):
    userdata = {}
    for src, dest in USERDATA_MAPPING.items():
        try:
            userdata[dest] = saml_data[src][0]
        except (KeyError, IndexError):
            continue
    return userdata


@bp.route("/login/saml", methods=["GET", "POST"])
async def index():
    if "saml_completion" in request.args:
        if request.method != "GET" or len(request.args.getlist("saml_completion")) != 1 or len(request.args) != 1:
            return "Invalid SAML login request.", 400
        return await finish_oauth_saml_completion(request.args["saml_completion"])

    req = await prepare_request(request)
    auth = init_saml_auth(req)
    errors = []
    form = await request.form
    relay = form.get("RelayState", "")
    if relay.startswith(OAUTH_RELAY_PREFIX):
        if (
            request.method != "POST"
            or "acs" not in request.args
            or len(form.getlist("RelayState")) != 1
            or len(form.getlist("SAMLResponse")) != 1
        ):
            return "Invalid SAML login response.", 400
        return await finish_oauth_saml(auth, relay)

    if "slo" in request.args:
        name_id = None
        session_index = None
        if SESSION_NAME_ID in session:
            name_id = session[SESSION_NAME_ID]
        if SESSION_SESSION_ID in session:
            session_index = session[SESSION_SESSION_ID]
        return redirect(auth.logout(name_id=name_id, session_index=session_index))
    elif "acs" in request.args or await request.form:
        auth.process_response()
        errors = auth.get_errors()
        if len(errors) == 0:
            session[SESSION_NAME_ID] = auth.get_nameid()
            session[SESSION_SESSION_ID] = auth.get_session_index()
            session[SESSION_USERDATA_KEY] = auth.get_attributes()
        else:
            logger.error("SAML %s reason=%s", errors, auth.get_last_error_reason())
            return {
                "req": req,
                "errors": errors,
                "error_reason": auth.get_last_error_reason(),
            }
    elif "sls" in request.args:

        def dscb():
            session.clear()

        url = auth.process_slo(delete_session_cb=dscb)
        errors = auth.get_errors()
        if len(errors) == 0:
            if url is not None:
                return redirect(url)

    if session.get(SESSION_NAME_ID):
        return await auth_user(session[SESSION_NAME_ID], get_userdata(session[SESSION_USERDATA_KEY]))

    return redirect(auth.login())


@bp.route("/login/saml_metadata")
async def metadata():
    req = await prepare_request(request)
    auth = init_saml_auth(req)
    settings = auth.get_settings()
    metadata = settings.get_sp_metadata()
    errors = settings.validate_metadata(metadata)

    if len(errors) == 0:
        resp = make_response(metadata, 200)
        resp.headers["Content-Type"] = "text/xml"
    else:
        resp = make_response(", ".join(errors), 500)
    return resp
