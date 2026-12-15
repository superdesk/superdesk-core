import base64
import hashlib
import re
import secrets
from datetime import timedelta
from typing import Any

from motor.motor_asyncio import AsyncIOMotorCollection
from pymongo.write_concern import WriteConcern

from superdesk.utc import utcnow


_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$", re.ASCII)
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$", re.ASCII)
_CODE = re.compile(r"^[A-Za-z0-9_-]{43}$", re.ASCII)
_CODE_LIFETIME = timedelta(minutes=5)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class AuthorizationCodeStore:
    """Persist short-lived authorization codes for already-validated OAuth requests."""

    def __init__(self, collection: AsyncIOMotorCollection):
        self.collection = collection.with_options(write_concern=WriteConcern(w="majority", j=True))

    async def issue(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        user_id: str,
        scope: str,
        code_challenge: str,
    ) -> str:
        if not client_id or not redirect_uri or not user_id or not scope:
            raise ValueError("Client, redirect URI, user and scope are required")
        if not _CHALLENGE.fullmatch(code_challenge):
            raise ValueError("An S256 code challenge is required")
        code = secrets.token_urlsafe(32)
        await self.collection.create_index("expires_at", expireAfterSeconds=0)
        await self.collection.insert_one(
            {
                "_id": _digest(code),
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "user_id": user_id,
                "scope": scope,
                "code_challenge": code_challenge,
                "expires_at": utcnow() + _CODE_LIFETIME,
            }
        )
        return code

    async def consume(self, *, code: str, client_id: str, redirect_uri: str, verifier: str) -> dict[str, Any] | None:
        if not _CODE.fullmatch(code) or not _VERIFIER.fullmatch(verifier):
            return None
        return await self.collection.find_one_and_delete(
            {
                "_id": _digest(code),
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": _challenge_for(verifier),
                "expires_at": {"$gt": utcnow()},
            }
        )
