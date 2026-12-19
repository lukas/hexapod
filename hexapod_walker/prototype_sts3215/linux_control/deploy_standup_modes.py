"""Merge saved robot modes into a staged deployment before any remote writes."""
from __future__ import annotations

import json
from pathlib import Path
import sys


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"nonfinite JSON value: {value}")


def _read_modes(text, source):
    try:
        document = json.loads(text, object_pairs_hook=_unique_object,
                              parse_constant=_invalid_constant)
        if (not isinstance(document, dict)
                or not isinstance(document.get("modes"), dict)
                or any(not name or not isinstance(mode, dict)
                       for name, mode in document["modes"].items())):
            raise ValueError("expected an object containing a modes object of named mode objects")
        return document
    except (ValueError, TypeError) as error:
        raise ValueError(f"{source}: {error}; repair the file before deploying") from error


def merge_staged_modes(staged_path: Path, existing_text: str) -> list[str]:
    """Packaged names update; all other existing mode values survive unchanged."""
    packaged = _read_modes(staged_path.read_text(), "packaged standup_modes.json")
    existing = _read_modes(existing_text, "robot standup_modes.json")
    custom_names = sorted(existing["modes"].keys() - packaged["modes"].keys())
    packaged["modes"] = {**existing["modes"], **packaged["modes"]}
    staged_path.write_text(json.dumps(packaged, indent=2, allow_nan=False) + "\n")
    return custom_names


if __name__ == "__main__":
    try:
        preserved = merge_staged_modes(Path(sys.argv[1]), sys.stdin.read())
    except (OSError, ValueError) as error:
        raise SystemExit(f"Cannot preserve stand-up modes: {error}")
    print(f">> preserved {len(preserved)} custom stand-up modes: {', '.join(preserved) or '(none)'}")
