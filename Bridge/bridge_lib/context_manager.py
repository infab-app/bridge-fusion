"""The Fusion document context that the add-in sends to the web app (`bridge-context`).

The add-in owns document identity. `document.key` is `Document.creationId`: it
stays the same for the life of the document and exists before the first save.
`document.link` is the Infab link in the document attribute `infab`/`link`.

The functions read Fusion objects through guarded calls, so they work with the
fake objects of the unit tests. Only `ContextEvents` needs adsk.
"""

import json
from typing import Any, Callable, Optional

import bridge_config as config

from bridge_lib.messages import BridgeError

LINK_GROUP = "infab"
LINK_NAME = "link"
CONTEXT_REASONS = ("requested", "activated", "saved", "closed", "shown")

# adsk.core.UserInterfaceThemes: LightGrayUserInterfaceTheme = 1, DarkBlueUserInterfaceTheme = 2.
# DeviceUserInterfaceTheme (4) follows the operating system. The add-in cannot read
# that value, so it sends null and the web app uses its own color scheme.
_THEME_BY_VALUE = {1: "light", 2: "dark"}


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def theme_name(value: Any) -> Optional[str]:
    """Maps Fusion's `activeUserInterfaceTheme` to "light", "dark" or None."""
    if isinstance(value, bool):
        return None
    try:
        return _THEME_BY_VALUE.get(int(value))
    except (TypeError, ValueError):
        return None


def read_theme(app) -> Optional[str]:
    value = _safe(lambda: app.preferences.generalPreferences.activeUserInterfaceTheme)
    return theme_name(value)


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def parse_link(raw: Any) -> Optional[dict]:
    """Returns a valid Infab link from JSON text or a dict. Else returns None.

    Shape: `{ tenantId, partDefinitionId, lineItemId | null, documentRevisionId | null }`.
    """
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    if not isinstance(data, dict):
        return None
    tenant_id = _positive_int(data.get("tenantId"))
    part_id = _positive_int(data.get("partDefinitionId"))
    if tenant_id is None or part_id is None:
        return None
    line_raw = data.get("lineItemId")
    revision_raw = data.get("documentRevisionId")
    line_id = _positive_int(line_raw)
    revision_id = _positive_int(revision_raw)
    if line_raw is not None and line_id is None:
        return None
    if revision_raw is not None and revision_id is None:
        return None
    return {
        "tenantId": tenant_id,
        "partDefinitionId": part_id,
        "lineItemId": line_id,
        "documentRevisionId": revision_id,
    }


def read_link(doc) -> Optional[dict]:
    attrs = _safe(lambda: doc.attributes)
    attr = _safe(lambda: attrs.itemByName(LINK_GROUP, LINK_NAME)) if attrs else None
    if not attr:
        return None
    return parse_link(_safe(lambda: attr.value))


def write_link(doc, link: Optional[dict]):
    """Writes the link attribute, or deletes it when `link` is None. Raises on failure."""
    attrs = doc.attributes
    if link is None:
        attr = attrs.itemByName(LINK_GROUP, LINK_NAME)
        if attr:
            attr.deleteMe()
        return
    attrs.add(LINK_GROUP, LINK_NAME, json.dumps(link, separators=(",", ":")))


def document_key(doc) -> Optional[str]:
    if not doc:
        return None
    key = _safe(lambda: doc.creationId)
    return key if isinstance(key, str) and key else None


def document_info(doc) -> Optional[dict]:
    """Returns the `document` object of `bridge-context` and of every action reply."""
    if not doc:
        return None
    data_file = _safe(lambda: doc.dataFile)
    project = _safe(lambda: data_file.parentProject) if data_file else None
    return {
        "key": document_key(doc),
        "name": _safe(lambda: doc.name),
        "isSaved": _safe(lambda: doc.isSaved),
        "isModified": _safe(lambda: doc.isModified),
        "dataFileId": _safe(lambda: data_file.id) if data_file else None,
        "dataFileName": _safe(lambda: data_file.name) if data_file else None,
        "versionNumber": _safe(lambda: data_file.versionNumber) if data_file else None,
        "latestVersionNumber": (
            _safe(lambda: data_file.latestVersionNumber) if data_file else None
        ),
        "projectName": _safe(lambda: project.name) if project else None,
        "link": read_link(doc),
    }


def active_document(app):
    doc = _safe(lambda: app.activeDocument)
    return doc or None


def find_document(app, key: str):
    """Returns the open document with this key, or None."""
    docs = _safe(lambda: app.documents)
    count = _safe(lambda: docs.count, 0) or 0
    for i in range(count):
        doc = _safe(lambda i=i: docs.item(i))
        if doc is not None and document_key(doc) == key:
            return doc
    return None


def expected_document_key(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    key = data.get("expectedDocumentKey")
    return key if isinstance(key, str) and key else None


def check_expected_document(app, data: Any):
    """Raises DOCUMENT_CHANGED when the request names a document that is not active.

    Requests without `expectedDocumentKey` pass.
    """
    expected = expected_document_key(data)
    if expected is None:
        return
    doc = active_document(app)
    if document_key(doc) == expected:
        return
    other = find_document(app, expected)
    details = {
        "expectedDocumentKey": expected,
        "expectedDocument": (
            {"key": expected, "name": _safe(lambda: other.name)} if other is not None else None
        ),
        "activeDocument": (
            {"key": document_key(doc), "name": _safe(lambda: doc.name)} if doc else None
        ),
    }
    raise BridgeError(
        "DOCUMENT_CHANGED",
        "Fusion shows a different document. Open the document you started with, then try again.",
        details,
    )


def build_context(
    reason: str,
    request_id: Optional[str],
    doc,
    theme: Optional[str],
    busy: Optional[dict],
    add_in_version: str,
) -> dict:
    return {
        "requestId": request_id,
        "reason": reason if reason in CONTEXT_REASONS else "requested",
        "protocol": config.PROTOCOL,
        "addInVersion": add_in_version,
        "theme": theme,
        "busy": busy,
        "document": document_info(doc),
    }


class ContextEvents:
    """Calls `on_change(reason)` on Fusion document activate, save and close."""

    def __init__(self, on_change: Callable[[str], None]):
        self._on_change = on_change
        self._bindings: list = []

    def install(self, app):
        import adsk.core

        on_change = self._on_change

        def make_handler(reason: str):
            class _DocumentHandler(adsk.core.DocumentEventHandler):
                def __init__(self):
                    super().__init__()

                def notify(self, args):
                    try:
                        on_change(reason)
                    except Exception:
                        pass

            return _DocumentHandler()

        for event_name, reason in (
            ("documentActivated", "activated"),
            ("documentSaved", "saved"),
            ("documentClosed", "closed"),
        ):
            event = _safe(lambda event_name=event_name: getattr(app, event_name))
            if event is None:
                continue
            handler = make_handler(reason)
            if _safe(lambda event=event, handler=handler: event.add(handler), False) is not False:
                self._bindings.append((event, handler))

    def uninstall(self):
        for event, handler in self._bindings:
            _safe(lambda event=event, handler=handler: event.remove(handler))
        self._bindings.clear()
