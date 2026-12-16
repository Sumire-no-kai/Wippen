import json
import unittest
from unittest.mock import patch

import httpx2

from wippen.providers import model_list

FIXTURE_KEY = "synthetic-key-for-model-list-tests"


def mock_client(handle, seen):
    """Stand in for the SDK's default client while keeping the options Wippen passes."""

    def client(**options):
        seen.update(options)
        return httpx2.Client(transport=httpx2.MockTransport(handle), **options)

    return client


class ModelListTests(unittest.TestCase):
    def test_chat_completions_lists_models_at_the_official_endpoint(self):
        requests, options = [], {}

        def handle(request):
            requests.append(request)
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": "deepseek-v4-pro", "object": "model", "created": 0, "owned_by": "deepseek"},
            ]})

        with patch("openai.DefaultHttpxClient", mock_client(handle, options)):
            models = model_list.list_models("chat-completions", "https://api.deepseek.com", FIXTURE_KEY)
        self.assertEqual(models, ("deepseek-v4-pro",))
        self.assertEqual(str(requests[0].url), "https://api.deepseek.com/models")
        self.assertEqual(requests[0].headers["authorization"], f"Bearer {FIXTURE_KEY}")
        self.assertIs(options["follow_redirects"], False)

    def test_anthropic_lists_every_page(self):
        pages = iter([
            {"data": [{"id": "claude-a", "type": "model", "display_name": "A", "created_at": "2026-01-01T00:00:00Z"}],
             "has_more": True, "first_id": "claude-a", "last_id": "claude-a"},
            {"data": [{"id": "claude-b", "type": "model", "display_name": "B", "created_at": "2026-01-01T00:00:00Z"}],
             "has_more": False, "first_id": "claude-b", "last_id": "claude-b"},
        ])
        requests = []

        def handle(request):
            requests.append(request)
            return httpx2.Response(200, json=next(pages))

        with patch("anthropic.DefaultHttpxClient", mock_client(handle, {})):
            models = model_list.list_models("anthropic", "https://api.anthropic.com", FIXTURE_KEY)
        self.assertEqual(models, ("claude-a", "claude-b"))
        self.assertEqual(requests[0].headers["x-api-key"], FIXTURE_KEY)
        self.assertEqual(requests[1].url.params["after_id"], "claude-a")

    def test_a_refused_key_and_other_failures_are_distinguished(self):
        cases = (
            (httpx2.Response(401, json={"error": {"message": "bad key"}}), model_list.KeyRejected, "HTTP 401"),
            (httpx2.Response(403, json={"error": {"message": "no access"}}), model_list.KeyRejected, "HTTP 403"),
            (httpx2.Response(503, json={"error": {"message": "busy"}}), model_list.ListFailed, "HTTP 503"),
            # The key must not follow a redirect to another origin.
            (httpx2.Response(302, headers={"location": "https://example.invalid/models"}), model_list.ListFailed,
             "HTTP 302"),
        )
        for response, error, message in cases:
            with self.subTest(status=response.status_code):
                with (
                    patch("openai.DefaultHttpxClient", mock_client(lambda _request, reply=response: reply, {})),
                    self.assertRaises(error) as raised,
                ):
                    model_list.list_models("openai", "https://api.openai.com/v1", FIXTURE_KEY)
                self.assertEqual(str(raised.exception), message)
                self.assertNotIn(FIXTURE_KEY, str(raised.exception))

    def test_an_unreachable_provider_fails_without_the_key(self):
        def handle(request):
            raise httpx2.ConnectError("refused", request=request)

        with (
            patch("openai.DefaultHttpxClient", mock_client(handle, {})),
            self.assertRaises(model_list.ListFailed) as raised,
        ):
            model_list.list_models("openai", "https://api.openai.com/v1", FIXTURE_KEY)
        self.assertEqual(str(raised.exception), "could not connect")

    def test_gemini_pages_and_recognizes_an_invalid_key(self):
        requests = []

        def pages(request):
            requests.append(request)
            if "pageToken" not in request.url.params:
                return httpx2.Response(200, json={"models": [{"name": "models/gemini-a"}], "nextPageToken": "next"})
            return httpx2.Response(200, json={"models": [{"name": "models/gemini-b"}, {"name": "tunedModels/x"}]})

        invalid = json.dumps({"error": {"code": 400, "status": "INVALID_ARGUMENT", "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"},
        ]}})
        endpoint = "https://generativelanguage.googleapis.com/v1beta/"
        with patch.object(httpx2, "HTTPTransport", lambda **_options: httpx2.MockTransport(pages)):
            self.assertEqual(model_list.list_models("gemini", endpoint, FIXTURE_KEY), ("gemini-a", "gemini-b"))
        self.assertEqual(requests[0].headers["x-goog-api-key"], FIXTURE_KEY)
        self.assertEqual(str(requests[0].url).split("?")[0], endpoint + "models")
        with (
            patch.object(httpx2, "HTTPTransport", lambda **_options: httpx2.MockTransport(
                lambda _request: httpx2.Response(400, text=invalid))),
            self.assertRaises(model_list.KeyRejected),
        ):
            model_list.list_models("gemini", endpoint, FIXTURE_KEY)


if __name__ == "__main__":
    unittest.main()
