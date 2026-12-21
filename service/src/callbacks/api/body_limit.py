"""A limit on the size of request bodies."""

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from callbacks.api.problems import problem_response


class _BodyTooLargeError(Exception):
    pass


class BodyLimitMiddleware:
    """Answers 413 when a request body is larger than ``max_bytes``.

    The ``Content-Length`` header gives an early answer, but a client can
    leave it out or send a chunked body. So the middleware also counts the
    bytes as the app reads them, and stops reading at the limit.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        request = Request(scope)
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self._max_bytes:
            await self._reject(request, scope, receive, send)
            return

        received = 0
        response_started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    raise _BodyTooLargeError
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            response_started = response_started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self._app(scope, counting_receive, tracking_send)
        except _BodyTooLargeError:
            if response_started:
                raise
            await self._reject(request, scope, receive, send)

    async def _reject(self, request: Request, scope: Scope, receive: Receive, send: Send) -> None:
        response = problem_response(
            request,
            413,
            "body-too-large",
            "The request body is too large",
            f"Send a body of at most {self._max_bytes} bytes.",
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)
