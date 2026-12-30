"""Cut a scripted provider stream the way a dropped connection does."""

import httpx2


class _CutBody(httpx2.SyncByteStream):
    def __init__(self, body: bytes, error: BaseException):
        self._body, self._error = body, error

    def __iter__(self):
        yield self._body
        raise self._error


def cut(response: httpx2.Response, error: BaseException | None = None) -> httpx2.Response:
    """Deliver the response's events without its end marker, then fail the read."""
    body = response.text.replace("event: done\n", "").replace("data: [DONE]\n\n", "")
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=_CutBody(
        body.encode(), error or httpx2.RemoteProtocolError("peer closed connection"),
    ))
