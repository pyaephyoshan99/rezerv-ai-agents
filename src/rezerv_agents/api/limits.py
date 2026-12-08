"""Request body limits enforced while the body is read (H1, review P1).

``Content-Length`` can be left out (chunked upload) or be wrong, so a limit checked on the header or on the
finished body does not protect memory. ``read_body_limited`` reads the stream and stops as soon as the body
passes the limit, before buffering more. A declared length over the limit is refused without reading; a
malformed or negative one is refused as a bad request.
"""

from __future__ import annotations

from starlette.requests import Request


class BodyTooLargeError(Exception):
    pass


class BadContentLengthError(Exception):
    pass


async def read_body_limited(request: Request, limit: int) -> bytes:
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isdigit():
            raise BadContentLengthError(f"malformed Content-Length: {length[:40]!r}")
        if int(length) > limit:
            raise BodyTooLargeError(f"declared {length} bytes, more than {limit}")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLargeError(f"body is more than {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
