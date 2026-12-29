"""Request ids and error replies for palette messages.

Nothing in this module imports adsk, so unit tests can run it outside Fusion.
"""

from typing import Any, Optional

MAX_REQUEST_IDS = 200


class BridgeError(Exception):
    """An expected failure that the web app shows to the user. It has a stable error code."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def error_payload(
    request_id: Optional[str], code: str, message: str, details: Optional[dict] = None
) -> dict:
    """Returns the payload of an `<action>-error` reply."""
    payload = {"requestId": request_id, "error": message, "code": code}
    if details:
        payload["details"] = details
    return payload


def clean_request_id(value: Any) -> Optional[str]:
    """Returns a request id as a string of 100 characters or less. Else returns None."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)[:100]
    return text or None


def request_id_of(data: Any) -> Optional[str]:
    """Returns the request id of a palette message, or None."""
    if isinstance(data, dict):
        return clean_request_id(data.get("requestId"))
    return None


def clean_request_ids(raw: Any) -> list[str]:
    """Returns the request ids of a `get-replies` or `ack-replies` message.

    The ids stay in their order. Duplicates are removed.
    """
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for value in raw:
        rid = clean_request_id(value)
        if rid and rid not in ids:
            ids.append(rid)
        if len(ids) >= MAX_REQUEST_IDS:
            break
    return ids
