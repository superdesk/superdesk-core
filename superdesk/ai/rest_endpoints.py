from typing import cast

from pydantic import ValidationError
from quart_babel import gettext

from superdesk.core.auth.privilege_rules import request_user_has_privilege, required_privilege_rule
from superdesk.core.resources import ResourceRestEndpoints
from superdesk.core.resources.validators import get_field_errors_from_pydantic_validation_error
from superdesk.core.types import Request, Response
from superdesk.core.web import Endpoint, ItemRequestViewArgs
from superdesk.errors import SuperdeskApiError

from .actions_service import AIActionsService
from .errors import AIProviderError, to_api_error
from .models import (
    BUILT_IN_TEXT_FIELDS,
    FIELD_TO_FIELD_ACTION_TYPES,
    SINGLE_ANSWER_ACTION_TYPES,
    AIAction,
    AIActionType,
    AIEvent,
    AIProvider,
    AIProviderConnectionPayload,
    RunActionPayload,
)
from .privileges import AI_PRIVILEGE, AI_STUDIO_PRIVILEGE
from .prompts import SUPPORTED_ACTION_TYPES, USER_ACTIONS
from .providers import get_client
from .providers_service import AIProvidersService
from .rate_limit import TooManyRunsError, check_run_rate


def get_request_user_id(request: Request) -> str | None:
    """ID of the authenticated user as text, for the run log

    Not ``apps.auth.get_user_id``, which reads ``g.user``. Only ``set_user_request_auth_data``
    fills that in, so it is empty under any authentication class that does not go through it,
    while ``request.user`` is set by ``UserAuthProtocol.continue_session`` for all of them.
    """

    user = request.user
    user_id = user.get("_id") if isinstance(user, dict) else None

    return str(user_id) if user_id else None


def require_request_user_id(request: Request) -> str:
    """ID of the authenticated user, refusing a request that is not made for one

    Running an action checks the item against the user it is run for, so a request with no user
    has nothing to check against and is refused rather than let through unchecked.
    """

    user_id = get_request_user_id(request)
    if user_id is None:
        raise SuperdeskApiError.forbiddenError(message=gettext("AI actions can only be used by a signed in user"))

    return user_id


def get_user_actions(action_type: AIActionType) -> list[str]:
    return [user_action.value for user_action in USER_ACTIONS.get(action_type, ())]


class AIProvidersEndpoints(ResourceRestEndpoints):
    """Adds the routes an administrator needs to check a provider before saving actions against it"""

    def add_endpoints(self):
        super().add_endpoints()
        self.endpoints.append(
            Endpoint(
                url=f"{self.get_resource_url()}/models",
                name="ai_providers_unsaved_models",
                func=self.list_unsaved_models,
                methods=["POST"],
                parent=self,
            )
        )
        self.endpoints.append(
            Endpoint(
                url=f"{self.get_item_url()}/models",
                name="ai_provider_models",
                func=self.list_models,
                methods=["GET"],
                parent=self,
            )
        )
        self.endpoints.append(
            Endpoint(
                url=f"{self.get_item_url()}/test",
                name="ai_provider_test",
                func=self.test_connection,
                methods=["POST"],
                parent=self,
            )
        )

    async def list_models(self, request: Request) -> Response:
        provider = await self._get_provider(request)

        try:
            models = await get_client(provider).list_models()
        except AIProviderError as error:
            raise to_api_error(error, for_administrator=True)

        return Response(body={"models": models}, status_code=200)

    async def list_unsaved_models(self, request: Request) -> Response:
        """List the models of the provider described in the body, so a provider can be set up in one
        step. The credentials are only used for this request and never stored.
        """

        body = await request.get_json()
        if not isinstance(body, dict):
            raise SuperdeskApiError.badRequestError(message=gettext("The request body must be a JSON object"))

        try:
            connection = AIProviderConnectionPayload.from_dict(body)
        except ValidationError as error:
            raise SuperdeskApiError.badRequestError(
                message=gettext("Invalid payload"),
                payload=get_field_errors_from_pydantic_validation_error(error),
            )

        try:
            models = await get_client(connection).list_models()
        except AIProviderError as error:
            raise to_api_error(error, for_administrator=True)

        return Response(body={"models": models}, status_code=200)

    async def test_connection(self, request: Request) -> Response:
        """Report whether the provider answers, as a 200 with the outcome in the body.

        A provider that cannot be reached is an expected answer here, not a failed request, so the
        client can show it next to the form instead of handling an error status.
        """

        provider = await self._get_provider(request)
        result = await get_client(provider).test_connection()

        return Response(
            body={"ok": result.ok, "models_count": result.models_count, "error": result.error},
            status_code=200,
        )

    async def _get_provider(self, request: Request) -> AIProvider:
        item_id = request.get_view_args("item_id")
        provider = await self.service.find_by_id(item_id) if item_id else None

        if provider is None:
            raise SuperdeskApiError.notFoundError(
                gettext("AI provider with ID '{provider_id}' not found").format(provider_id=item_id)
            )

        return provider


class AIActionsEndpoints(ResourceRestEndpoints):
    """Adds the editor routes (available actions, run) and the options an admin form is built from"""

    def add_endpoints(self):
        super().add_endpoints()
        self.endpoints.append(
            Endpoint(
                url=f"{self.get_resource_url()}/options",
                name="ai_actions_options",
                func=self.list_options,
                methods=["GET"],
                auth=[required_privilege_rule(AI_STUDIO_PRIVILEGE)],
                parent=self,
            )
        )
        self.endpoints.append(
            Endpoint(
                url=f"{self.get_resource_url()}/available",
                name="ai_actions_available",
                func=self.list_available,
                methods=["GET"],
                auth=[required_privilege_rule(AI_PRIVILEGE)],
                parent=self,
            )
        )
        self.endpoints.append(
            Endpoint(
                url=f"{self.get_item_url()}/run",
                name="ai_action_run",
                func=self.run,
                methods=["POST"],
                # Configuring the actions and running them are separate rights: an editor runs them
                # without being trusted with the provider credentials behind them
                auth=[required_privilege_rule(AI_PRIVILEGE)],
                parent=self,
            )
        )

    async def list_available(self, request: Request) -> Response:
        """List the actions the authenticated user can run against the item named by ``item_id``"""

        item_id = request.get_url_arg("item_id")
        if not item_id:
            raise SuperdeskApiError.badRequestError(message=gettext("'item_id' is required"))

        service = cast(AIActionsService, self.service)
        item = await service.get_item(item_id, require_request_user_id(request))
        actions = await service.find_available(item)

        return Response(
            body={
                "_items": [self._describe_available(action) for action in actions],
                "_meta": {"total": len(actions)},
            },
            status_code=200,
        )

    def _describe_available(self, action: AIAction) -> dict:
        """What an editor is told about an action

        The provider, the model and the prompt are left out: they belong to the holders of
        ``ai_studio``, and the editor only needs what to send, where the answers go and what can be
        done with them.
        """

        return {
            "_id": str(action.id),
            "name": action.name,
            "action_type": action.action_type.value,
            "input_fields": action.input_fields,
            "output_field": action.output_field,
            "suggestions_count": action.parameters.suggestions_count,
            "user_actions": get_user_actions(action.action_type),
        }

    async def list_options(self, request: Request) -> Response:
        """Describe what an action can be built from: the types that can be created and the
        built-in text fields. Custom text fields are left to the client, which has the vocabularies.
        """

        return Response(
            body={
                "action_types": [
                    {
                        "action_type": action_type.value,
                        "user_actions": get_user_actions(action_type),
                        "uses_suggestions_count": action_type not in SINGLE_ANSWER_ACTION_TYPES,
                        # These types write each input field back to itself, so a form has no use
                        # for `output_field` and fills it with the first input field
                        "writes_input_fields": action_type in FIELD_TO_FIELD_ACTION_TYPES,
                    }
                    # The enum rather than the set, so the order is stable
                    for action_type in AIActionType
                    if action_type in SUPPORTED_ACTION_TYPES
                ],
                "built_in_text_fields": list(BUILT_IN_TEXT_FIELDS),
            },
            status_code=200,
        )

    async def run(self, request: Request) -> Response:
        action = await self._get_action(request)

        try:
            payload = RunActionPayload.from_dict(await request.get_json() or {})
        except ValidationError as error:
            raise SuperdeskApiError.badRequestError(
                message=gettext("Invalid payload"),
                payload=get_field_errors_from_pydantic_validation_error(error),
            )

        service = cast(AIActionsService, self.service)
        user_id = require_request_user_id(request)

        try:
            await check_run_rate(user_id)
        except TooManyRunsError as error:
            return Response(body=error.to_dict(), status_code=429, headers=[("Retry-After", str(error.retry_after))])

        try:
            result = await service.run(action, payload, user_id=user_id)
        except AIProviderError as error:
            raise to_api_error(error, provider_name=await self._provider_name_for_studio_user(request, action))

        return Response(body=result, status_code=200)

    async def _provider_name_for_studio_user(self, request: Request, action: AIAction) -> str | None:
        if not request_user_has_privilege(request, AI_STUDIO_PRIVILEGE):
            return None

        provider = await AIProvidersService().find_by_id(action.provider)
        return provider.name if provider else None

    async def _get_action(self, request: Request) -> AIAction:
        item_id = request.get_view_args("item_id")
        action = await self.service.find_by_id(item_id) if item_id else None

        if action is None:
            raise SuperdeskApiError.notFoundError(
                gettext("AI action with ID '{action_id}' not found").format(action_id=item_id)
            )

        return cast(AIAction, action)


class AIEventsEndpoints(ResourceRestEndpoints):
    """Restricts an outcome report to the run it is about and answers with the outcome alone"""

    #: The whole body of the answer to an outcome report. The client reporting holds ``ai``, which
    #: is not enough to read an event, so the answer to its own update must not hand it one.
    RESPONSE_FIELDS = ("_id", "outcome", "applied_index", "outcome_at")

    async def update_item(self, args: ItemRequestViewArgs, params: None, request: Request) -> Response:
        """Report what was done with the answers of one run

        Ownership is checked here rather than in ``AIEventsService.on_update`` because it depends on
        who is asking, which the service hooks are not given.
        """

        await self._check_report_allowed(args.item_id, request)
        response = await super().update_item(args, params, request)

        if response.status_code != 200:
            return response

        updated = cast(dict, response.body)

        return Response(
            {field: updated.get(field) for field in self.RESPONSE_FIELDS},
            response.status_code,
            response.headers,
        )

    async def _check_report_allowed(self, item_id: str, request: Request) -> None:
        """Reject a report about a run that was made for somebody else

        Holders of ``ai_studio`` are exempt: the whole log is readable to them already, so being
        able to report on any entry of it grants nothing they do not have.
        """

        if request_user_has_privilege(request, AI_STUDIO_PRIVILEGE):
            return

        event = await self.service.find_by_id(item_id)
        if event is None:
            # Answering the 404 is left to the base handler, which looks the event up again
            return

        user_id = get_request_user_id(request)
        if user_id is None or user_id != cast(AIEvent, event).user_id:
            raise SuperdeskApiError.forbiddenError(
                message=gettext("Only the user an AI action was run for can report what was done with its answers")
            )
