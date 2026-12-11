"""Lossless eligibility and validation for a single JSON syntax recovery attempt."""

import json
import re

from pydantic import BaseModel


ATOM = re.compile(
    r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"'
    r'|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?'
    r'|true|false|null'
)


def atoms(content: str) -> list[str]:
    """Retain every key and scalar verbatim; only JSON punctuation may change."""
    result = []
    position = 0
    while position < len(content):
        if content[position] in "{}[]:, \t\r\n":
            position += 1
            continue
        match = ATOM.match(content, position)
        if not match:
            raise ValueError("Output contains incomplete values or non-JSON text")
        result.append(match.group())
        position = match.end()
    return result


def eligible(content: str) -> bool:
    if not content.startswith("{") or len(content.encode()) > 64_000:
        return False
    try:
        json.loads(content)
    except json.JSONDecodeError:
        try:
            return bool(atoms(content))
        except ValueError:
            return False
    return False  # Valid JSON with invalid semantics is not a formatting error.


def validate_recovery(original: str, repaired: str, schema: type[BaseModel]):
    if atoms(original) != atoms(repaired):
        raise ValueError("Formatting recovery changed review keys or values")

    def unique_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Formatting recovery contains duplicate keys")
            value[key] = item
        return value

    # Strict schema validation: do not drop extra fields or invent missing data.
    return schema.model_validate(json.loads(repaired, object_pairs_hook=unique_object))
