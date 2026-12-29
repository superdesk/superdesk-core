import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from bson import ObjectId
from quart_babel import gettext

from superdesk import get_resource_service
from superdesk.core import get_current_app, get_current_async_app
from superdesk.core.resources import AsyncResourceService, fields
from superdesk.errors import SuperdeskApiError
from superdesk.utc import utcnow

from .agents import get_request_agent
from .errors import AIErrorKind
from .models import (
    SHORT_OUTPUT_ACTION_TYPES,
    AIAction,
    AIEvent,
    AIEventItemType,
    AIEventKind,
    AIEventOutcome,
    AIEventSource,
    AIEventStatus,
    AIProvider,
    AIUserAction,
)
from .prompts import USER_ACTIONS
from .providers.base import CompletionResult

logger = logging.getLogger(__name__)

#: Item history operation of an AI answer put into the item
AI_ACTION_HISTORY_OPERATION = "ai_action"


@dataclass
class AIRunRecord:
    """What one run of an AI action produced, for the run log.

    The record carries the action and the provider it was run with, the model asked for, the item
    identified by ``item_id``, ``content_profile`` and ``language``, the two timestamps, the size of
    the text sent and received, and either the provider result with the suggestions read out of it
    or the kind of failure. The article text itself is never part of it, only ``input_chars`` and
    ``output_chars``, so the log cannot become a second copy of the content of every item an action
    is run against.

    ``provider`` is the stored provider, credentials included, so anything writing this record out
    has to pick the fields it needs rather than serialise it whole.
    """

    action: AIAction
    provider: AIProvider
    item_id: str
    model_requested: str
    requested_at: datetime
    responded_at: datetime
    input_chars: int
    content_profile: str | None = None
    language: str | None = None
    user_id: str | None = None
    desk_id: str | None = None
    source: AIEventSource = AIEventSource.API
    client: str | None = None

    #: Fields the answers are meant for
    item_fields: list[str] = field(default_factory=list)

    result: CompletionResult | None = None
    suggestions: list[str] = field(default_factory=list)
    error_kind: AIErrorKind | None = None
    error_message: str | None = None

    @property
    def latency_ms(self) -> int:
        return int((self.responded_at - self.requested_at).total_seconds() * 1000)

    @property
    def output_chars(self) -> int:
        return len(self.result.content) if self.result is not None else 0


def build_event(record: AIRunRecord) -> AIEvent:
    """Turn the record of one run into the ``ai_events`` entry for it

    Only the fields the log needs are taken from the provider: it holds the credentials the run was
    made with, and every holder of ``ai_studio`` can read the log.
    """

    result = record.result
    keeps_suggestions = record.action.action_type in SHORT_OUTPUT_ACTION_TYPES

    return AIEvent(
        # The ID is generated here rather than left to the field's default factory: the pydantic
        # mypy plugin runs with ``warn_required_dynamic_aliases``, which makes a field with alias
        # choices, as the resource ID has, a required argument of the constructor.
        id=fields.ObjectId(),
        kind=AIEventKind.ACTION_RUN,
        item_type=AIEventItemType.ARCHIVE,
        item_id=record.item_id,
        item_fields=list(record.item_fields),
        action_id=record.action.id,
        action_type=record.action.action_type,
        action_name=record.action.name,
        action_parameters=record.action.parameters.to_dict(),
        provider_id=record.provider.id,
        provider_type=record.provider.provider_type,
        model_requested=record.model_requested,
        model_reported=result.model if result is not None else None,
        user_id=record.user_id,
        desk_id=record.desk_id,
        content_profile=record.content_profile,
        language=record.language,
        source=record.source,
        client=record.client,
        requested_at=record.requested_at,
        responded_at=record.responded_at,
        latency_ms=record.latency_ms,
        input_chars=record.input_chars,
        output_chars=record.output_chars,
        input_tokens=result.input_tokens if result is not None else None,
        output_tokens=result.output_tokens if result is not None else None,
        finish_reason=result.finish_reason if result is not None else None,
        status=AIEventStatus.ERROR if record.error_kind is not None else AIEventStatus.OK,
        error_kind=record.error_kind,
        error_message=record.error_message,
        suggestions=list(record.suggestions) if keeps_suggestions else [],
    )


async def record_run(record: AIRunRecord) -> str | None:
    """Store the log entry for one run of an AI action and return its ID

    Never raises. It is awaited on the success path, where a failure would turn a good run into a
    500, and while a provider failure is being handled, where it would hide the error the client
    has to be told about. A run that could not be logged is answered with no event ID.
    """

    try:
        event = build_event(record)
        await AIEventsService().create([event])
    except Exception:
        logger.exception("Failed to write the ai_events entry of an AI action run")
        return None

    return str(event.id)


class AIEventsService(AsyncResourceService[AIEvent]):
    """Service for the ``ai_events`` resource.

    Entries are written by the run flow and by agent edits, and are a record of what happened, so
    nothing about them can be edited afterwards. The only update a client can make is reporting what
    was done with the answers of a run, which is what ``outcome``, ``applied_index`` and
    ``user_action`` are for.
    """

    #: Fields a client may send in an update, every other one is rejected
    OUTCOME_FIELDS = frozenset({"outcome", "applied_index", "user_action"})

    #: Outcomes that mean one of the answers was used, so ``applied_index`` can name which. A tuple
    #: rather than a set: membership then compares with ``==``, which matches the plain string of a
    #: payload against the enum member, where a set would compare hashes and never match.
    APPLIED_OUTCOMES = (AIEventOutcome.ACCEPTED, AIEventOutcome.EDITED)

    #: User actions that put an answer into an item, which the item history records
    APPLYING_USER_ACTIONS = (AIUserAction.APPLY, AIUserAction.CREATE_ARTICLE, AIUserAction.CREATE_UPDATE)

    #: User actions that mean an answer was used, so they go with an applied outcome. A copy is a use too,
    #: even though the answer went somewhere else than this item.
    USED_USER_ACTIONS = APPLYING_USER_ACTIONS + (AIUserAction.COPY,)

    async def on_update(self, updates: dict[str, Any], original: AIEvent) -> None:
        rejected = sorted(set(updates) - self.OUTCOME_FIELDS)
        if rejected:
            raise SuperdeskApiError.badRequestError(
                gettext("Only the outcome of an AI event can be updated, not: {fields}").format(
                    fields=", ".join(rejected)
                )
            )

        if not set(updates) & self.OUTCOME_FIELDS:
            raise SuperdeskApiError.badRequestError(gettext("Nothing to report: send an outcome or a user action"))

        if original.kind == AIEventKind.AGENT_EDIT:
            raise SuperdeskApiError.badRequestError(gettext("An agent edit has no outcome to report"))

        if original.status == AIEventStatus.ERROR:
            raise SuperdeskApiError.badRequestError(gettext("A failed run has no answers to report on"))

        self._validate_user_action(updates, original)
        self._validate_outcome(updates, original)

        # Stamped by the server so the delay between a run and the decision about it can be
        # measured from entries a client cannot backdate
        updates["outcome_at"] = utcnow()

        await super().on_update(updates, original)

    async def on_updated(self, updates: dict[str, Any], original: AIEvent) -> None:
        await super().on_updated(updates, original)

        # The item history says AI was used when an answer is put into the item. A copy went elsewhere,
        # so on its own it is not this item's history; an apply after a copy is.
        user_action = self._applied_user_action(updates, original)
        outcome = updates.get("outcome", original.outcome)
        if user_action is not None and outcome in self.APPLIED_OUTCOMES:
            await write_used_history(original, updates, user_action)

    def _applied_user_action(self, updates: dict[str, Any], original: AIEvent) -> str | None:
        """The user action that put the answer into the item with this report, ``None`` when none did

        A report with an applied outcome and no user action at all, from a client that does not send one,
        means the answer was applied.
        """

        if "user_action" in updates:
            user_action = updates["user_action"]
        elif original.user_action is not None:
            user_action = original.user_action
        elif updates.get("outcome") in self.APPLIED_OUTCOMES:
            user_action = AIUserAction.APPLY
        else:
            return None

        if user_action is None:
            return None

        user_action = AIUserAction(user_action)
        return user_action.value if user_action in self.APPLYING_USER_ACTIONS else None

    def _validate_user_action(self, updates: dict[str, Any], original: AIEvent) -> None:
        """Check the user action is one the action type offers

        A user action that means the answer was used (apply, copy, create) with no outcome is reported as
        ``accepted``, as that is what it means.
        """

        user_action = updates.get("user_action")
        if user_action is None:
            return

        allowed = USER_ACTIONS.get(original.action_type, ()) if original.action_type else ()
        if user_action not in allowed:
            raise SuperdeskApiError.badRequestError(
                gettext("'user_action' '{value}' is not one of: {allowed}").format(
                    value=user_action, allowed=", ".join(action.value for action in allowed)
                )
            )

        if user_action in self.USED_USER_ACTIONS and "outcome" not in updates:
            if original.outcome not in self.APPLIED_OUTCOMES:
                updates["outcome"] = AIEventOutcome.ACCEPTED.value

    def _validate_outcome(self, updates: dict[str, Any], original: AIEvent) -> None:
        """Check a report against the answers the run it is about produced

        An outcome can be reported more than once, an accepted suggestion that is later edited for
        instance, but never back to ``pending``: that is the state of an event nobody has decided
        about yet, so reporting it would erase a decision rather than record one.

        An outcome that means no answer was used clears ``applied_index`` and a ``user_action`` that
        says the answer was used, so what an earlier report left behind cannot outlive the outcome it
        belonged to.

        :raises SuperdeskApiError: If the report says nothing was decided, carries an index or a user
            action that says the answer was used while saying no answer was used, or names a suggestion
            the run did not produce
        """

        outcome = updates.get("outcome", original.outcome)
        if isinstance(outcome, AIEventOutcome):
            outcome = outcome.value

        if outcome == AIEventOutcome.PENDING and "outcome" in updates:
            raise SuperdeskApiError.badRequestError(
                gettext("'pending' is the state of an AI event before its outcome is known, not an outcome to report")
            )

        applied_index = updates.get("applied_index")

        if outcome not in self.APPLIED_OUTCOMES:
            if applied_index is not None:
                raise SuperdeskApiError.badRequestError(
                    gettext(
                        "'applied_index' belongs to an outcome of 'accepted' or 'edited', not to '{outcome}'"
                    ).format(outcome=outcome)
                )

            if updates.get("user_action") in self.USED_USER_ACTIONS:
                raise SuperdeskApiError.badRequestError(
                    gettext("'user_action' '{value}' belongs to an outcome of 'accepted' or 'edited'").format(
                        value=updates["user_action"]
                    )
                )

            if "outcome" in updates:
                updates["applied_index"] = None
                if original.user_action in self.USED_USER_ACTIONS and "user_action" not in updates:
                    updates["user_action"] = None
            return

        if applied_index is None:
            return

        # ``True`` is an ``int`` in Python and would otherwise pass as the index of the first answer
        if not isinstance(applied_index, int) or isinstance(applied_index, bool):
            raise SuperdeskApiError.badRequestError(
                gettext("'applied_index' must be the position of a suggestion, not '{value}'").format(
                    value=applied_index
                )
            )

        if not 0 <= applied_index < len(original.suggestions):
            raise SuperdeskApiError.badRequestError(
                gettext("'applied_index' {index} names none of the {count} suggestions of this AI event").format(
                    index=applied_index, count=len(original.suggestions)
                )
            )


async def write_used_history(event: AIEvent, updates: dict[str, Any], user_action: str) -> None:
    """Add an ``ai_action`` entry to the history of the item an answer was put into

    Holds a summary only, never the answers. Written once per event, so a report sent twice (a double
    click on Apply) or an apply after another apply adds nothing. Never raises: the outcome is already saved.
    """

    try:
        history_service = get_resource_service("archive_history")
        lookup = {"item_id": event.item_id, "operation": AI_ACTION_HISTORY_OPERATION, "ai.event_id": str(event.id)}
        # Read from Mongo directly: the service would only see the history entries of the user asking
        history = get_current_app().data.mongo.pymongo("archive_history").db["archive_history"]
        if history.find_one(lookup, projection={"_id": 1}):
            return

        archive_service = get_current_async_app().resources.get_resource_service("archive")
        item = await archive_service.find_by_id_raw(event.item_id)
        if item is None:
            return

        ai: dict[str, Any] = {
            "kind": AIEventKind.ACTION_RUN.value,
            "event_id": str(event.id),
            # Where the run was started: the authoring widget, the MCP server or another API client
            "source": AIEventSource(event.source).value,
            "action_name": event.action_name,
            "action_type": event.action_type.value if event.action_type else None,
            "model": event.model_reported or event.model_requested,
            "outcome": updates.get("outcome", event.outcome.value if event.outcome else None),
            "user_action": user_action,
            "fields": event.item_fields,
        }

        agent = get_request_agent()
        if agent is not None:
            ai.update({"agent": agent.agent, "tool": agent.tool, "client": agent.client})

        user_id = event.user_id
        await history_service.post_async(
            [
                {
                    "item_id": event.item_id,
                    "user_id": ObjectId(user_id) if user_id and ObjectId.is_valid(user_id) else user_id,
                    "operation": AI_ACTION_HISTORY_OPERATION,
                    "update": {},
                    "version": item.get("_current_version", 1),
                    "ai": ai,
                }
            ]
        )
    except Exception:
        logger.exception("Failed to write the item history entry of an AI event")
