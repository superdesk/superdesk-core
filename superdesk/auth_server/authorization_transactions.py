import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Literal
from urllib.parse import parse_qsl, urlsplit

from authlib.oauth2.rfc6749 import (
    InvalidClientError,
    InvalidRequestError,
    InvalidScopeError,
    UnauthorizedClientError,
    UnsupportedResponseTypeError,
)
from motor.motor_asyncio import AsyncIOMotorCollection
from pymongo import ReturnDocument
from pymongo.write_concern import WriteConcern
from werkzeug.datastructures import MultiDict

from superdesk.utc import utcnow

from .delegated_scopes import parse_delegated_scopes
from .quart_oauth2 import OAuth2Client


TRANSACTION_LIFETIME = timedelta(minutes=10)
_SECRET = re.compile(r"^[A-Za-z0-9_-]{43}$", re.ASCII)
_CSRF = re.compile(r"^[a-f0-9]{64}$", re.ASCII)


@dataclass(frozen=True)
class AuthorizationRequest:
    client_id: str
    redirect_uri: str
    scope: str
    code_challenge: str
    state: str


def validate_authorization_request(
    parameters: MultiDict[str, str], query_client: Callable[[str], OAuth2Client | None]
) -> AuthorizationRequest:
    if any(len(values) != 1 for _, values in parameters.lists()):
        raise InvalidRequestError("Duplicate authorization request parameter")
    client_id = parameters.get("client_id")
    redirect_uri = parameters.get("redirect_uri")
    challenge = parameters.get("code_challenge")
    if not client_id or not redirect_uri or not challenge:
        raise InvalidRequestError("Client ID, redirect URI and PKCE challenge are required")
    client = query_client(client_id)
    if client is None:
        raise InvalidClientError()
    if not client.check_grant_type("authorization_code"):
        raise UnauthorizedClientError()
    if not client.check_redirect_uri(redirect_uri):
        raise InvalidRequestError("Invalid redirect URI")
    if any(
        key in {"code", "state", "error"} for key, _ in parse_qsl(urlsplit(redirect_uri).query, keep_blank_values=True)
    ):
        raise InvalidRequestError("Redirect URI contains an OAuth response parameter")
    response_type = parameters.get("response_type")
    if not response_type:
        raise InvalidRequestError("Response type is required")
    if response_type != "code" or not client.check_response_type(response_type):
        raise UnsupportedResponseTypeError(response_type)
    scope = parameters.get("scope", "")
    if not parse_delegated_scopes(scope) or client.get_allowed_scope(scope) != scope:
        raise InvalidScopeError()
    if parameters.get("code_challenge_method") != "S256" or not _SECRET.fullmatch(challenge):
        raise InvalidRequestError("An S256 PKCE challenge is required")
    return AuthorizationRequest(
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope,
        code_challenge=challenge,
        state=parameters.get("state", ""),
    )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def csrf_token(transaction_id: str, browser_secret: str, purpose: Literal["login", "consent"]) -> str:
    if not _SECRET.fullmatch(transaction_id) or not _SECRET.fullmatch(browser_secret):
        raise ValueError("Invalid transaction or browser secret")
    return hmac.new(
        browser_secret.encode("ascii"), f"{purpose}:{transaction_id}".encode("ascii"), hashlib.sha256
    ).hexdigest()


class AuthorizationTransactionStore:
    """Persist validated requests until login and consent have completed."""

    def __init__(self, collection: AsyncIOMotorCollection):
        self.collection = collection.with_options(write_concern=WriteConcern(w="majority", j=True))

    async def create_context(
        self, authorization: AuthorizationRequest, client_name: str, client_redirect_uri: str
    ) -> str:
        context = secrets.token_urlsafe(32)
        await self.collection.create_index("expires_at", expireAfterSeconds=0)
        await self.collection.insert_one(
            {
                "_id": _hash(context),
                "kind": "client_context",
                "client_id": authorization.client_id,
                "redirect_uri": authorization.redirect_uri,
                "scope": authorization.scope,
                "code_challenge": authorization.code_challenge,
                "state": authorization.state,
                "client_name": client_name,
                "client_redirect_uri": client_redirect_uri,
                "expires_at": utcnow() + TRANSACTION_LIFETIME,
            }
        )
        return context

    async def consume_context(self, context: str, authorization: AuthorizationRequest) -> dict[str, Any] | None:
        if not _SECRET.fullmatch(context):
            return None
        return await self.collection.find_one_and_delete(
            {
                "_id": _hash(context),
                "kind": "client_context",
                "client_id": authorization.client_id,
                "redirect_uri": authorization.redirect_uri,
                "scope": authorization.scope,
                "code_challenge": authorization.code_challenge,
                "state": authorization.state,
                "expires_at": {"$gt": utcnow()},
            }
        )

    async def create(
        self, authorization: AuthorizationRequest, client_name: str = "", client_redirect_uri: str = ""
    ) -> tuple[str, str]:
        if (
            not authorization.client_id
            or not authorization.redirect_uri
            or not parse_delegated_scopes(authorization.scope)
            or not _SECRET.fullmatch(authorization.code_challenge)
        ):
            raise ValueError("A validated authorization request is required")
        transaction_id = secrets.token_urlsafe(32)
        browser_secret = secrets.token_urlsafe(32)
        await self.collection.create_index("expires_at", expireAfterSeconds=0)
        await self.collection.insert_one(
            {
                "_id": _hash(transaction_id),
                "browser_hash": _hash(browser_secret),
                "client_id": authorization.client_id,
                "redirect_uri": authorization.redirect_uri,
                "scope": authorization.scope,
                "code_challenge": authorization.code_challenge,
                "state": authorization.state,
                "client_name": client_name,
                "client_redirect_uri": client_redirect_uri,
                "user_id": None,
                "expires_at": utcnow() + TRANSACTION_LIFETIME,
            }
        )
        return transaction_id, browser_secret

    def _lookup(self, transaction_id: str, browser_secret: str) -> dict[str, Any] | None:
        if not _SECRET.fullmatch(transaction_id) or not _SECRET.fullmatch(browser_secret):
            return None
        return {
            "_id": _hash(transaction_id),
            "browser_hash": _hash(browser_secret),
            "expires_at": {"$gt": utcnow()},
        }

    async def find(self, *, transaction_id: str, browser_secret: str) -> dict[str, Any] | None:
        lookup = self._lookup(transaction_id, browser_secret)
        return None if lookup is None else await self.collection.find_one(lookup)

    async def authenticate(
        self, *, transaction_id: str, browser_secret: str, csrf: str, user_id: str
    ) -> dict[str, Any] | None:
        lookup = self._lookup(transaction_id, browser_secret)
        if (
            lookup is None
            or not user_id
            or not _CSRF.fullmatch(csrf)
            or not hmac.compare_digest(csrf_token(transaction_id, browser_secret, "login"), csrf)
        ):
            return None
        lookup["user_id"] = None
        return await self.collection.find_one_and_update(
            lookup, {"$set": {"user_id": user_id}}, return_document=ReturnDocument.AFTER
        )

    async def authenticate_saml(self, *, transaction_id: str, browser_hash: str, user_id: str) -> dict[str, Any] | None:
        if not _SECRET.fullmatch(transaction_id) or not re.fullmatch(r"[a-f0-9]{64}", browser_hash) or not user_id:
            return None
        return await self.collection.find_one_and_update(
            {
                "_id": _hash(transaction_id),
                "browser_hash": browser_hash,
                "expires_at": {"$gt": utcnow()},
                "user_id": None,
            },
            {"$set": {"user_id": user_id}},
            return_document=ReturnDocument.AFTER,
        )

    async def consume(
        self, *, transaction_id: str, browser_secret: str, csrf: str, user_id: str
    ) -> dict[str, Any] | None:
        lookup = self._lookup(transaction_id, browser_secret)
        if (
            lookup is None
            or not user_id
            or not _CSRF.fullmatch(csrf)
            or not hmac.compare_digest(csrf_token(transaction_id, browser_secret, "consent"), csrf)
        ):
            return None
        lookup["user_id"] = user_id
        return await self.collection.find_one_and_delete(lookup)
