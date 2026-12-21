# This file is part of Superdesk.
#
# Copyright 2019 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import logging
import hashlib
import hmac
import re
import secrets
import time
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from authlib.oauth2.rfc6749 import (
    InvalidGrantError,
    InvalidRequestError,
    InvalidScopeError,
    OAuth2Error,
    UnauthorizedClientError,
)
from bson import ObjectId
from bson.errors import InvalidId
from quart import current_app, make_response, redirect, render_template, request as quart_request, session
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from apps.auth.errors import CredentialsAuthError, ExternalUserError, PasswordExpiredError
from superdesk import get_resource_service
from superdesk.core.app import SuperdeskAsyncApp
from superdesk.core.module import Module
from superdesk.core.types import Request
from superdesk.core.web import Endpoint
from superdesk.types import AuthServerClientResource, UsersResourceModel, allowed_auth_server_scopes

from .authorization_codes import AuthorizationCodeStore
from .authorization_transactions import (
    AuthorizationRequest,
    AuthorizationTransactionStore,
    csrf_token,
    validate_authorization_request,
)
from .delegated_tokens import DelegatedTokenStore, get_oauth_collection
from .delegated_scopes import DELEGATED_SCOPES, parse_delegated_scopes
from .quart_oauth2 import OAuth2Server, OAuth2Client


logger = logging.getLogger(__name__)


class SuperdeskOAuth2Server(OAuth2Server):
    def init_app(self, app: SuperdeskAsyncApp, register_endpoint: bool = True):
        super().init_app(app, register_endpoint=register_endpoint)
        if self.shared_secret and register_endpoint:
            app.wsgi.register_endpoint(
                Endpoint(
                    "auth_server/revoke",
                    self.revoke_token_endpoint,
                    methods=["POST"],
                    auth=False,
                    name="auth_server.revoke_token",
                )
            )
            if app.wsgi.config.get("AUTH_SERVER_DELEGATED_BROWSER_ENABLED", False):
                app.wsgi.register_endpoint(
                    Endpoint(
                        "auth_server/authorization_context",
                        self.authorization_context_endpoint,
                        methods=["POST"],
                        auth=False,
                        name="auth_server.authorization_context",
                    )
                )
                app.wsgi.register_endpoint(
                    Endpoint(
                        "auth_server/authorize",
                        self.authorize_endpoint,
                        methods=["GET", "POST"],
                        auth=False,
                        cors=False,
                        name="auth_server.authorize",
                    )
                )

    # TODO-ASYNC[auth]: Add async support for this method
    def query_client(self, client_id: str) -> OAuth2Client | None:
        try:
            client_data = AuthServerClientResource.get_service().mongo.find_one({"_id": ObjectId(client_id)})
        except InvalidId as e:
            logger.error("Invalid 'client_id' was provided.", exc_info=e)
            return None

        if client_data is None:
            return None

        allowed_scopes: set[str] = (
            set(DELEGATED_SCOPES) if client_data.get("client_type") == "mcp" else allowed_auth_server_scopes
        )
        if client_data.get("client_type") == "mcp" and not allowed_scopes.issuperset(client_data.get("scope", [])):
            logger.warning("MCP client %s has obsolete or unsupported scopes", client_id)
            return None
        return OAuth2Client(client_data, auth_methods=["client_secret_basic"], allowed_scopes=allowed_scopes)

    def code_store(self) -> AuthorizationCodeStore:
        collection = get_oauth_collection("auth_server_authorization_codes")
        return AuthorizationCodeStore(collection)

    def token_store(self) -> DelegatedTokenStore:
        collection = get_oauth_collection("auth_server_delegated_grants")
        return DelegatedTokenStore(collection)

    def transaction_store(self) -> AuthorizationTransactionStore:
        collection = get_oauth_collection("auth_server_authorization_transactions")
        return AuthorizationTransactionStore(collection)

    async def check_login_rate(self, username: str) -> bool:
        """Bound password attempts across workers; a Redis failure prevents login."""
        address = quart_request.remote_addr or "unknown"
        user_hash = hashlib.sha256(username.casefold().encode("utf-8")).hexdigest()
        address_hash = hashlib.sha256(address.encode("utf-8")).hexdigest()
        window = int(time.time()) // 60
        async with Redis.from_url(
            current_app.config["REDIS_URL"],
            socket_timeout=1,
            socket_connect_timeout=1,
            retry=Retry(NoBackoff(), 0),
        ) as redis:
            pipe = redis.pipeline(transaction=True)
            for key in (f"oauth:login:ip:{address_hash}:{window}", f"oauth:login:user:{user_hash}:{window}"):
                pipe.incr(key)
                pipe.expire(key, 120)
            counts = await pipe.execute()
        return counts[0] <= 20 and counts[2] <= 5

    async def authenticate_password(self, username: str, password: str) -> dict | None:
        if not username or len(username) > 256 or not password or len(password) > 1024:
            return None
        if not await self.check_login_rate(username):
            return None
        try:
            user = await get_resource_service("auth_db").authenticate({"username": username, "password": password})
        except (CredentialsAuthError, ExternalUserError, PasswordExpiredError):
            return None
        if not user or not user.get("is_active") or not user.get("is_enabled", True):
            return None
        return user

    async def authorization_context_endpoint(self, request: Request) -> Any:
        oauth_request = await self.server.create_oauth2_request(None)
        try:
            parameters = (
                "client_id",
                "client_secret",
                "redirect_uri",
                "state",
                "code_challenge",
                "scope",
                "client_name",
                "client_redirect_uri",
            )
            if any(len(oauth_request.datalist.get(key, [])) > 1 for key in parameters):
                raise InvalidRequestError("Duplicate authorization context parameter")
            if any(key in oauth_request.args for key in parameters) or "client_secret" in oauth_request.form:
                raise InvalidRequestError("Use HTTP Basic client authentication")
            client = self.server.authenticate_client(oauth_request, ["client_secret_basic"])
            if not isinstance(client, OAuth2Client) or client.client_type != "mcp":
                raise UnauthorizedClientError()
            form = oauth_request.form
            if form.get("client_id") not in (None, client.client_id):
                raise InvalidRequestError("Conflicting client IDs")
            state = form.get("state", "")
            challenge = form.get("code_challenge", "")
            scope = form.get("scope", "")
            redirect_uri = form.get("redirect_uri", "")
            client_name = form.get("client_name", "")
            client_redirect_uri = form.get("client_redirect_uri", "")
            try:
                client_redirect_scheme = urlsplit(client_redirect_uri).scheme
            except ValueError as error:
                raise InvalidRequestError("Invalid authorization context") from error
            if (
                not re.fullmatch(r"[A-Za-z0-9_-]{43}", state, re.ASCII)
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge, re.ASCII)
                or not client.check_redirect_uri(redirect_uri)
                or not parse_delegated_scopes(scope)
                or client.get_allowed_scope(scope) != scope
                or not client_name
                or len(client_name) > 200
                or not client_redirect_uri
                or len(client_redirect_uri) > 2048
                or any(ord(char) < 32 or ord(char) == 127 for char in client_name + client_redirect_uri)
                or not client_redirect_scheme
            ):
                raise InvalidRequestError("Invalid authorization context")

            context = await self.transaction_store().create_context(
                AuthorizationRequest(client.client_id, redirect_uri, scope, challenge, state),
                client_name,
                client_redirect_uri,
            )
            return self.server.handle_response(
                200, {"context": context}, [("Content-Type", "application/json"), ("Cache-Control", "no-store")]
            )
        except OAuth2Error as error:
            return self.server.handle_error_response(oauth_request, error)

    async def authorize_endpoint(self, request: Request):
        # Constructing the OAuth request also applies Authlib's HTTPS requirement.
        await self.server.create_oauth2_request(None)
        store = self.transaction_store()
        transaction_id = quart_request.args.get("transaction", "")
        if quart_request.method == "GET" and not transaction_id:
            try:
                authorization = validate_authorization_request(quart_request.args, self.query_client)
            except OAuth2Error as oauth_error:
                return await self._browser_response("Invalid authorization request.", oauth_error.status_code)
            context = await store.consume_context(quart_request.args.get("context", ""), authorization)
            if not context:
                return await self._browser_response("Invalid or expired client context.", 400)
            bindings = dict(session.get("delegated_authorizations", {}))
            for existing_id, existing_secret in list(bindings.items()):
                if await store.find(transaction_id=existing_id, browser_secret=existing_secret) is None:
                    bindings.pop(existing_id)
            if len(bindings) >= 10:
                return await self._browser_response("Too many pending authorization requests.", 429)
            transaction_id, browser_secret = await store.create(
                authorization, context["client_name"], context["client_redirect_uri"]
            )
            bindings[transaction_id] = browser_secret
            session["delegated_authorizations"] = bindings
            response = redirect(f"{quart_request.path}?{urlencode({'transaction': transaction_id})}")
            return self._secure_browser_response(response)

        if len(quart_request.args.getlist("transaction")) != 1:
            return await self._browser_response("Invalid authorization request.", 400)
        bindings = dict(session.get("delegated_authorizations", {}))
        browser_secret = bindings.get(transaction_id, "")
        binding = {"transaction_id": transaction_id, "browser_secret": browser_secret}
        transaction = await store.find(**binding)
        if transaction is None:
            return await self._browser_response("This authorization request has expired or is invalid.", 400)
        if not transaction.get("client_name") or not transaction.get("client_redirect_uri"):
            return await self._browser_response("This authorization request is no longer valid. Connect again.", 400)
        client = self.query_client(transaction["client_id"])
        if not client or not client.name:
            return await self._browser_response("The integration is no longer available.", 400)
        user_name = None
        if transaction["user_id"]:
            user = await UsersResourceModel.get_service().find_by_id_raw(transaction["user_id"])
            if not user or not user.get("is_active") or not user.get("is_enabled", True):
                return await self._browser_response("The account is no longer active.", 400)
            user_name = user.get("display_name") or user.get("username") or str(user["_id"])
        error: str | None = None
        if quart_request.method == "POST":
            form = await quart_request.form
            if any(len(values) != 1 for _, values in form.lists()):
                return await self._browser_response("Invalid form submission.", 400)
            action = form.get("action", "")
            supplied_csrf = form.get("csrf", "")
            purpose: Literal["login", "consent"] = "login" if action in ("login", "saml") else "consent"
            expected_csrf = csrf_token(**binding, purpose=purpose)
            if not supplied_csrf.isascii() or not hmac.compare_digest(supplied_csrf, expected_csrf):
                return await self._browser_response("Invalid form submission.", 400)
            if action == "login" and not transaction["user_id"]:
                user = await self.authenticate_password(form.get("username", ""), form.get("password", ""))
                if user:
                    transaction = await store.authenticate(**binding, csrf=supplied_csrf, user_id=str(user["_id"]))
                    if not transaction:
                        return await self._browser_response("This authorization request is no longer valid.", 400)
                    user_name = user.get("username") or str(user["_id"])
                else:
                    error = "Login failed. Check your credentials or try again later."
            elif action == "saml" and not transaction["user_id"]:
                if not current_app.config.get("SAML_PATH") or "saml.index" not in current_app.view_functions:
                    return await self._browser_response("Single sign-on is not available.", 400)
                from superdesk.auth.saml import begin_oauth_saml

                target = await begin_oauth_saml(transaction_id, browser_secret, quart_request.path)
                nonce = secrets.token_urlsafe(24)
                page = await render_template("auth_server_continue.html", callback=target, script_nonce=nonce)
                return self._secure_browser_response(await make_response(page, 200), script_nonce=nonce)
            elif action in ("allow", "deny") and transaction["user_id"]:
                try:
                    transaction, code = await self.finish_authorization(
                        **binding, csrf=supplied_csrf, approved=action == "allow"
                    )
                except OAuth2Error:
                    return await self._browser_response("This authorization request is no longer valid.", 400)
                bindings.pop(transaction_id, None)
                session["delegated_authorizations"] = bindings
                uri = urlsplit(transaction["redirect_uri"])
                query = parse_qsl(uri.query, keep_blank_values=True)
                query.append(("code", code) if code else ("error", "access_denied"))
                if transaction["state"]:
                    query.append(("state", transaction["state"]))
                callback = urlunsplit((uri.scheme, uri.netloc, uri.path, urlencode(query), ""))
                nonce = secrets.token_urlsafe(24)
                page = await render_template("auth_server_continue.html", callback=callback, script_nonce=nonce)
                continue_response = await make_response(page, 200)
                return self._secure_browser_response(continue_response, script_nonce=nonce)
            else:
                return await self._browser_response("Invalid form submission.", 400)
        style_nonce = secrets.token_urlsafe(24)
        page = await render_template(
            "auth_server_authorize.html",
            client_name=client.name,
            downstream_client_name=transaction["client_name"],
            downstream_redirect_uri=transaction["client_redirect_uri"],
            scopes=transaction["scope"].split(" "),
            authenticated=bool(transaction["user_id"]),
            user_name=user_name,
            csrf=csrf_token(**binding, purpose="consent" if transaction["user_id"] else "login"),
            error=error,
            style_nonce=style_nonce,
            saml_enabled=bool(current_app.config.get("SAML_PATH") and "saml.index" in current_app.view_functions),
            saml_label=current_app.config.get("SAML_LABEL", "Single Sign On"),
        )
        return await self._browser_response(page, 200, style_nonce=style_nonce)

    @staticmethod
    def _secure_browser_response(response, script_nonce: str | None = None, style_nonce: str | None = None):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; form-action 'self'; frame-ancestors 'none'"
        if script_nonce:
            response.headers["Content-Security-Policy"] += f"; script-src 'nonce-{script_nonce}'"
        if style_nonce:
            response.headers["Content-Security-Policy"] += f"; style-src 'nonce-{style_nonce}'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    async def _browser_response(self, body: str, status: int, style_nonce: str | None = None):
        return self._secure_browser_response(await make_response(body, status), style_nonce=style_nonce)

    async def finish_authorization(
        self, *, transaction_id: str, browser_secret: str, csrf: str, approved: bool
    ) -> tuple[dict, str | None]:
        transactions = self.transaction_store()
        binding = {"transaction_id": transaction_id, "browser_secret": browser_secret}
        transaction = await transactions.find(**binding)
        if not transaction or not isinstance(transaction.get("user_id"), str):
            raise InvalidGrantError()
        client = self.query_client(transaction["client_id"])
        if (
            not client
            or not client.check_grant_type("authorization_code")
            or not client.check_redirect_uri(transaction["redirect_uri"])
            or not parse_delegated_scopes(transaction["scope"])
            or client.get_allowed_scope(transaction["scope"]) != transaction["scope"]
            or not await self.user_is_active(transaction["user_id"])
        ):
            raise InvalidGrantError()
        transaction = await transactions.consume(**binding, csrf=csrf, user_id=transaction["user_id"])
        if not transaction:
            raise InvalidGrantError()
        if not approved:
            return transaction, None
        code = await self.code_store().issue(
            client_id=transaction["client_id"],
            redirect_uri=transaction["redirect_uri"],
            user_id=transaction["user_id"],
            scope=transaction["scope"],
            code_challenge=transaction["code_challenge"],
        )
        return transaction, code

    async def user_is_active(self, user_id: object) -> bool:
        if not isinstance(user_id, str):
            return False
        try:
            user_object_id = ObjectId(user_id)
        except (InvalidId, TypeError):
            return False
        user = await UsersResourceModel.get_service().find_by_id_raw(user_object_id)
        return bool(user and user.get("is_active") and user.get("is_enabled", True))

    async def issue_token_endpoint(self, request: Request):
        oauth_request = await self.server.create_oauth2_request(None)
        if oauth_request.grant_type not in {"authorization_code", "refresh_token"}:
            return await self.server.create_token_response()

        try:
            parameters = ("grant_type", "client_id", "client_secret", "code", "redirect_uri", "code_verifier",
                          "refresh_token", "scope")  # fmt: skip
            if any(len(oauth_request.datalist.get(key, [])) > 1 for key in parameters):
                raise InvalidRequestError("Duplicate token request parameter")
            if any(key in oauth_request.args for key in parameters) or "client_secret" in oauth_request.form:
                raise InvalidRequestError("Use HTTP Basic client authentication and send token parameters in the body")

            client = self.server.authenticate_client(oauth_request, ["client_secret_basic"])
            if not isinstance(client, OAuth2Client) or not client.check_grant_type(oauth_request.grant_type):
                raise UnauthorizedClientError()
            body_client_id = oauth_request.form.get("client_id")
            if body_client_id and body_client_id != client.client_id:
                raise InvalidRequestError("Conflicting client IDs")
            if oauth_request.form.get("scope") is not None and not parse_delegated_scopes(oauth_request.form["scope"]):
                raise InvalidScopeError()
            tokens = self.token_store()
            if oauth_request.grant_type == "authorization_code":
                code = oauth_request.form.get("code")
                redirect_uri = oauth_request.form.get("redirect_uri")
                verifier = oauth_request.form.get("code_verifier")
                if not code or not redirect_uri or not verifier:
                    raise InvalidRequestError("Code, redirect URI and PKCE verifier are required")
                if not client.check_redirect_uri(redirect_uri):
                    raise InvalidGrantError()
                grant = await self.code_store().consume(
                    code=code, client_id=client.client_id, redirect_uri=redirect_uri, verifier=verifier
                )
                if (
                    not grant
                    or not parse_delegated_scopes(grant.get("scope"))
                    or client.get_allowed_scope(grant["scope"]) != grant["scope"]
                    or oauth_request.form.get("scope") not in (None, grant["scope"])
                    or not await self.user_is_active(grant.get("user_id"))
                ):
                    raise InvalidGrantError()
                token = await tokens.issue(client_id=client.client_id, user_id=grant["user_id"], scope=grant["scope"])
                token["user_id"] = grant["user_id"]
            else:
                refresh_token = oauth_request.form.get("refresh_token")
                if not refresh_token:
                    raise InvalidRequestError("Refresh token is required")
                grant = await tokens.find_refresh(token=refresh_token, client_id=client.client_id)
                if (
                    not grant
                    or not parse_delegated_scopes(grant.get("scope"))
                    or client.get_allowed_scope(grant["scope"]) != grant["scope"]
                    or oauth_request.form.get("scope") not in (None, grant["scope"])
                    or not await self.user_is_active(grant.get("user_id"))
                ):
                    raise InvalidGrantError()
                refreshed_token = await tokens.refresh(token=refresh_token, client_id=client.client_id)
                if not refreshed_token:
                    raise InvalidGrantError()
                token = refreshed_token
                token["user_id"] = grant["user_id"]
            return self.server.handle_response(
                200,
                token,
                [("Content-Type", "application/json"), ("Cache-Control", "no-store"), ("Pragma", "no-cache")],
            )
        except OAuth2Error as error:
            return self.server.handle_error_response(oauth_request, error)

    async def revoke_token_endpoint(self, request: Request):
        oauth_request = await self.server.create_oauth2_request(None)
        try:
            parameters = ("token", "token_type_hint", "client_id", "client_secret")
            if any(len(oauth_request.datalist.get(key, [])) > 1 for key in parameters):
                raise InvalidRequestError("Duplicate revocation request parameter")
            if any(key in oauth_request.args for key in parameters) or "client_secret" in oauth_request.form:
                raise InvalidRequestError("Use HTTP Basic client authentication and send token parameters in the body")
            client = self.server.authenticate_client(oauth_request, ["client_secret_basic"])
            if not isinstance(client, OAuth2Client) or client.client_type != "mcp":
                raise UnauthorizedClientError()
            body_client_id = oauth_request.form.get("client_id")
            if body_client_id and body_client_id != client.client_id:
                raise InvalidRequestError("Conflicting client IDs")
            token = oauth_request.form.get("token")
            if not token:
                raise InvalidRequestError("Token is required")
            await self.token_store().revoke(token=token, client_id=client.client_id)
            return self.server.handle_response(200, "", [("Cache-Control", "no-store"), ("Pragma", "no-cache")])
        except OAuth2Error as error:
            return self.server.handle_error_response(oauth_request, error)


TOKEN_ENDPOINT = "auth_server/token"
authorization = SuperdeskOAuth2Server(TOKEN_ENDPOINT)

module = Module(name="superdesk.auth_server.oauth2", init=authorization.init_app)
