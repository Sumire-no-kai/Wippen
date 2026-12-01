"""Attribute an HTTP validation error to one attachment in the exact encoded request."""

import re

import anthropic
import openai

from .messages import MediaRejected


# Checked 2026-12-01 against the pinned SDKs and the provider error references:
# https://platform.claude.com/docs/en/api/errors
# https://developers.openai.com/api/reference/resources/responses/methods/create
# Anthropic keeps the error envelope; the OpenAI SDK unwraps its "error" member.
_IMAGE_CODES = {
    "invalid_image", "invalid_image_format", "invalid_base64_image", "invalid_image_url",
    "image_too_large", "image_too_small", "image_parse_error", "invalid_image_mode",
    "image_file_too_large", "unsupported_image_media_type", "empty_image_file",
    "image_content_policy_violation",
}
_FILE_CODES = {"invalid_file", "invalid_file_format", "unsupported_file_type", "file_too_large"}
_VALIDATION = {None, "invalid_request", "invalid_request_error", "invalid_value", "invalid_type", "unsupported_value"}
_PATH = re.compile(r"(?:messages|input)(?:\.(?:[a-z_][a-z_0-9]*|[0-9]+)|\[[0-9]+\])+")
_IMAGE_TYPES = {"image", "input_image", "image_url"}
_NOUN = r"images?|input_image|image_url|pdf|document|input_file|file|base64|media type"
_MEDIA_FAILURE = re.compile(
    r"(?:\b(?:invalid|unsupported|malformed|empty) |\binvalid value:\s*['`\"]?|"
    r"\b(?:could not|cannot|unable to) (?:process|decode|read) (?:the |this )?|"
    r"\bdoes not support (?:the |this )?)"
    rf"(?P<object>{_NOUN})\b|"
    rf"\b(?P<subject>{_NOUN})\b(?: (?:file|format|input|data|media type))? (?:is |are |was |were )?"
    r"(?:invalid|unsupported|not supported|not allowed|too large|too small|exceeds?|does not match|must be)\b",
)


def _at_path(request: dict, path: object, locations: dict, *, anthropic_path: bool) -> tuple[dict, tuple] | None:
    """Walk every segment, remembering a registered enclosing block. Equal copies do not count."""
    if not isinstance(path, str) or not _PATH.fullmatch(path):
        return None
    node = request
    match = None
    consumed_tag = False
    for key in re.findall(r"[a-z_][a-z_0-9]*|[0-9]+", path):
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdigit() and len(key) <= len(str(len(node))) and int(key) < len(node):
            node = node[int(key)]
        elif (anthropic_path and not consumed_tag and isinstance(node, dict)
              and key in {"image", "document", "tool_result", "base64"} and node.get("type") == key):
            # A tagged-union diagnostic can spell out the branch between two actual fields.
            consumed_tag = True
            continue
        else:
            return None
        consumed_tag = False
        if isinstance(node, dict) and id(node) in locations:
            match = node, locations[id(node)]
    return match


def classify_media_rejection(
    exc: Exception, request: dict, locations: dict[int, tuple[int, int, str | None]],
) -> MediaRejected | None:
    """Return a sanitized error only when both the diagnostic and its locator identify media."""
    if not locations or not isinstance(exc, (anthropic.APIStatusError, openai.APIStatusError)):
        return None
    if exc.response.status_code not in (400, 422) or not isinstance(exc.body, dict):
        return None
    is_anthropic = isinstance(exc, anthropic.APIStatusError)
    detail = exc.body.get("error") if is_anthropic else exc.body
    if not isinstance(detail, dict):
        return None
    message = detail.get("message")
    if not isinstance(message, str):
        return None
    if is_anthropic:
        if detail.get("type") != "invalid_request_error":
            return None
        path, separator, message = message.partition(":")
        if not separator:
            return None
        extra = detail.get("details")
        code = extra.get("error_code") if isinstance(extra, dict) else None
    else:
        path, code = detail.get("param"), detail.get("code")
        category = detail.get("type")
        if category is not None and not isinstance(category, str):
            return None
        if category in _IMAGE_CODES or category in _FILE_CODES:
            if code is not None and code != category:
                return None
            code = category
        elif category not in _VALIDATION:
            return None

    target = _at_path(request, path, locations, anthropic_path=is_anthropic)
    if target is None or (code is not None and not isinstance(code, str)):
        return None
    part, (message_index, block_index, call_id) = target
    image = part["type"] in _IMAGE_TYPES
    if code in _IMAGE_CODES or code in _FILE_CODES:
        if image != (code in _IMAGE_CODES):
            return None
    else:
        # A generic error type or status is insufficient. A path can also occur in
        # context-limit diagnostics; those must keep their existing recovery path.
        description = message[:300].lower()
        if code not in _VALIDATION or "context" in description or "token" in description:
            return None
        failure = _MEDIA_FAILURE.search(description)
        if failure is None:
            return None
        kind = failure.group("object") or failure.group("subject")
        if kind not in {"base64", "media type"} and image != (kind in {"image", "images", "input_image", "image_url"}):
            return None
    noun = "image" if image else "PDF"
    return MediaRejected(f"The provider rejected this {noun} attachment.",
                         message_index=message_index, block_index=block_index, call_id=call_id)
