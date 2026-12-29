import enum
from typing import Annotated, Any, cast

from pydantic import AfterValidator, AnyHttpUrl, BeforeValidator, Field, TypeAdapter
from pydantic_core import PydanticCustomError
from quart_babel import gettext, lazy_gettext

from superdesk.core.resources import BaseModel, Dataclass, ResourceModelWithObjectId, fields
from superdesk.core.resources.validators import (
    validate_data_relation_async,
    validate_maxlength,
    validate_minlength,
    validate_not_empty,
)

from .errors import AIErrorKind
from .providers import allowed_provider_types

_http_url_adapter: TypeAdapter = TypeAdapter(AnyHttpUrl)

# Validates as an HTTP(S) URL and stores it without a trailing slash. Provider clients append
# their paths with a leading slash, so a stored trailing slash would produce a double slash in
# every request URL. Kept a plain ``str`` so it stays serializable for MongoDB storage.
BaseUrlStr = Annotated[str, BeforeValidator(lambda value: str(_http_url_adapter.validate_python(value)).rstrip("/"))]

# An empty string is stored as ``None``. A form clearing the field can only send an empty string,
# and a single representation of "no model" keeps every reader from having to handle both.
ModelName = Annotated[str | None, AfterValidator(lambda value: value or None)]


def validate_provider_type() -> AfterValidator:
    """Validates that the value is the name of a registered AI provider type"""

    def _validate_provider_type(value: str) -> str:
        if value not in allowed_provider_types:
            raise PydanticCustomError(
                "provider_type",
                gettext("Unknown AI provider type '{provider_type}'"),
                {"provider_type": value},
            )

        return value

    return AfterValidator(_validate_provider_type)


class AIProvider(ResourceModelWithObjectId):
    name: Annotated[str, validate_not_empty()]
    provider_type: Annotated[str, validate_provider_type()]
    base_url: BaseUrlStr
    api_key: str | None = None

    #: Fallback for an action that names no model. Deliberately not restricted to
    #: ``available_models``, so a fallback can be one the actions themselves may not pick.
    default_model: ModelName = None

    #: Models of the provider's catalogue that may be used, an empty list allowing all of them. A
    #: gateway answers with hundreds of models, most of which an administrator has no intention of
    #: paying for, so this is the shortlist actions are meant to be built on.
    available_models: list[str] = Field(default_factory=list)

    is_default: bool = False
    active: bool = True

    #: Type specific extras, such as the headers a gateway requires
    config: dict[str, Any] = Field(default_factory=dict)
    label: str | None = None


class AIProviderConnectionPayload(BaseModel):
    provider_type: Annotated[str, validate_provider_type()]
    base_url: BaseUrlStr
    api_key: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class AIActionType(str, enum.Enum):
    SUGGESTION = "suggestion"
    SUMMARY = "summary"
    REWRITE = "rewrite"
    TRANSLATION = "translation"


#: Action types whose answers are a headline or a paragraph, short enough to keep on the run log
#: next to the outcome a client reports later. A rewrite or a translation answers with the whole
#: article, so storing its answers would make the log a second copy of the content.
SHORT_OUTPUT_ACTION_TYPES = frozenset({AIActionType.SUGGESTION, AIActionType.SUMMARY})

#: Action types that write each input field back to itself, answering with one text per field
FIELD_TO_FIELD_ACTION_TYPES = frozenset({AIActionType.REWRITE, AIActionType.TRANSLATION})

#: Action types that answer with a single text by definition, so ``suggestions_count`` is forced to 1
#: on them and a form has no use for it
SINGLE_ANSWER_ACTION_TYPES = frozenset({AIActionType.SUMMARY}) | FIELD_TO_FIELD_ACTION_TYPES


class AIUserAction(str, enum.Enum):
    """What an editor can do with an answer, which follows from the action type rather than being
    configured per action
    """

    APPLY = "apply"
    COPY = "copy"
    CREATE_ARTICLE = "create_article"
    CREATE_UPDATE = "create_update"
    CREATE_DUPLICATE = "create_duplicate"


#: Top-level item fields an action may read from or write to, besides the custom text fields.
#: Limited to prose an editor writes whose key on the item is also its key in a content profile that
#: has it, since the profile is where the length of the output field comes from. ``description_text``
#: is not in the default schema, so it only gets a length from a profile that adds it. Left out are
#: fields holding names or codes (``byline``, ``sign_off``, ``anpa_take_key``), legal or boilerplate
#: text (``usageterms``, ``body_footer``) and ``sms_message``, which a content profile calls ``sms``.
BUILT_IN_TEXT_FIELDS: tuple[str, ...] = (
    "headline",
    "slugline",
    "abstract",
    "body_html",
    "description_text",
    "ednote",
)

#: Longest ``parameters.extra_instructions`` a request may set
EXTRA_INSTRUCTIONS_MAX_LENGTH = 2000


class AIActionParameters(Dataclass):
    """How an action asks for its answers, as opposed to which fields it is wired to.

    Everything that tunes a run lives here so that a new knob does not become a new field on
    the resource. A PATCH of ``parameters`` is merged onto the stored ones by
    ``AIActionsService``, the way a PATCH of the action itself is merged onto the action.
    """

    temperature: float = 0.7

    #: Text added after the built-in instructions of the action type and before the fixed rules. It
    #: cannot replace either.
    extra_instructions: Annotated[
        str | None,
        validate_maxlength(
            EXTRA_INSTRUCTIONS_MAX_LENGTH,
            # ``validate_maxlength`` calls ``str()`` on it, so it is translated when the error is raised
            error_string=cast(
                str, lazy_gettext("At most %(count)s characters", count=f"{EXTRA_INSTRUCTIONS_MAX_LENGTH:,}")
            ),
        ),
    ] = None

    max_characters: int | None = None
    suggestions_count: Annotated[int, validate_minlength(1), validate_maxlength(10)] = 3


class AIAction(ResourceModelWithObjectId):
    name: Annotated[str, validate_not_empty()]
    action_type: AIActionType
    active: bool = True

    #: Names of the item fields whose text is sent to the provider, each one of
    #: ``BUILT_IN_TEXT_FIELDS`` or the ID of a custom text field
    input_fields: Annotated[list[str], validate_minlength(1)]

    #: Name of the item field the suggestions are written back to by the client, one of
    #: ``BUILT_IN_TEXT_FIELDS`` or the ID of a custom text field. Still required but ignored by
    #: ``FIELD_TO_FIELD_ACTION_TYPES``, which write each input field back to itself.
    output_field: Annotated[str, validate_not_empty()]

    #: Content profiles the action is offered for, an empty list means every profile
    content_profiles: list[str] = Field(default_factory=list)

    provider: Annotated[fields.ObjectId, validate_data_relation_async("ai_providers")]

    #: Model to run the action with, one of the provider's ``available_models`` when it has any.
    #: Falls back to the provider's ``default_model``.
    model: ModelName = None

    parameters: AIActionParameters = Field(default_factory=AIActionParameters)


class AIEventSource(str, enum.Enum):
    """Where a run was started from, so editor use can be told apart from integrations"""

    AUTHORING = "authoring"
    MCP = "mcp"
    API = "api"


class AIEventKind(str, enum.Enum):
    #: An AI Studio action was run against an item
    ACTION_RUN = "action_run"

    #: An AI agent (such as the MCP server) created or changed an item
    AGENT_EDIT = "agent_edit"


class AIEventItemType(str, enum.Enum):
    ARCHIVE = "archive"
    EVENT = "event"
    PLANNING = "planning"
    ASSIGNMENT = "assignment"


class AIEventStatus(str, enum.Enum):
    OK = "ok"
    ERROR = "error"


class AIEventOutcome(str, enum.Enum):
    """What was done with the answers of a run, reported by the client after the fact"""

    PENDING = "pending"
    ACCEPTED = "accepted"
    EDITED = "edited"
    DISCARDED = "discarded"


class AIEvent(ResourceModelWithObjectId):
    """One use of AI on an item: an action run (written whether it succeeded or failed) or an
    agent edit.

    The article text is never part of an event, only ``input_chars`` and ``output_chars``. An entry
    is written per run, so holding the text would make the log a copy of the content of every item
    an action is run against.

    ``user_id`` and ``desk_id`` are stored as text: they are copied from a session and from an item
    rather than taken from a validated model, so the type they are stored with elsewhere is not
    guaranteed. The action and provider ids keep the type they have on their own resources.
    """

    kind: AIEventKind = AIEventKind.ACTION_RUN
    item_type: AIEventItemType = AIEventItemType.ARCHIVE
    item_id: str

    user_id: str | None = None
    desk_id: str | None = None
    content_profile: str | None = None
    language: str | None = None
    source: AIEventSource = AIEventSource.API

    #: Name of the app that made the request, such as the MCP client, from the agent header
    client: str | None = None

    #: When the event started: the run was sent to the provider, or the agent edit was saved
    requested_at: fields.UTCDatetime

    #: Item fields the event wrote or changed, names only
    item_fields: list[str] = Field(default_factory=list)

    status: AIEventStatus = AIEventStatus.OK

    # Action runs only

    action_id: fields.ObjectId | None = None
    action_type: AIActionType | None = None

    #: Name and parameters of the action at run time, as the action can be edited or deleted later
    action_name: str | None = None
    action_parameters: dict[str, Any] | None = None

    provider_id: fields.ObjectId | None = None
    provider_type: str | None = None
    model_requested: str | None = None

    #: Model the provider answered with, which can be a dated snapshot of the one asked for
    model_reported: str | None = None

    responded_at: fields.UTCDatetime | None = None
    latency_ms: int | None = None
    input_chars: int | None = None
    output_chars: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None

    #: Why the provider stopped, ``length`` meaning the answer was cut off
    finish_reason: str | None = None

    error_kind: AIErrorKind | None = None

    #: Message of the failure, built from the status of the request only (see ``AIProviderError``)
    error_message: str | None = None

    #: Answers of the run, kept for the types listed in ``SHORT_OUTPUT_ACTION_TYPES`` only
    suggestions: list[str] = Field(default_factory=list)

    #: ``None`` for agent edits, which have no answers to decide about
    outcome: AIEventOutcome | None = AIEventOutcome.PENDING
    applied_index: int | None = None

    #: What the editor did with the answer
    user_action: AIUserAction | None = None
    outcome_at: fields.UTCDatetime | None = None

    # Agent edits only

    #: Name of the agent, such as ``superdesk-mcp``
    agent: str | None = None

    #: Tool of the agent that made the change, such as ``update_article``
    tool: str | None = None

    #: Model driving the agent, when the agent knows it
    agent_model: str | None = None

    #: What the change was, as named in the item history (``create``, ``update``, ``spike``...)
    operation: str | None = None


class RunActionPayload(BaseModel):
    """Body of a request to run an AI action against one item"""

    item_id: Annotated[str, validate_not_empty()]

    #: Text of the input fields as the client currently has them, used instead of the stored item.
    #: The editor the run is started from usually holds changes that were never saved.
    fields: dict[str, str] | None = None

    #: Input fields to run again, for a rewrite or a translation. All of them when left out.
    refresh_fields: Annotated[list[str], validate_minlength(1)] | None = None

    #: Language to answer in, falls back to the language of the item. Required by a translation, as a
    #: ``languages`` vocabulary ``qcode``.
    language: str | None = None

    #: Where the run was started from, kept on the event the run writes
    source: AIEventSource = AIEventSource.API
