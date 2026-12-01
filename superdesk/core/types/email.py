from typing import TypeAlias, Protocol, Any
import base64
import email.policy
from email.message import EmailMessage as BaseEmailMessage

from pydantic import ConfigDict, ValidationInfo, field_validator

from . import fields
from ..config import ConfigModel
from .model import BaseModel
from .common import DefaultNoValue

__all__ = [
    "EmailMessage",
    "EmailConfig",
    "EmailAddress",
    "EmailAttachment",
    "EmailRequest",
]

EmailAddress: TypeAlias = fields.StrippedStr | tuple[fields.StrippedStr, fields.StrippedStr]


class EmailMessage(BaseEmailMessage):
    def as_bytes(self, unixfrom=False, policy=None):
        return super().as_bytes(policy=email.policy.HTTP)

    @property
    def subject(self) -> str:
        return self["Subject"]

    @property
    def body(self) -> str | None:
        body_part = self.get_body(preferencelist=("plain",))
        return body_part.get_content() if body_part else None

    @property
    def html(self) -> str | None:
        body_part = self.get_body(preferencelist=("html",))
        return body_part.get_content().strip() if body_part else None


class EmailConfig(ConfigModel):
    server: str = "localhost"
    port: int = 25
    use_tls: bool = False
    start_tls: bool | None = None
    username: str = ""
    password: str = ""
    timeout: int = 60
    default_sender: str = "superdesk@localhost"

    #: True: Send all emails using celery tasks
    #: False: Send all emails in current asyncio event loop
    #: None: Send email using celery, if inside Quart context, otherwise sends in current asyncio event loop
    use_celery: bool | None = None


class EmailAttachment(BaseModel):
    model_config = ConfigDict(
        val_json_bytes="base64",  # Decodes incoming Base64 JSON `data` to bytes
        ser_json_bytes="base64",  # Serializes `data` to URL-safe Base64 JSON strings
        arbitrary_types_allowed=True,
        validate_assignment=True,  # Revalidate on field assignment
        populate_by_name=True,
        revalidate_instances="always",
        extra="allow",  # Allow any fields not defined in the ResourceModel/dataclass
        protected_namespaces=(),
    )

    data: bytes
    content_type: str | None = None
    filename: fields.StrippedStr | None = None
    disposition: str = "attachment"
    cid: str | None = None
    description: fields.StrippedStr | None = None
    headers: dict | None = None

    @field_validator("data", mode="before")
    @classmethod
    def _normalize_data_to_bytes(cls, v: Any, info: ValidationInfo) -> bytes:
        if isinstance(v, bytes):
            return v
        elif isinstance(v, str):
            is_serialized = info.mode == "json" or (info.context or {}).get("serialized") is True
            if not is_serialized:
                return v.encode("utf-8")

            try:
                return base64.b64decode(v, altchars=b"-_", validate=True)
            except ValueError as e:
                raise ValueError("Invalid Base64-encoded attachment data") from e
        raise TypeError(f"Expected str or bytes for attachment data, got {type(v).__name__}")


class EmailRequest(BaseModel):
    subject: fields.StrippedStr
    recipients: list[EmailAddress]
    text_body: str
    html_body: str | None = None
    sender: EmailAddress | None = None  # Defaults to ``EmailConfig.default_sender``
    cc: list[EmailAddress] | None = None
    bcc: list[EmailAddress] | None = None
    attachments: list[EmailAttachment] | None = None
    use_lock: bool = True
    use_celery: bool | None | object = DefaultNoValue


class EmailFactoryProtocol(Protocol):
    async def send(self, request: EmailRequest, raise_exceptions: bool = False) -> None:
        ...

    async def send_bulk_email(self, requests: list[EmailRequest], raise_exceptions: bool = False) -> None:
        ...
