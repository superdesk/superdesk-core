import re

from superdesk.auth_server.delegated_scopes import PUBLISH_SCOPE, READ_SCOPE, WRITE_SCOPE


_ID = r"[^/]+"
_READ_RESOURCES = (
    "activity",
    "agenda",
    "ai_actions",
    "all_saved_searches",
    "archive",
    "archive_history",
    "assignments",
    "client_config",
    "content_filters",
    "content_lists",
    "content_templates",
    "content_types",
    "desks",
    "dictionaries",
    "events",
    "events_planning_search",
    "filter_conditions",
    "highlights",
    "ingest",
    "internal_destinations",
    "macros",
    "planning",
    "planning_types",
    "privileges",
    "products",
    "roles",
    "routing_schemes",
    "search",
    "stages",
    "users",
    "vocabularies",
    "content_publishing_report",
    "publishing_performance_report",
    "production_time_report",
)


def _relative_path(path: str, prefix: str, version: str) -> str | None:
    root = "/" + "/".join(part.strip("/") for part in (prefix or "", version or "") if part.strip("/"))
    if root != "/":
        if not path.startswith(root + "/"):
            return None
        path = path[len(root) :]
    if not path.startswith("/") or path.endswith("/") or "//" in path:
        return None
    return path[1:]


def is_archive_item_path(path: str, prefix: str = "", version: str = "") -> bool:
    relative = _relative_path(path, prefix, version)
    return relative is not None and bool(re.fullmatch(rf"archive/{_ID}", relative))


def required_delegated_scopes(method: str, path: str, prefix: str = "", version: str = "") -> frozenset[str] | None:
    """Classify explicitly supported MCP routes; unknown routes are never delegated."""
    relative_path = _relative_path(path, prefix, version)
    if relative_path is None:
        return None
    path = relative_path
    if method in {"GET", "HEAD"}:
        if re.fullmatch(rf"(?:{'|'.join(_READ_RESOURCES)})(?:/{_ID})?", path) or re.fullmatch(
            rf"(?:users/{_ID}/desks|archive/{_ID}/(?:comments|related))", path
        ):
            return frozenset({READ_SCOPE})
    elif method == "POST":
        if path in {"validate", "content_filters/test", "products/test"}:
            return frozenset({READ_SCOPE})
        if path in {"agenda", "archive", "item_comments", "marked_for_highlights", "marked_for_desks"}:
            return frozenset({WRITE_SCOPE})
        if re.fullmatch(rf"ai_actions/{_ID}/run", path):
            return frozenset({WRITE_SCOPE})
        if re.fullmatch(rf"archive/{_ID}/resend", path):
            return frozenset({PUBLISH_SCOPE})
        if path in {
            "archive/translate",
            "assignments/content",
            "events",
            "ingest_providers",
            "macros",
            "planning",
        } or re.fullmatch(rf"(?:archive/{_ID}/(?:move|duplicate|rewrite)|ingest/{_ID}/fetch)", path):
            return frozenset({WRITE_SCOPE, PUBLISH_SCOPE})
    elif method in {"PATCH", "PUT"}:
        if re.fullmatch(rf"archive/(?:publish|correct|unpublish|kill|takedown|resend)/{_ID}", path):
            return frozenset({PUBLISH_SCOPE})
        if re.fullmatch(
            rf"(?:archive/{_ID}|archive/(?:spike|unspike)/{_ID}|content_lists/{_ID}/items|"
            rf"agenda/{_ID}|ai_events/{_ID}|vocabularies/{_ID}|dictionaries/{_ID})",
            path,
        ):
            return frozenset({WRITE_SCOPE})
        if re.fullmatch(rf"desks/{_ID}", path):
            return frozenset({WRITE_SCOPE, PUBLISH_SCOPE})
        if re.fullmatch(
            rf"(?:assignments/{_ID}|events/{_ID}|planning/{_ID}|"
            rf"(?:events|planning)/(?:spike|unspike|cancel|postpone|reschedule|update_time)/{_ID})",
            path,
        ):
            return frozenset({WRITE_SCOPE, PUBLISH_SCOPE})
    return None
