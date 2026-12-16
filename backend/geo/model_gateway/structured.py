"""Strict decoding for model responses used as evidence or release gates."""

import json
import math
import re

_FENCE = re.compile(r"`{3}(?:json)?\s*(.*?)\s*`{3}", re.IGNORECASE | re.DOTALL)


class InvalidModelOutput(ValueError):
    """Raised without including provider output in logs."""


def _unique(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise InvalidModelOutput("duplicate JSON key")
    return fields


def _finite(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise InvalidModelOutput("non-finite number")
    return result


def read_object(text: str | None) -> dict:
    """Read one whole JSON object, optionally inside a balanced Markdown fence."""
    if not isinstance(text, str):
        raise InvalidModelOutput("missing model output")
    text = text.strip()
    if match := _FENCE.fullmatch(text):
        text = match.group(1)
    try:
        obj = json.loads(
            text, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite
        )
    except (ValueError, RecursionError):
        raise InvalidModelOutput("invalid model JSON") from None
    if not isinstance(obj, dict):
        raise InvalidModelOutput("expected a JSON object")
    return obj


def read_result(result) -> dict:
    """A valid JSON prefix is insufficient if the provider did not finish."""
    reason = getattr(result, "finish_reason", None)
    tools = getattr(result, "tool_calls", None)
    if (
        getattr(result, "provider_refusal", False) is True
        or isinstance(tools, list)
        and tools
        or isinstance(reason, str)
        and reason.lower() not in {"stop", "end_turn", "stop_sequence"}
    ):
        raise InvalidModelOutput("incomplete output")
    return read_object(result.content)
