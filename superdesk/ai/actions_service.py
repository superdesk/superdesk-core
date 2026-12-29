import logging
from dataclasses import dataclass
from typing import Any, Callable, List

from quart_babel import gettext

from superdesk.content_types_async import ContentTypesService
from superdesk.core import get_current_async_app
from superdesk.core.resources import AsyncResourceService
from superdesk.errors import SuperdeskApiError
from superdesk.text_utils import get_text
from superdesk.users.services import get_invisible_stages_async
from superdesk.utc import utcnow
from superdesk.vocabularies_async import get_languages
from superdesk.vocabularies_async.service import VocabulariesService

from .agents import get_request_agent
from .article_html import UnreadableHTMLError
from .errors import AIAnswerError, AIErrorKind, AIProviderError
from .events_service import AIRunRecord, record_run
from .field_actions import BODY_FIELD, FieldsRequest, has_alt_text
from .models import (
    BUILT_IN_TEXT_FIELDS,
    FIELD_TO_FIELD_ACTION_TYPES,
    SINGLE_ANSWER_ACTION_TYPES,
    AIAction,
    AIActionType,
    AIProvider,
    RunActionPayload,
)
from .prompts import (
    SUPPORTED_ACTION_TYPES,
    parse_suggestions,
    render_fields_system_prompt,
    render_fields_user_message,
    render_system_prompt,
    render_user_message,
)
from .providers import get_client
from .providers.base import CompletionMessage, CompletionRequest, CompletionResult
from .providers_service import AIProvidersService

logger = logging.getLogger(__name__)


@dataclass
class _PreparedRun:
    """What a run sends to the provider, and how to read what it answers with"""

    messages: list[CompletionMessage]
    input_chars: int
    language: str | None
    json_mode: bool
    max_tokens: int | None

    #: Turns the completion into the part of the response that holds the answers
    read: Callable[[CompletionResult], dict[str, Any]]


def _new_names(names: list[Any], stored: list[str]) -> list[str]:
    """Return the names, stripped, that are not already ``stored``"""

    return [stripped for name in names if isinstance(name, str) and (stripped := name.strip()) not in stored]


class AIActionsService(AsyncResourceService[AIAction]):
    """Service for the ``ai_actions`` resource.

    The types in ``SINGLE_ANSWER_ACTION_TYPES`` have a single answer by definition, so ``suggestions_count``
    is forced to 1 for them. It is forced here rather than in a model validator because only the fields present in the client's payload are written to the database on a PATCH,
    so a value a validator derived from another field would be validated and then dropped.

    Some rules apply only to what a create or update changes, see ``_validate_changes``.
    """

    async def on_create(self, docs: List[AIAction]) -> None:
        for doc in docs:
            if doc.action_type in SINGLE_ANSWER_ACTION_TYPES:
                doc.parameters.suggestions_count = 1

        await super().on_create(docs)

    async def on_update(self, updates: dict[str, Any], original: AIAction) -> None:
        self._merge_parameters(updates, original)

        action_type = updates.get("action_type", original.action_type)
        # A value of the wrong type may not be hashable, and is left for the model to report, as are
        # parameters that are not an object
        if (
            isinstance(action_type, str)
            and action_type in SINGLE_ANSWER_ACTION_TYPES
            and isinstance(updates.get("parameters", {}), dict)
        ):
            parameters = updates.setdefault("parameters", original.parameters.to_dict())
            parameters["suggestions_count"] = 1

        await super().on_update(updates, original)

    async def validate_create(self, doc: AIAction) -> None:
        await super().validate_create(doc)

        await self._validate_changes(doc.to_dict())
        await self._check_model_available(doc.provider, doc.model)

    async def _validate_changes(self, fields: dict[str, Any], original: AIAction | None = None) -> None:
        """Check the field names a create or update sets

        An update is only checked for names it adds, so an action naming a custom field that was
        later deleted can still be saved. These checks are not on the model because the model also
        runs on every load, and such an action must keep loading.

        Errors are reported per field like the model's own. Values of the wrong type are left for
        the model to report.

        :param fields: The fields of the action the request sets, as the client sent them
        :param original: The stored action an update applies to, ``None`` on create
        :raises SuperdeskApiError: If a key is not allowed or a name is not a text field
        """

        issues: dict[str, Any] = {}

        # The model allows unknown keys. A dotted one would reach MongoDB's ``$set`` as a path into a
        # field, writing a parameter or a list entry past every check here and in the model.
        for key in fields:
            if "." in key or key.startswith("$"):
                issues[key] = {"field_name": gettext("Not a field of an AI action")}

        input_fields = fields.get("input_fields")
        output_field = fields.get("output_field")
        input_names = _new_names(
            input_fields if isinstance(input_fields, list) else [],
            original.input_fields if original is not None else [],
        )
        output_names = _new_names([output_field], [original.output_field] if original is not None else [])

        text_fields = await self._find_text_fields(input_names + output_names)
        for field, names in (("input_fields", input_names), ("output_field", output_names)):
            unknown = [name for name in names if name not in text_fields]
            if unknown:
                issues[field] = {
                    "text_field": gettext("Not a built-in or custom text field: {fields}").format(
                        fields=", ".join(unknown)
                    )
                }

        if issues:
            raise SuperdeskApiError.badRequestError(message=gettext("Invalid AI action"), payload=issues)

    async def _find_text_fields(self, names: list[str]) -> set[str]:
        """Return the names that are a built-in text field or the ID of a custom text field

        Custom fields are vocabularies with a ``field_type``, and only those of type ``text`` hold
        prose. They are read from the database as stored, so a vocabulary that does not pass the
        vocabulary model cannot fail the check. A vocabulary deleted through the API stays in the
        database marked ``_deleted``, so those are filtered out.
        """

        found = {name for name in names if name in BUILT_IN_TEXT_FIELDS}
        custom = list(set(names) - found)

        if custom:
            cursor = await VocabulariesService().search(
                {"_id": {"$in": custom}, "field_type": "text", "_deleted": {"$ne": True}},
                use_mongo=True,
                projection=["_id"],
            )
            found.update(vocabulary["_id"] for vocabulary in await cursor.to_list_raw())

        return found

    async def validate_update(self, updates: dict[str, Any], original: AIAction, etag: str | None) -> dict[str, Any]:
        updated = await super().validate_update(updates, original, etag)

        await self._validate_changes(updates, original)
        await self._check_model_available(updated["provider"], updated.get("model"))

        return updated

    async def _check_model_available(self, provider_id: Any, model: str | None) -> None:
        """Check the model against the shortlist its provider restricts actions to

        :raises SuperdeskApiError: If the provider has a shortlist that does not hold the model
        """

        if model is None:
            return

        provider = await AIProvidersService().find_by_id(provider_id)

        # A provider that does not exist is reported by the relation validator on the field
        if provider is None or not provider.available_models:
            return

        if model not in provider.available_models:
            raise SuperdeskApiError.badRequestError(
                gettext("'model' '{model}' is not one of the provider's 'available_models': {models}").format(
                    model=model, models=", ".join(provider.available_models)
                )
            )

    def _merge_parameters(self, updates: dict[str, Any], original: AIAction) -> None:
        """Apply a partial ``parameters`` payload onto the stored ones

        A nested value is written whole, so a client sending one parameter would otherwise reset
        every other one to its default. Merging keeps patching a parameter meaning what patching a
        field of the action means, with an explicit ``null`` still clearing.
        """

        parameters = updates.get("parameters")
        if not isinstance(parameters, dict):
            return

        updates["parameters"] = {**original.parameters.to_dict(), **parameters}

    async def run(self, action: AIAction, payload: RunActionPayload, user_id: str | None = None) -> dict[str, Any]:
        """Run an action against one item and return the answers it produced

        :param action: The action to run
        :param payload: The item to run it against, with the text the client currently holds
        :param user_id: ID of the user the run is made for, stored on the event. The item has to be
            one this user can read. ``None`` only for a run made by the system itself.
        :raises SuperdeskApiError: If the action, the item or the provider cannot be used as asked
        :raises AIProviderError: If the provider does not produce a usable answer
        """

        if not action.active:
            raise SuperdeskApiError.badRequestError(
                gettext("AI action '{name}' is not active").format(name=action.name)
            )
        item = await self.get_item(payload.item_id, user_id)
        self._check_content_profile(action, item)
        values = self._get_input_values(action, payload, item)

        if action.action_type in FIELD_TO_FIELD_ACTION_TYPES:
            prepared = await self._prepare_fields_run(action, payload, item, values)
        else:
            prepared = await self._prepare_suggestions_run(action, payload, item, values)

        provider = await self._get_provider(action)
        model = action.model or provider.default_model
        if not model:
            raise SuperdeskApiError.badRequestError(
                gettext("AI action '{name}' has no model and its provider has no default one").format(name=action.name)
            )

        request = CompletionRequest(
            model=model,
            messages=prepared.messages,
            temperature=action.parameters.temperature,
            json_mode=prepared.json_mode,
            max_tokens=prepared.max_tokens,
        )

        record = AIRunRecord(
            action=action,
            provider=provider,
            item_id=payload.item_id,
            content_profile=item.get("profile"),
            model_requested=model,
            requested_at=utcnow(),
            responded_at=utcnow(),
            input_chars=prepared.input_chars,
            language=prepared.language,
            user_id=user_id,
            desk_id=self._get_desk_id(item),
            source=payload.source,
            client=agent.client if (agent := get_request_agent()) is not None else None,
            item_fields=list(values) if action.action_type in FIELD_TO_FIELD_ACTION_TYPES else [action.output_field],
        )

        try:
            result = await get_client(provider).complete(request)
        except AIProviderError as error:
            record.responded_at = utcnow()
            record.error_kind = error.kind
            record.error_message = error.message[:500]
            await record_run(record)
            raise

        record.responded_at = utcnow()
        record.result = result

        try:
            answer = prepared.read(result)
        except AIProviderError as error:
            record.error_kind = error.kind
            record.error_message = error.message[:500]
            await record_run(record)
            raise

        record.suggestions = [str(suggestion["text"]) for suggestion in answer.get("suggestions", [])]

        return {
            **answer,
            "event_id": await record_run(record),
            "provider": str(provider.id),
            "model": result.model,
            "usage": {
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
            },
        }

    async def _prepare_suggestions_run(
        self, action: AIAction, payload: RunActionPayload, item: dict[str, Any], values: dict[str, str]
    ) -> _PreparedRun:
        texts = {name: get_text(value, content="html", lf_on_block=True).strip() for name, value in values.items()}
        language = payload.language or item.get("language")
        max_characters = await self._get_max_characters(action, item)

        def read(result: CompletionResult) -> dict[str, Any]:
            suggestions = [
                {
                    "text": text,
                    # An answer that is too long is reported in full rather than cut, so the client can
                    # show the editor what the provider wrote and let them shorten it
                    "over_limit": max_characters is not None and len(text) > max_characters,
                }
                for text in self._read_suggestions(action, result)
            ]

            return {"suggestions": suggestions}

        return _PreparedRun(
            messages=[
                CompletionMessage(
                    role="system",
                    content=render_system_prompt(
                        action.action_type,
                        output_field=action.output_field,
                        count=action.parameters.suggestions_count,
                        max_characters=max_characters,
                        language=language,
                        extra_instructions=action.parameters.extra_instructions,
                    ),
                ),
                CompletionMessage(role="user", content=render_user_message(texts)),
            ],
            input_chars=sum(len(text) for text in texts.values()),
            language=language,
            json_mode=True,
            max_tokens=None,
            read=read,
        )

    async def _prepare_fields_run(
        self, action: AIAction, payload: RunActionPayload, item: dict[str, Any], values: dict[str, str]
    ) -> _PreparedRun:
        is_translation = action.action_type == AIActionType.TRANSLATION

        if is_translation:
            language = payload.language
            language_name: str | None = await self._get_language_name(language)
        else:
            language = language_name = payload.language or item.get("language")

        try:
            request = FieldsRequest(values, translate_captions=is_translation)
        except UnreadableHTMLError:
            raise SuperdeskApiError.badRequestError(gettext("The item has HTML that could not be read"))
        limits = await self._get_field_limits(action, item, list(values))
        # A translation is not asked to fit, a long field is only flagged
        asked_limits = None if is_translation else {name: limit for name, limit in limits.items() if limit is not None}

        def read(result: CompletionResult) -> dict[str, Any]:
            if result.finish_reason == "length":
                raise AIAnswerError(
                    gettext(
                        "The AI answer was cut off before it was finished, so nothing was changed. A very long "
                        "article may not fit in one answer."
                    )
                )

            answer = request.read_answer(result.content)
            body: dict[str, Any] = {
                "fields": {
                    name: {
                        "text": answered.text,
                        "over_limit": (limit := limits[name]) is not None and answered.length > limit,
                    }
                    for name, answered in answer.fields.items()
                }
            }
            if answer.associations:
                body["associations"] = answer.associations

            return body

        return _PreparedRun(
            messages=[
                CompletionMessage(
                    role="system",
                    content=render_fields_system_prompt(
                        action.action_type,
                        language=language_name,
                        limits=asked_limits,
                        extra_instructions=action.parameters.extra_instructions,
                    ),
                ),
                CompletionMessage(role="user", content=render_fields_user_message(request.sections)),
            ],
            input_chars=request.input_chars,
            language=language,
            json_mode=False,
            max_tokens=request.max_tokens,
            read=read,
        )

    async def _get_language_name(self, language: str | None) -> str:
        """Name of the target language in the ``languages`` vocabulary

        :raises SuperdeskApiError: If there is no language, or it is not in the vocabulary
        """

        if not language:
            raise SuperdeskApiError.badRequestError(gettext("A translation needs the language to translate into"))

        for candidate in await get_languages():
            if str(candidate.qcode) == language:
                return candidate.name

        raise SuperdeskApiError.badRequestError(
            gettext("'{language}' is not one of the languages of the system").format(language=language)
        )

    def _read_suggestions(self, action: AIAction, result: CompletionResult) -> list[str]:
        """Read the answers out of a completion

        :raises AIProviderError: If the completion carries no text at all, so that a run which
            produced nothing is reported as a provider failure and not as a run with no answers
        """

        if not result.content.strip():
            raise AIProviderError(
                AIErrorKind.INVALID_RESPONSE,
                gettext("The AI provider answered with an empty completion"),
            )

        return parse_suggestions(result.content, action.parameters.suggestions_count)

    async def _get_max_characters(self, action: AIAction, item: dict[str, Any]) -> int | None:
        """How long an answer may be, from the action or from the content profile of the item

        The profile is the length the field can actually store, so it is the default and
        ``parameters.max_characters`` overrides it. ``None`` when neither names one.
        """

        if action.parameters.max_characters is not None:
            return action.parameters.max_characters

        return (await self._get_schema_lengths(item, [action.output_field]))[action.output_field]

    async def _get_field_limits(
        self, action: AIAction, item: dict[str, Any], names: list[str]
    ) -> dict[str, int | None]:
        """``maxlength`` of each field in the content profile, ``max_characters`` overriding the body's"""

        limits = await self._get_schema_lengths(item, names)

        if BODY_FIELD in limits and action.parameters.max_characters is not None:
            limits[BODY_FIELD] = action.parameters.max_characters

        return limits

    async def _get_schema_lengths(self, item: dict[str, Any], names: list[str]) -> dict[str, int | None]:
        try:
            schema = await ContentTypesService().get_schema(item)
        except Exception:
            # Broad on purpose: the length is an enrichment, so nothing about reading the profile,
            # from an item that has none to an unreachable database, should fail the run.
            logger.exception("Failed to read the content profile of an item an AI action was run against")
            schema = None

        lengths: dict[str, int | None] = {}
        for name in names:
            # A field with no maxlength, or one carrying something other than a number, means no limit
            try:
                lengths[name] = int((schema or {})[name]["maxlength"])
            except (KeyError, TypeError, ValueError):
                lengths[name] = None

        return lengths

    async def get_item(self, item_id: str, user_id: str | None) -> dict[str, Any]:
        """Load the item as stored, without validating it against the archive model.

        An action names the fields it reads by name, including the custom fields a content profile
        adds, which the model does not declare.

        :param item_id: ID of the item in ``archive``
        :param user_id: ID of the user who has to be able to read the item, ``None`` to skip the check
        :raises SuperdeskApiError: If the item does not exist, or the user cannot read it
        """

        archive_service = get_current_async_app().resources.get_resource_service("archive")
        item = await archive_service.find_by_id_raw(item_id)

        if item is None:
            raise SuperdeskApiError.notFoundError(gettext("Item with ID '{item_id}' not found").format(item_id=item_id))

        if user_id is not None:
            await self._check_item_readable(item, user_id)

        return item

    async def _check_item_readable(self, item: dict[str, Any], user_id: str) -> None:
        """Refuse an item the user could not open in Superdesk

        The answers are written from the text of the item, so a run must not reach an item its user
        cannot read. Two rules of ``archive`` apply: an item in a stage that is hidden from the user
        (what ``GET /archive/<id>`` refuses), and an item in the personal space of another user
        (what listings and editing refuse). An item with no desk belongs to the user it is assigned
        to or, when it is assigned to nobody, to the users who created and last changed it, as in
        the search filter of ``archive``.

        :raises SuperdeskApiError: If the user cannot read the item
        """

        task = item.get("task")
        task = task if isinstance(task, dict) else {}

        in_other_personal_space = False
        if not task.get("desk"):
            owner = task.get("user")
            candidates = [owner] if owner else [item.get("original_creator"), item.get("version_creator")]
            owners = {str(candidate) for candidate in candidates if candidate}
            in_other_personal_space = bool(owners) and user_id not in owners

        stage = task.get("stage")
        in_hidden_stage = bool(stage) and str(stage) in {
            str(hidden["_id"]) for hidden in await get_invisible_stages_async(user_id)
        }

        if in_other_personal_space or in_hidden_stage:
            raise SuperdeskApiError.forbiddenError(message=gettext("You do not have permission to read this item"))

    def _get_desk_id(self, item: dict[str, Any]) -> str | None:
        """ID of the desk the item sits on, ``None`` for an item that is not on one"""

        task = item.get("task")
        desk_id = task.get("desk") if isinstance(task, dict) else None

        return str(desk_id) if desk_id else None

    async def find_available(self, item: dict[str, Any]) -> list[AIAction]:
        """Actions that can be run against the item, sorted by name

        Leaves out every action a run would refuse before calling the provider: an inactive action
        or provider, an action type with no prompt yet, an action limited to other content profiles,
        and an action with no model to run with.
        """

        actions = [action async for action in self.get_all({"active": True})]
        provider_ids = list({action.provider for action in actions})
        providers = {
            provider.id: provider
            async for provider in AIProvidersService().get_all({"_id": {"$in": provider_ids}, "active": True})
        }

        available = []
        for action in actions:
            provider = providers.get(action.provider)
            if (
                provider is not None
                and action.action_type in SUPPORTED_ACTION_TYPES
                and self._is_offered_for(action, item)
                and (action.model or provider.default_model)
            ):
                available.append(action)

        return sorted(available, key=lambda action: action.name.lower())

    def _is_offered_for(self, action: AIAction, item: dict[str, Any]) -> bool:
        return not action.content_profiles or item.get("profile") in action.content_profiles

    def _check_content_profile(self, action: AIAction, item: dict[str, Any]) -> None:
        if not self._is_offered_for(action, item):
            raise SuperdeskApiError.badRequestError(
                gettext("AI action '{name}' is not available for the content profile of this item").format(
                    name=action.name
                )
            )

    def _get_run_field_names(self, action: AIAction, payload: RunActionPayload) -> list[str]:
        """Names of the input fields to run, in the order the action lists them

        :raises SuperdeskApiError: If the payload asks for a field the action does not read
        """

        if payload.refresh_fields is None:
            return action.input_fields

        if action.action_type not in FIELD_TO_FIELD_ACTION_TYPES:
            # A suggestion or a summary is one answer built from all its input fields together
            raise SuperdeskApiError.badRequestError(
                gettext("Only a rewrite or a translation can be run again for some of its fields")
            )

        unknown = [name for name in payload.refresh_fields if name not in action.input_fields]
        if unknown:
            raise SuperdeskApiError.badRequestError(
                gettext("The action does not read these fields: {fields}").format(fields=", ".join(unknown))
            )

        return [name for name in action.input_fields if name in payload.refresh_fields]

    def _get_input_values(self, action: AIAction, payload: RunActionPayload, item: dict[str, Any]) -> dict[str, str]:
        """Value of every input field to run that has text, the client's over the item's

        Built-in fields are read from the top level of the item, custom fields from ``extra``. For a
        translation, the alt text of an image or a video counts as text.

        :raises SuperdeskApiError: If none of the fields has text
        """

        names = self._get_run_field_names(action, payload)
        provided = payload.fields or {}
        extra = item.get("extra")
        extra = extra if isinstance(extra, dict) else {}
        is_translation = action.action_type == AIActionType.TRANSLATION
        values: dict[str, str] = {}

        for name in names:
            stored = item.get(name) if name in BUILT_IN_TEXT_FIELDS else extra.get(name)
            value = provided.get(name, stored)
            if not isinstance(value, str):
                continue
            if get_text(value, content="html", lf_on_block=True).strip() or (is_translation and has_alt_text(value)):
                values[name] = value

        if not values:
            raise SuperdeskApiError.badRequestError(
                gettext("The item has no text in the fields the action reads: {fields}").format(fields=", ".join(names))
            )

        return values

    async def _get_provider(self, action: AIAction) -> AIProvider:
        provider = await AIProvidersService().find_by_id(action.provider)

        if provider is None:
            raise SuperdeskApiError.badRequestError(
                gettext("The provider of AI action '{name}' no longer exists").format(name=action.name)
            )
        if not provider.active:
            raise SuperdeskApiError.badRequestError(
                gettext("AI provider '{name}' is not active").format(name=provider.name)
            )

        return provider
