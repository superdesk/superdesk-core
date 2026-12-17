from typing import Annotated, Literal
from enum import Enum, unique
import bcrypt
from urllib.parse import urlsplit

from bson import ObjectId
from pydantic import Field, StringConstraints, field_validator, model_validator

from superdesk.core.resources import ResourceModelWithObjectId
from superdesk.core.resources.validators import validate_iunique_value_async
from superdesk.auth_server.delegated_scopes import DelegatedScope, DELEGATED_SCOPES

from superdesk.utils import gen_password

# please refer to /docs/auth_server.rst for details on scopes

"""Scopes allowed in auth_server"""


@unique
class AuthServerScope(str, Enum):
    ARCHIVE_READ = "ARCHIVE_READ"
    DESKS_READ = "DESKS_READ"
    PLANNING_READ = "PLANNING_READ"
    CONTACTS_READ = "CONTACTS_READ"
    USERS_READ = "USERS_READ"
    ASSIGNMENTS_READ = "ASSIGNMENTS_READ"
    EVENTS_READ = "EVENTS_READ"
    CONTENT_LISTS_READ = "CONTENT_LISTS_READ"


allowed_auth_server_scopes = {s.name for s in AuthServerScope}


class AuthServerClientResource(ResourceModelWithObjectId):
    name: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
        ),
        validate_iunique_value_async("auth_server_clients", "name"),
    ]
    password: str = Field(default_factory=gen_password)
    scope: Annotated[list[AuthServerScope | DelegatedScope], Field(min_length=1)]
    client_type: Literal["service", "mcp"] = "service"
    redirect_uri: str | None = None

    @field_validator("id", mode="before")
    def parse_id(cls, value: str | ObjectId | None) -> ObjectId:
        if isinstance(value, ObjectId):
            return value

        return ObjectId(value) if value and value.strip() else ObjectId()

    @field_validator("password", mode="before")
    def parse_password(cls, value: str | None) -> str:
        return gen_password() if not value or not value.strip() else value

    @field_validator("scope", mode="after")
    def parse_scope(cls, scopes: list[AuthServerScope | DelegatedScope]) -> list[AuthServerScope | DelegatedScope]:
        # Make sure to return unique only
        return list(set(scopes))

    @model_validator(mode="after")
    def validate_client_type(self):
        if self.client_type == "service":
            if any(scope in DELEGATED_SCOPES for scope in self.scope) or self.redirect_uri is not None:
                raise ValueError("Service clients cannot use delegated scopes or redirect URIs")
            return self

        if not set(self.scope) <= DELEGATED_SCOPES or not self.redirect_uri:
            raise ValueError("MCP clients require delegated scopes and a redirect URI")
        if any(char.isspace() or ord(char) < 32 for char in self.redirect_uri):
            raise ValueError("Invalid redirect URI")
        try:
            uri = urlsplit(self.redirect_uri)
            host = uri.hostname
            _ = uri.port
        except ValueError as error:
            raise ValueError("Invalid redirect URI") from error
        if (
            not host
            or uri.username is not None
            or uri.password is not None
            or uri.fragment
            or (uri.scheme != "https" and not (uri.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}))
        ):
            raise ValueError("Redirect URI must use HTTPS, except for loopback development")
        return self
