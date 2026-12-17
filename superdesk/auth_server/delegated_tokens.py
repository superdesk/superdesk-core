import hashlib
import re
import secrets
from datetime import timedelta
from typing import Any

from motor.motor_asyncio import AsyncIOMotorCollection
from pymongo import ReturnDocument

from superdesk.utc import utcnow
from .delegated_scopes import parse_delegated_scopes


ACCESS_PREFIX = "sdmcp_a_"
REFRESH_PREFIX = "sdmcp_r_"
ACCESS_LIFETIME = timedelta(minutes=15)
GRANT_LIFETIME = timedelta(days=90)
IDLE_LIFETIME = timedelta(days=30)
_TOKEN_SUFFIX = re.compile(r"^[A-Za-z0-9_-]{43}$", re.ASCII)


def get_oauth_collection(name: str) -> AsyncIOMotorCollection:
    from pymongo.write_concern import WriteConcern
    from superdesk.core import get_current_app

    return (
        get_current_app()
        .data.mongo_async.pymongo(prefix="MONGO")
        .db[name]
        .with_options(write_concern=WriteConcern(w="majority", j=True))
    )


def _fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _valid_token(token: str, prefix: str) -> bool:
    return token.startswith(prefix) and bool(_TOKEN_SUFFIX.fullmatch(token[len(prefix) :]))


class DelegatedTokenStore:
    """Store delegated grants and only the hashes of their bearer tokens."""

    def __init__(self, collection: AsyncIOMotorCollection):
        self.collection = collection

    async def issue(self, *, client_id: str, user_id: str, scope: str) -> dict[str, Any]:
        if not client_id or not user_id or not parse_delegated_scopes(scope):
            raise ValueError("A client, user and supported scope are required")

        now = utcnow()
        access = _token(ACCESS_PREFIX)
        refresh = _token(REFRESH_PREFIX)
        await self.collection.create_index("expires_at", expireAfterSeconds=0)
        await self.collection.create_index("access_hash", unique=True)
        await self.collection.create_index("refresh_hash", unique=True)
        await self.collection.create_index("used_refresh_hashes")
        await self.collection.insert_one(
            {
                "_id": secrets.token_urlsafe(32),
                "client_id": client_id,
                "user_id": user_id,
                "scope": scope,
                "access_hash": _fingerprint(access),
                "refresh_hash": _fingerprint(refresh),
                "used_refresh_hashes": [],
                "access_expires_at": now + ACCESS_LIFETIME,
                "expires_at": now + GRANT_LIFETIME,
                "last_used_at": now,
                "revoked": False,
            }
        )
        return self._response(access, refresh, scope)

    async def use_access(self, token: str) -> dict[str, Any] | None:
        if not _valid_token(token, ACCESS_PREFIX):
            return None
        now = utcnow()
        lookup = {
            "access_hash": _fingerprint(token),
            "access_expires_at": {"$gt": now},
            "expires_at": {"$gt": now},
            "last_used_at": {"$gt": now - IDLE_LIFETIME},
            "revoked": False,
        }
        projection = {"used_refresh_hashes": 0}
        grant = await self.collection.find_one(lookup, projection=projection)
        if grant is None:
            return None
        if grant["last_used_at"] < now - timedelta(minutes=1):
            return await self.collection.find_one_and_update(
                lookup,
                {"$max": {"last_used_at": now}},
                projection=projection,
                return_document=ReturnDocument.AFTER,
            )
        return grant

    async def refresh(self, *, token: str, client_id: str) -> dict[str, Any] | None:
        if not _valid_token(token, REFRESH_PREFIX) or not client_id:
            return None
        now = utcnow()
        token_hash = _fingerprint(token)
        access = _token(ACCESS_PREFIX)
        refresh = _token(REFRESH_PREFIX)
        grant = await self.collection.find_one_and_update(
            {
                "refresh_hash": token_hash,
                "client_id": client_id,
                "expires_at": {"$gt": now},
                "last_used_at": {"$gt": now - IDLE_LIFETIME},
                "revoked": False,
            },
            {
                "$set": {
                    "access_hash": _fingerprint(access),
                    "refresh_hash": _fingerprint(refresh),
                    "access_expires_at": now + ACCESS_LIFETIME,
                    "last_used_at": now,
                },
                "$addToSet": {"used_refresh_hashes": token_hash},
            },
            return_document=ReturnDocument.AFTER,
        )
        if grant is None:
            await self._revoke_reused_refresh_token(token_hash, client_id)
            return None
        response = self._response(access, refresh, grant["scope"])
        response["expires_in"] = min(response["expires_in"], max(0, int((grant["expires_at"] - now).total_seconds())))
        return response

    async def find_refresh(self, *, token: str, client_id: str) -> dict[str, Any] | None:
        if not _valid_token(token, REFRESH_PREFIX) or not client_id:
            return None
        now = utcnow()
        token_hash = _fingerprint(token)
        grant = await self.collection.find_one(
            {
                "refresh_hash": token_hash,
                "client_id": client_id,
                "expires_at": {"$gt": now},
                "last_used_at": {"$gt": now - IDLE_LIFETIME},
                "revoked": False,
            }
        )
        if grant is None:
            await self._revoke_reused_refresh_token(token_hash, client_id)
        return grant

    async def _revoke_reused_refresh_token(self, token_hash: str, client_id: str) -> None:
        await self.collection.update_one(
            {"used_refresh_hashes": token_hash, "client_id": client_id, "revoked": False},
            {"$set": {"revoked": True}},
        )

    async def revoke(self, *, token: str, client_id: str) -> bool:
        if not client_id:
            return False
        if _valid_token(token, ACCESS_PREFIX):
            token_field = "access_hash"
        elif _valid_token(token, REFRESH_PREFIX):
            token_field = "refresh_hash"
        else:
            return False
        result = await self.collection.update_one(
            {token_field: _fingerprint(token), "client_id": client_id, "revoked": False},
            {"$set": {"revoked": True}},
        )
        return result.modified_count == 1

    @staticmethod
    def _response(access: str, refresh: str, scope: str) -> dict[str, Any]:
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": int(ACCESS_LIFETIME.total_seconds()),
            "refresh_token": refresh,
            "scope": scope,
        }
