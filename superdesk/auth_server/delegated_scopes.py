from typing import Literal


DelegatedScope = Literal["superdesk:read", "superdesk:write", "superdesk:publish"]
READ_SCOPE: DelegatedScope = "superdesk:read"
WRITE_SCOPE: DelegatedScope = "superdesk:write"
PUBLISH_SCOPE: DelegatedScope = "superdesk:publish"
DELEGATED_SCOPES = frozenset({READ_SCOPE, WRITE_SCOPE, PUBLISH_SCOPE})


def parse_delegated_scopes(value: object) -> frozenset[str] | None:
    if not isinstance(value, str):
        return None
    parts = value.split(" ")
    if any(not part for part in parts) or len(parts) != len(set(parts)):
        return None
    scopes = frozenset(parts)
    return scopes if scopes <= DELEGATED_SCOPES else None
