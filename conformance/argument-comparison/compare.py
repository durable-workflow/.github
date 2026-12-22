"""Reference comparison of a step's recorded and current arguments.

Works on the tagged values that ``codec-differential/avro_frame.py`` decodes, so
it doesn't depend on any SDK's types. The rules are in this directory's README.
"""

from __future__ import annotations

import json
import re
import struct
from fractions import Fraction
from typing import Any

_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def differences(recorded: dict[str, Any], current: dict[str, Any], path: str = "") -> list[str]:
    """The paths at which two values differ."""
    (old_kind, old), (new_kind, new) = _only(recorded), _only(current)
    if old_kind in ("long", "double") and new_kind in ("long", "double"):
        return [] if _number(old_kind, old) == _number(new_kind, new) else [path]
    if old_kind != new_kind:
        return [path]
    if old_kind == "array":
        found = []
        for index in range(max(len(old), len(new))):
            here = f"{path}[{index}]"
            if index < len(old) and index < len(new):
                found += differences(old[index], new[index], here)
            else:
                found.append(here)
        return found
    if old_kind == "map":
        before, after = dict(old), dict(new)
        found = []
        for key in sorted(before.keys() | after.keys(), key=lambda key: key.encode()):
            found += differences(before.get(key, {"null": None}), after.get(key, {"null": None}), path + _step(key))
        return found
    return [] if old == new else [path]


def _only(value: dict[str, Any]) -> tuple[str, Any]:
    ((kind, content),) = value.items()
    return kind, content


def _number(kind: str, content: str) -> Fraction:
    if kind == "long":
        return Fraction(int(content))
    return Fraction(struct.unpack(">d", bytes.fromhex(content))[0])


def _step(key: str) -> str:
    return f".{key}" if _PLAIN_KEY.fullmatch(key) else f"[{json.dumps(key, ensure_ascii=False)}]"
