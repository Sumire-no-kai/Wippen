"""Ask a provider which models a key can use, which also checks the key."""

TIMEOUT_SECONDS = 15
# Bounds a misbehaving paginated listing. Real listings fit in one or two pages.
MAX_PAGES = 20


class KeyRejected(Exception):
    """The provider refused the key. The message names only the HTTP status."""


class ListFailed(Exception):
    """The provider could not be asked, so the key is still unchecked."""


def list_models(kind: str, endpoint: str, key: str) -> tuple[str, ...]:
    """Return the model IDs the provider lists for this key at its official endpoint.

    `kind` is `anthropic`, `openai`, `gemini` or `chat-completions`. The key must
    stay on `endpoint`, so redirects are refused and nothing is retried.
    """
    if kind == "gemini":
        return _gemini_models(endpoint, key)
    if kind == "anthropic":
        import anthropic as sdk
        from anthropic import Anthropic as Client
    else:
        import openai as sdk
        from openai import OpenAI as Client
    client = Client(
        api_key=key, base_url=endpoint, max_retries=0, timeout=TIMEOUT_SECONDS,
        http_client=sdk.DefaultHttpxClient(follow_redirects=False),
    )
    try:
        page = client.models.list(limit=1000) if kind == "anthropic" else client.models.list()
        models, pages = [], 0
        while True:
            pages += 1
            models.extend(model.id for model in page.data)
            if pages >= MAX_PAGES or not page.has_next_page():
                return tuple(models)
            page = page.get_next_page()
    except (sdk.AuthenticationError, sdk.PermissionDeniedError) as exc:
        raise KeyRejected(f"HTTP {exc.status_code}") from None
    except sdk.APIStatusError as exc:
        raise ListFailed(f"HTTP {exc.status_code}") from None
    except sdk.APITimeoutError:
        raise ListFailed("the request timed out") from None
    except sdk.APIConnectionError:
        raise ListFailed("could not connect") from None
    finally:
        client.close()


def _gemini_models(endpoint: str, key: str) -> tuple[str, ...]:
    import httpx2

    models: list[str] = []
    token = None
    with httpx2.Client(
        base_url=endpoint, headers={"x-goog-api-key": key}, follow_redirects=False,
        timeout=TIMEOUT_SECONDS, transport=httpx2.HTTPTransport(retries=0),
    ) as client:
        for _ in range(MAX_PAGES):
            try:
                response = client.get("models", params={"pageSize": 1000, **({"pageToken": token} if token else {})})
            except httpx2.TimeoutException:
                raise ListFailed("the request timed out") from None
            except httpx2.TransportError:
                raise ListFailed("could not connect") from None
            # Google answers an invalid key with 400 and reason API_KEY_INVALID.
            if response.status_code in (401, 403) or (
                response.status_code == 400 and "API_KEY_INVALID" in response.text
            ):
                raise KeyRejected(f"HTTP {response.status_code}")
            if response.status_code != 200:
                raise ListFailed(f"HTTP {response.status_code}")
            try:
                body = response.json()
            except ValueError:
                raise ListFailed("the response was not JSON") from None
            for model in body.get("models", []) if isinstance(body, dict) else []:
                name = model.get("name") if isinstance(model, dict) else None
                if isinstance(name, str) and name.startswith("models/"):
                    models.append(name.removeprefix("models/"))
            token = body.get("nextPageToken") if isinstance(body, dict) else None
            if not isinstance(token, str) or not token:
                break
    return tuple(models)
