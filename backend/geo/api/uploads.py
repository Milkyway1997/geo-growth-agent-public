"""Bound JSON upload size before parsing. Support plain and FileReader base64."""

from __future__ import annotations

import base64
import binascii
import re

from fastapi import HTTPException
from fastapi.routing import APIRoute
from starlette.types import Receive, Scope, Send

from geo.content import media


def encoded_limit() -> int:
    return 4 * ((media.MAX_BYTES + 2) // 3)


class ImageUploadRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        remaining = encoded_limit() + 16_384  # metadata, JSON keys and escapes

        async def bounded_receive():
            nonlocal remaining
            message = await receive()
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(413, "图片请求超过上限")
            return message

        await super().handle(scope, bounded_receive, send)


def image_bytes(raw: str) -> bytes:
    header, sep, body = raw.partition(",")
    if not sep:
        body = raw
    elif not re.fullmatch(r"data:image/[a-zA-Z0-9.+-]{1,64};base64", header, re.IGNORECASE):
        raise HTTPException(422, "图片数据不是有效的 base64")
    if len(body) > encoded_limit():
        raise HTTPException(413, "图片超过大小上限")
    if not body:
        raise HTTPException(422, "图片数据不是有效的 base64")
    try:
        decoded = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "图片数据不是有效的 base64") from exc
    if len(decoded) > media.MAX_BYTES:
        raise HTTPException(413, "图片超过大小上限")
    return decoded
