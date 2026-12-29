"""Fake Fusion objects for the palette and context tests.

`ensure_fake_adsk` adds the adsk members these tests need. When another test
module already put a fake adsk in sys.modules, it keeps that module and only
adds what is missing, so both test modules share one adsk.
"""

import json
import sys
import types


def ensure_fake_adsk():
    adsk = sys.modules.get("adsk")
    if adsk is None:
        adsk = types.ModuleType("adsk")
        sys.modules["adsk"] = adsk
    for sub in ("core", "cam", "fusion"):
        name = f"adsk.{sub}"
        module = sys.modules.get(name)
        if module is None:
            module = types.ModuleType(name)
            sys.modules[name] = module
        if not hasattr(adsk, sub):
            setattr(adsk, sub, module)
    if not hasattr(adsk, "doEvents"):
        adsk.doEvents = lambda: None
    core = sys.modules["adsk.core"]
    for cls_name in (
        "HTMLEventHandler",
        "UserInterfaceGeneralEventHandler",
        "CustomEventHandler",
        "DocumentEventHandler",
    ):
        if not hasattr(core, cls_name):
            setattr(core, cls_name, type(cls_name, (object,), {}))
    if not hasattr(core, "Application"):
        core.Application = type("Application", (object,), {"get": staticmethod(lambda: None)})
    if not hasattr(core, "HTMLEventArgs"):
        core.HTMLEventArgs = object
    if not hasattr(core, "Palette"):
        core.Palette = object
    return adsk


class Attribute:
    def __init__(self, owner, group, name, value):
        self._owner = owner
        self.groupName = group
        self.name = name
        self.value = value

    def deleteMe(self):
        self._owner.items.pop((self.groupName, self.name), None)
        return True


class Attributes:
    def __init__(self):
        self.items = {}

    def itemByName(self, group, name):
        return self.items.get((group, name))

    def add(self, group, name, value):
        attr = Attribute(self, group, name, value)
        self.items[(group, name)] = attr
        return attr


class Document:
    def __init__(self, key, name, saved=True, modified=False, data_file_id="urn:df"):
        self.creationId = key
        self.name = name
        self.isSaved = saved
        self.isModified = modified
        self.attributes = Attributes()
        self.dataFile = (
            types.SimpleNamespace(
                id=data_file_id,
                name=name.split(" v")[0],
                versionNumber=7,
                latestVersionNumber=8,
                parentProject=types.SimpleNamespace(name="Demo Project"),
            )
            if saved
            else None
        )


class Documents:
    def __init__(self, docs):
        self._docs = list(docs)

    @property
    def count(self):
        return len(self._docs)

    def item(self, i):
        return self._docs[i]


class Palette:
    def __init__(self):
        self.isVisible = True
        self.sent = []

    def sendInfoToHTML(self, action, data):
        self.sent.append((action, json.loads(data)))
        return ""

    def events(self, name):
        return [payload for action, payload in self.sent if action == name]


class ImportManager:
    def __init__(self, app):
        self._app = app
        self.fail = False
        self.imported = []

    def _options(self, path):
        return {"path": path}

    createFusionArchiveImportOptions = _options
    createSTEPImportOptions = _options
    createIGESImportOptions = _options
    createSTLImportOptions = _options
    createSATImportOptions = _options
    createSMTImportOptions = _options

    def importToNewDocument(self, options):
        if self.fail:
            raise RuntimeError("import failed")
        self.imported.append(options["path"])
        doc = Document("new-doc-key", "Untitled", saved=False)
        self._app.activeDocument = doc
        return doc


class App:
    def __init__(self, doc=None, theme=1, others=()):
        self.palette = Palette()
        self.message_boxes = []
        self.activeDocument = doc
        self.documents = Documents([d for d in (doc, *others) if d is not None])
        self.preferences = types.SimpleNamespace(
            generalPreferences=types.SimpleNamespace(activeUserInterfaceTheme=theme)
        )
        self.importManager = ImportManager(self)
        palette = self.palette
        self.userInterface = types.SimpleNamespace(
            palettes=types.SimpleNamespace(itemById=lambda _id: palette),
            messageBox=lambda *a, **k: self.message_boxes.append(a),
        )


class HtmlArgs:
    def __init__(self, action, data):
        self.action = action
        self.data = json.dumps(data)


class Log:
    def info(self, *a):
        pass

    warning = error = info
