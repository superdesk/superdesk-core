# -*- coding: utf-8; -*-
#
# This file is part of Superdesk.
#
# Copyright 2013 to present Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

import asyncio
import json
from unittest import mock

import aiohttp

from superdesk.ai.config import config as ai_config
from superdesk.ai.errors import AIErrorKind, AIProviderError
from superdesk.ai.providers.base import CompletionMessage, CompletionRequest
from superdesk.ai.providers.openai_compatible import OpenAICompatibleClient
from superdesk.tests import TestCase
from superdesk.tests.http_mocks import CallbackResult, mock_http

from .providers_test import ADMIN_USER, PROVIDER, USER_WITHOUT_PRIVILEGES, StubUserAuth

BASE_URL = "https://provider.test/v1"
API_KEY = "secret-key"
MODELS_URL = f"{BASE_URL}/models"
COMPLETIONS_URL = f"{BASE_URL}/chat/completions"

MODELS_PAYLOAD = {"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-4o"}]}
COMPLETION_PAYLOAD = {
    "model": "gpt-4o-mini-2024-07-18",
    "choices": [{"message": {"role": "assistant", "content": "A headline"}}],
    "usage": {"prompt_tokens": 42, "completion_tokens": 7},
}


def capture_requests(http_mock, url: str, method: str, repeat: bool = False, **result_kwargs) -> list[dict]:
    """Mock a route and collect the keyword arguments each request was made with"""

    requests: list[dict] = []

    def callback(request_url, **kwargs):
        requests.append(kwargs)
        return CallbackResult(**result_kwargs)

    http_mock.add(url, method, callback=callback, repeat=repeat)
    return requests


def refused_connection() -> aiohttp.ClientConnectorError:
    """The error aiohttp raises when the connection to the provider cannot be opened at all"""

    return aiohttp.ClientConnectorError(
        mock.MagicMock(host="provider.test", port=443, ssl=True), ConnectionRefusedError()
    )


def completion_request(**updates) -> CompletionRequest:
    return CompletionRequest(
        model="gpt-4o-mini",
        messages=[CompletionMessage(role="user", content="Write a headline")],
        **updates,
    )


class OpenAICompatibleClientTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.http_mock = mock_http(self)
        self.client = OpenAICompatibleClient(base_url=BASE_URL, api_key=API_KEY)

    async def test_complete_returns_the_content_model_and_token_usage(self):
        self.http_mock.post(COMPLETIONS_URL, payload=COMPLETION_PAYLOAD)

        result = await self.client.complete(completion_request())

        self.assertEqual(result.content, "A headline")
        self.assertEqual(result.model, "gpt-4o-mini-2024-07-18")
        self.assertEqual(result.input_tokens, 42)
        self.assertEqual(result.output_tokens, 7)
        self.assertEqual(result.raw_usage, {"prompt_tokens": 42, "completion_tokens": 7})

    async def test_complete_returns_why_the_provider_stopped_writing(self):
        choice = {**COMPLETION_PAYLOAD["choices"][0], "finish_reason": "length"}
        self.http_mock.post(COMPLETIONS_URL, payload={**COMPLETION_PAYLOAD, "choices": [choice]})

        result = await self.client.complete(completion_request())

        self.assertEqual(result.finish_reason, "length")

    async def test_complete_has_no_finish_reason_when_the_provider_gives_none_or_one_that_is_not_text(self):
        for finish_reason in (None, 3, ["stop"]):
            with self.subTest(finish_reason=finish_reason):
                choice = {**COMPLETION_PAYLOAD["choices"][0], "finish_reason": finish_reason}
                self.http_mock.post(COMPLETIONS_URL, payload={**COMPLETION_PAYLOAD, "choices": [choice]})

                result = await self.client.complete(completion_request())

                self.assertIsNone(result.finish_reason)

    async def test_complete_sends_the_api_key_as_a_bearer_token(self):
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)

        await self.client.complete(completion_request())

        self.assertEqual(requests[0]["headers"]["Authorization"], f"Bearer {API_KEY}")

    async def test_complete_sends_the_configured_extra_headers(self):
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)
        client = OpenAICompatibleClient(
            base_url=BASE_URL,
            api_key=API_KEY,
            config={"headers": {"HTTP-Referer": "https://superdesk.org"}},
        )

        await client.complete(completion_request())

        self.assertEqual(requests[0]["headers"]["HTTP-Referer"], "https://superdesk.org")

    async def test_complete_asks_for_a_json_object_only_when_json_mode_is_on(self):
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD, repeat=True)

        await self.client.complete(completion_request(json_mode=True, max_tokens=120, temperature=0.2))
        await self.client.complete(completion_request())

        self.assertEqual(requests[0]["json"]["response_format"], {"type": "json_object"})
        self.assertEqual(requests[0]["json"]["max_tokens"], 120)
        self.assertEqual(requests[0]["json"]["temperature"], 0.2)
        self.assertEqual(requests[0]["json"]["messages"], [{"role": "user", "content": "Write a headline"}])
        self.assertNotIn("response_format", requests[1]["json"])
        self.assertNotIn("max_tokens", requests[1]["json"])

    async def test_complete_raises_invalid_response_when_the_body_has_no_choices(self):
        self.http_mock.post(COMPLETIONS_URL, payload={"error": "no choices here"})

        with self.assertRaises(AIProviderError) as context:
            await self.client.complete(completion_request())

        self.assertEqual(context.exception.kind, AIErrorKind.INVALID_RESPONSE)

    async def test_complete_raises_invalid_response_when_the_body_is_not_json(self):
        self.http_mock.post(COMPLETIONS_URL, body="<html>gateway</html>")

        with self.assertRaises(AIProviderError) as context:
            await self.client.complete(completion_request())

        self.assertEqual(context.exception.kind, AIErrorKind.INVALID_RESPONSE)

    async def test_list_models_returns_the_model_ids(self):
        self.http_mock.get(MODELS_URL, payload=MODELS_PAYLOAD)

        self.assertEqual(await self.client.list_models(), ["gpt-4o-mini", "gpt-4o"])

    async def test_list_models_raises_invalid_response_when_the_body_has_no_data(self):
        self.http_mock.get(MODELS_URL, payload={"models": ["gpt-4o-mini"]})

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertEqual(context.exception.kind, AIErrorKind.INVALID_RESPONSE)

    async def test_a_rejected_key_raises_an_auth_error(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.http_mock.get(MODELS_URL, status=status)

                with self.assertRaises(AIProviderError) as context:
                    await self.client.list_models()

                self.assertEqual(context.exception.kind, AIErrorKind.AUTH)
                self.assertEqual(context.exception.status_code, status)

    async def test_too_many_requests_raises_a_rate_limit_error(self):
        self.http_mock.get(MODELS_URL, status=429)

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertEqual(context.exception.kind, AIErrorKind.RATE_LIMIT)

    async def test_a_server_error_raises_an_upstream_error(self):
        self.http_mock.get(MODELS_URL, status=503)

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)

    async def test_a_rejected_request_raises_an_upstream_error(self):
        self.http_mock.get(MODELS_URL, status=400)

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)

    async def test_a_provider_that_does_not_answer_raises_a_timeout_error(self):
        self.http_mock.get(MODELS_URL, exception=asyncio.TimeoutError())

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertEqual(context.exception.kind, AIErrorKind.TIMEOUT)

    async def test_a_provider_that_cannot_be_reached_raises_an_upstream_error(self):
        self.http_mock.get(MODELS_URL, exception=aiohttp.ClientConnectionError("no route"))

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)

    async def test_the_api_key_is_not_repeated_in_the_error_of_a_failed_request(self):
        self.http_mock.get(MODELS_URL, status=401, payload={"error": f"Incorrect API key provided: {API_KEY}"})

        with self.assertRaises(AIProviderError) as context:
            await self.client.list_models()

        self.assertNotIn(API_KEY, str(context.exception))
        self.assertNotIn(API_KEY, context.exception.message)

    async def test_no_authorization_header_is_sent_when_the_provider_has_no_api_key(self):
        for api_key in (None, ""):
            with self.subTest(api_key=api_key):
                requests = self._capture_requests(MODELS_URL, "GET", payload=MODELS_PAYLOAD)

                await OpenAICompatibleClient(base_url=BASE_URL, api_key=api_key).list_models()

                self.assertNotIn("Authorization", requests[0]["headers"])

    async def test_a_connection_refused_at_once_is_tried_again(self):
        self.http_mock.post(COMPLETIONS_URL, exception=refused_connection())
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)

        result = await self._without_retry_delay(self.client.complete(completion_request()))

        self.assertEqual(result.content, "A headline")
        self.assertEqual(len(requests), 1)

    async def test_a_connection_refused_twice_is_reported_as_unreachable(self):
        self.http_mock.post(COMPLETIONS_URL, exception=refused_connection())
        self.http_mock.post(COMPLETIONS_URL, exception=refused_connection())
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)

        with self.assertRaises(AIProviderError) as context:
            await self._without_retry_delay(self.client.complete(completion_request()))

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)
        self.assertEqual(requests, [])

    async def test_a_connection_that_took_long_to_fail_is_not_tried_again(self):
        self.http_mock.post(COMPLETIONS_URL, exception=refused_connection())
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)
        clock = iter([100.0, 103.0])

        with mock.patch("superdesk.ai.providers.openai_compatible._clock", side_effect=lambda: next(clock)):
            with self.assertRaises(AIProviderError) as context:
                await self._without_retry_delay(self.client.complete(completion_request()))

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)
        self.assertEqual(requests, [])

    async def test_a_refused_connection_is_not_tried_again_without_time_left(self):
        """A retry with no time left would run without any timeout"""

        self.http_mock.post(COMPLETIONS_URL, exception=refused_connection())
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)
        clock = iter([100.0, 101.6])

        with (
            mock.patch.object(ai_config, "request_timeout", 2),
            mock.patch("superdesk.ai.providers.openai_compatible._clock", side_effect=lambda: next(clock)),
        ):
            with self.assertRaises(AIProviderError) as context:
                await self._without_retry_delay(self.client.complete(completion_request()), delay=0.5)

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)
        self.assertEqual(requests, [])

    async def test_a_refused_connection_is_not_tried_again_when_the_pause_ends_after_the_deadline(self):
        """A busy server can resume the run long after the pause it asked for"""

        self.http_mock.post(COMPLETIONS_URL, exception=refused_connection())
        requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)
        clock = iter([100.0, 100.1, 106.0])

        with (
            mock.patch.object(ai_config, "request_timeout", 5),
            mock.patch("superdesk.ai.providers.openai_compatible._clock", side_effect=lambda: next(clock)),
        ):
            with self.assertRaises(AIProviderError) as context:
                await self._without_retry_delay(self.client.complete(completion_request()))

        self.assertEqual(context.exception.kind, AIErrorKind.UPSTREAM)
        self.assertEqual(requests, [])

    async def test_a_failure_after_the_request_was_sent_is_not_tried_again(self):
        """The provider may already be working on it, and would be paid twice"""

        for error in (aiohttp.ServerDisconnectedError(), asyncio.TimeoutError()):
            with self.subTest(error=type(error).__name__):
                self.http_mock.post(COMPLETIONS_URL, exception=error)
                requests = self._capture_requests(COMPLETIONS_URL, "POST", payload=COMPLETION_PAYLOAD)

                with self.assertRaises(AIProviderError):
                    await self._without_retry_delay(self.client.complete(completion_request()))

                self.assertEqual(requests, [])
                self.http_mock.clear()

    async def _without_retry_delay(self, awaitable, delay=0):
        with mock.patch("superdesk.ai.providers.openai_compatible.CONNECT_RETRY_DELAY_SECONDS", delay):
            return await awaitable

    def _capture_requests(self, url: str, method: str, repeat: bool = False, **result_kwargs) -> list[dict]:
        return capture_requests(self.http_mock, url, method, repeat=repeat, **result_kwargs)


class AIRequestTimeoutConfigTestCase(TestCase):
    app_config = {"AI_REQUEST_TIMEOUT": 5}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.http_mock = mock_http(self)

    async def test_the_request_timeout_is_read_from_the_ai_request_timeout_setting(self):
        self.assertEqual(ai_config.request_timeout, 5)

    async def test_requests_use_the_configured_request_timeout(self):
        requests = capture_requests(self.http_mock, MODELS_URL, "GET", payload=MODELS_PAYLOAD)

        await OpenAICompatibleClient(base_url=BASE_URL, api_key=API_KEY).list_models()

        self.assertEqual(requests[0]["timeout"].total, 5)

    async def test_a_retried_connection_only_gets_the_time_left(self):
        self.http_mock.get(MODELS_URL, exception=refused_connection())
        requests = capture_requests(self.http_mock, MODELS_URL, "GET", payload=MODELS_PAYLOAD)

        with mock.patch("superdesk.ai.providers.openai_compatible.CONNECT_RETRY_DELAY_SECONDS", 1):
            await OpenAICompatibleClient(base_url=BASE_URL, api_key=API_KEY).list_models()

        self.assertLessEqual(requests[0]["timeout"].total, 4)


class AIProviderEndpointsTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._original_auth = self.async_app.auth
        self.async_app.auth = StubUserAuth(ADMIN_USER)
        self.addCleanup(self._restore_auth)
        self.http_mock = mock_http(self)

        response = await self.test_client.post(
            "/api/ai_providers",
            json={**PROVIDER, "base_url": BASE_URL, "api_key": API_KEY},
        )
        self.assertEqual(response.status_code, 201, await response.get_data())
        created = await response.get_json()
        self.provider_id = created["_id"]
        self.provider_etag = created["_etag"]

    def _restore_auth(self):
        self.async_app.auth = self._original_auth

    async def test_models_endpoint_stops_sending_a_key_once_it_has_been_cleared(self):
        requests = capture_requests(self.http_mock, MODELS_URL, "GET", payload=MODELS_PAYLOAD)

        response = await self.test_client.patch(
            f"/api/ai_providers/{self.provider_id}",
            json={"api_key": None},
            headers={"If-Match": self.provider_etag},
        )
        self.assertEqual(response.status_code, 200)

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Authorization", requests[0]["headers"])

    async def test_models_endpoint_returns_the_provider_models(self):
        self.http_mock.get(MODELS_URL, payload=MODELS_PAYLOAD)

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(await response.get_json(), {"models": ["gpt-4o-mini", "gpt-4o"]})

    async def test_models_endpoint_returns_the_full_catalogue_when_available_models_is_set(self):
        """The endpoint is what an administrator picks ``available_models`` from, so it never filters"""

        self.http_mock.get(MODELS_URL, payload=MODELS_PAYLOAD)

        patched = await self.test_client.patch(
            f"/api/ai_providers/{self.provider_id}",
            json={"available_models": ["gpt-4o-mini"], "default_model": "gpt-4o-mini"},
            headers={"If-Match": self.provider_etag},
        )
        self.assertEqual(patched.status_code, 200, await patched.get_data())

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(await response.get_json(), {"models": ["gpt-4o-mini", "gpt-4o"]})

    async def test_models_endpoint_answers_404_for_an_unknown_provider(self):
        response = await self.test_client.get("/api/ai_providers/6543210987654321098765ab/models")

        self.assertEqual(response.status_code, 404)

    async def test_models_endpoint_requires_the_ai_studio_privilege(self):
        self.async_app.auth = StubUserAuth(USER_WITHOUT_PRIVILEGES)

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 403)

    async def test_models_endpoint_answers_502_when_the_provider_rejects_the_credentials(self):
        self.http_mock.get(MODELS_URL, status=401)

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        body = await response.get_json()
        self.assertEqual(response.status_code, 502)
        self.assertNotIn(API_KEY, body["_message"])
        # Administrators set the provider up, so they are told what the provider answered
        self.assertIn("HTTP 401", body["_message"])
        self.assertEqual(body["error_kind"], "auth")

    async def test_models_endpoint_answers_429_when_the_provider_rate_limits(self):
        self.http_mock.get(MODELS_URL, status=429)

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 429)

    async def test_models_endpoint_answers_504_when_the_provider_does_not_answer(self):
        self.http_mock.get(MODELS_URL, exception=asyncio.TimeoutError())

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 504)

    async def test_models_endpoint_answers_502_when_the_provider_fails(self):
        self.http_mock.get(MODELS_URL, status=500)

        response = await self.test_client.get(f"/api/ai_providers/{self.provider_id}/models")

        self.assertEqual(response.status_code, 502)

    async def test_test_endpoint_reports_a_provider_that_answers(self):
        self.http_mock.get(MODELS_URL, payload=MODELS_PAYLOAD)

        response = await self.test_client.post(f"/api/ai_providers/{self.provider_id}/test")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(await response.get_json(), {"ok": True, "models_count": 2, "error": None})

    async def test_test_endpoint_reports_a_failing_provider_without_failing_the_request(self):
        self.http_mock.get(MODELS_URL, status=401)

        response = await self.test_client.post(f"/api/ai_providers/{self.provider_id}/test")

        self.assertEqual(response.status_code, 200)
        body = await response.get_json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["models_count"], 0)
        self.assertIn("401", body["error"])
        self.assertNotIn(API_KEY, body["error"])

    async def test_test_endpoint_requires_the_ai_studio_privilege(self):
        self.async_app.auth = StubUserAuth(USER_WITHOUT_PRIVILEGES)

        response = await self.test_client.post(f"/api/ai_providers/{self.provider_id}/test")

        self.assertEqual(response.status_code, 403)


UNSAVED_BASE_URL = "https://unsaved-provider.test/v1"
UNSAVED_API_KEY = "typed-but-unsaved-key"
UNSAVED_MODELS_URL = f"{UNSAVED_BASE_URL}/models"
UNSAVED_CONNECTION = {
    "provider_type": "openai_compatible",
    "base_url": UNSAVED_BASE_URL,
    "api_key": UNSAVED_API_KEY,
}


class AIProviderUnsavedModelsEndpointTestCase(TestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self._original_auth = self.async_app.auth
        self.async_app.auth = StubUserAuth(ADMIN_USER)
        self.addCleanup(self._restore_auth)
        self.http_mock = mock_http(self)

    def _restore_auth(self):
        self.async_app.auth = self._original_auth

    async def _list_models(self, **updates):
        return await self.test_client.post("/api/ai_providers/models", json={**UNSAVED_CONNECTION, **updates})

    async def test_lists_the_models_with_the_credentials_from_the_body(self):
        requests = capture_requests(self.http_mock, UNSAVED_MODELS_URL, "GET", payload=MODELS_PAYLOAD)

        response = await self._list_models(base_url=f"{UNSAVED_BASE_URL}/")

        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual(await response.get_json(), {"models": ["gpt-4o-mini", "gpt-4o"]})
        self.assertEqual(requests[0]["headers"]["Authorization"], f"Bearer {UNSAVED_API_KEY}")

    async def test_stores_nothing(self):
        self.http_mock.get(UNSAVED_MODELS_URL, payload=MODELS_PAYLOAD)

        response = await self._list_models()
        listing = await self.test_client.get("/api/ai_providers")

        self.assertEqual(response.status_code, 200)
        self.assertEqual((await listing.get_json())["_meta"]["total"], 0)

    async def test_requires_the_ai_studio_privilege(self):
        requests = capture_requests(self.http_mock, UNSAVED_MODELS_URL, "GET", payload=MODELS_PAYLOAD)
        self.async_app.auth = StubUserAuth(USER_WITHOUT_PRIVILEGES)

        response = await self._list_models()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(requests, [])

    async def test_answers_502_without_the_key_when_the_provider_rejects_the_credentials(self):
        self.http_mock.get(UNSAVED_MODELS_URL, status=401)

        with self.assertLogs("superdesk.ai.errors", level="WARNING") as logs:
            response = await self._list_models()

        body = await response.get_json()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(body["error_kind"], "auth")
        self.assertIn("HTTP 401", body["_message"])
        self.assertNotIn(UNSAVED_API_KEY, json.dumps(body))
        self.assertNotIn(UNSAVED_API_KEY, "\n".join(logs.output))

    async def test_answers_429_when_the_provider_rate_limits(self):
        self.http_mock.get(UNSAVED_MODELS_URL, status=429)

        response = await self._list_models()

        self.assertEqual(response.status_code, 429)

    async def test_answers_504_when_the_provider_does_not_answer(self):
        self.http_mock.get(UNSAVED_MODELS_URL, exception=asyncio.TimeoutError())

        response = await self._list_models()

        self.assertEqual(response.status_code, 504)

    async def test_rejects_an_unknown_provider_type_or_a_base_url_that_is_not_an_http_url(self):
        requests = capture_requests(self.http_mock, UNSAVED_MODELS_URL, "GET", repeat=True, payload=MODELS_PAYLOAD)

        for updates in (
            {"provider_type": "anthropic"},
            {"base_url": "ftp://unsaved-provider.test"},
            {"base_url": None},
        ):
            with self.subTest(**updates):
                response = await self._list_models(**updates)

                self.assertEqual(response.status_code, 400)
                self.assertNotIn(UNSAVED_API_KEY, (await response.get_data()).decode())

        self.assertEqual(requests, [])

    async def test_rejects_a_body_that_is_not_a_json_object(self):
        requests = capture_requests(self.http_mock, UNSAVED_MODELS_URL, "GET", repeat=True, payload=MODELS_PAYLOAD)

        for body in ([1], "x", None):
            with self.subTest(body=body):
                response = await self.test_client.post("/api/ai_providers/models", json=body)

                self.assertEqual(response.status_code, 400)

        self.assertEqual(requests, [])
