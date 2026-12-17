from typing import Any


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous JSON before duplicate fields overwrite each other."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj
