r"""AI agents (such as the MCP server) that change items through the API.

An agent says who it is in the ``Superdesk-Agent`` header, a JSON object::

    {"agent": "superdesk-mcp", "tool": "update_article", "client": "Claude Desktop", "model": "..."}

Only ``agent`` is required. The value is JSON, so text outside ASCII travels as ``\u`` escapes and the
header stays ASCII. Every change saved while the header is on the request is logged as an ``agent_edit``
event, and the item history entry of the change is tagged with it.

A request made with a delegated MCP token (``g.mcp``) is logged as an MCP agent's whether it sends the
header or not, as the token says where it comes from. The header then only adds the tool, the app and the
model.
"""

import json
import logging
from dataclasses import dataclass, replace
from typing import Any

from superdesk.core.resources import fields
from superdesk.flask import g, request
from superdesk.utc import utcnow

from .models import AIEvent, AIEventItemType, AIEventKind, AIEventSource

logger = logging.getLogger(__name__)

AGENT_HEADER = "Superdesk-Agent"

#: Agent name the MCP server sends, logged with the ``mcp`` source
MCP_AGENT = "superdesk-mcp"

#: Longest value kept from the header, so a client cannot fill the log
MAX_VALUE_LENGTH = 200


@dataclass(frozen=True)
class AIAgent:
    agent: str
    tool: str | None = None
    client: str | None = None
    model: str | None = None

    #: The request was made with a delegated MCP token
    delegated: bool = False

    @property
    def source(self) -> AIEventSource:
        return AIEventSource.MCP if self.delegated or self.agent == MCP_AGENT else AIEventSource.API

    def to_history(self, event_id: str | None) -> dict[str, Any]:
        """The ``ai`` part of an item history entry"""

        return {
            "kind": AIEventKind.AGENT_EDIT.value,
            "event_id": event_id,
            "source": self.source.value,
            "agent": self.agent,
            "tool": self.tool,
            "client": self.client,
            "model": self.model,
        }


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None

    value = "".join(char for char in value if char.isprintable()).strip()

    return value[:MAX_VALUE_LENGTH] or None


def parse_agent_header(value: str | None) -> AIAgent | None:
    """Read the header, ``None`` when it is missing or not a JSON object naming the agent"""

    if not value:
        return None

    try:
        data = json.loads(value)
    except ValueError:
        logger.warning("Ignored an %s header that is not JSON", AGENT_HEADER)
        return None

    if not isinstance(data, dict):
        logger.warning("Ignored an %s header that is not a JSON object", AGENT_HEADER)
        return None

    agent = _clean(data.get("agent"))
    if agent is None:
        logger.warning("Ignored an %s header with no agent name", AGENT_HEADER)
        return None

    return AIAgent(
        agent=agent,
        tool=_clean(data.get("tool")),
        client=_clean(data.get("client")),
        model=_clean(data.get("model")),
    )


def get_request_agent() -> AIAgent | None:
    """The agent making the current request, ``None`` outside a request or for a person"""

    try:
        value = request.headers.get(AGENT_HEADER)
        delegated = bool(g.get("mcp"))
    except RuntimeError:
        # Not in a request, such as in a Celery task
        return None

    agent = parse_agent_header(value)
    if not delegated:
        return agent

    return replace(agent, delegated=True) if agent is not None else AIAgent(agent=MCP_AGENT, delegated=True)


def get_item_desk_id(item: dict[str, Any]) -> str | None:
    task = item.get("task")
    desk_id = task.get("desk") if isinstance(task, dict) else None

    return str(desk_id) if desk_id else None


async def record_agent_edit(
    agent: AIAgent,
    item_type: AIEventItemType,
    item: dict[str, Any],
    operation: str,
    changed_fields: list[str],
    user_id: str | None,
) -> str | None:
    """Log one change an agent made to an item and return the event ID

    Never raises: the change is already saved, and failing to log it must not fail the request.
    """

    from .events_service import AIEventsService

    try:
        event = AIEvent(
            id=fields.ObjectId(),
            kind=AIEventKind.AGENT_EDIT,
            item_type=item_type,
            item_id=str(item["_id"]),
            user_id=str(user_id) if user_id else None,
            desk_id=get_item_desk_id(item),
            content_profile=item.get("profile"),
            language=item.get("language"),
            source=agent.source,
            client=agent.client,
            requested_at=utcnow(),
            item_fields=sorted(changed_fields),
            agent=agent.agent,
            tool=agent.tool,
            agent_model=agent.model,
            operation=operation,
            outcome=None,
        )
        await AIEventsService().create([event])
    except Exception:
        logger.exception("Failed to write the ai_events entry of an agent edit")
        return None

    return str(event.id)
