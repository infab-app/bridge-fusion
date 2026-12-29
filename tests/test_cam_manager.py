"""Tests for bridge_lib/cam_manager.py against fake adsk modules.

These only prove our own control flow and payload shaping. Real Fusion API member
names and behaviors still need a manual check inside Fusion.
"""

import base64
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Bridge"))

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


class Coll:
    def __init__(self, items=None):
        self._items = list(items or [])

    @property
    def count(self):
        return len(self._items)

    def item(self, i):
        return self._items[i]

    def add(self, x):
        self._items.append(x)

    def __iter__(self):
        return iter(self._items)


class Val:
    def __init__(self, value):
        self.value = value


class Param:
    def __init__(self, name, value, expression=None):
        self.name = name
        self.value = Val(value)
        self.expression = expression if expression is not None else str(value)
        self.title = name


class Params(Coll):
    def __init__(self, mapping):
        super().__init__(
            [Param(k, *v) if isinstance(v, tuple) else Param(k, v) for k, v in mapping.items()]
        )

    def itemByName(self, name):
        for p in self._items:
            if p.name == name:
                return p
        return None

    def get(self, name):
        p = self.itemByName(name)
        return p.value.value if p else None


class Raises:
    def __get__(self, obj, owner):
        raise RuntimeError("not available in this version")


class Tool:
    def __init__(self, params, tool_json):
        self.parameters = Params(params)
        self._json = tool_json

    def toJson(self):
        return json.dumps(self._json)


class Op:
    def __init__(self, name, tool, valid=True, token=None):
        self.name = name
        self.strategy = "adaptive2d"
        self.tool = tool
        self.isSuppressed = False
        self.hasToolpath = valid
        self.isToolpathValid = valid
        self.entityToken = token or f"op-{name}"
        self.parameters = Params(
            {"tool_spindleSpeed": 8000, "tool_feedCutting": (16.6667, "1000 mm/min")}
        )
        self.parentSetup = None


class Machine:
    vendor = "Haas"
    model = "VF-2"
    description = "Haas VF-2"
    id = "m1"


class BrokenMachine:
    vendor = Raises()
    model = Raises()
    description = Raises()
    id = Raises()


class Setup:
    def __init__(self, name, ops, machine=None):
        self.name = name
        self.entityToken = f"setup-{name}"
        self.operationType = 0
        self.isSuppressed = False
        self.allOperations = Coll(ops)
        self.machine = machine
        for op in ops:
            op.parentSetup = self
        self.parameters = Params(
            {
                "job_programName": "'1001'",
                "job_programComment": "'OP10'",
                "job_workOffset": 1,
                "wcs_origin_mode": "'stockPoint'",
                "job_stockMode": "'fixedbox'",
                "job_stockFixedX": (10.16, "4 in"),
                "unrelated_param": 3,
            }
        )


class Future:
    def __init__(self, ops):
        self._ops = list(ops)
        self._polls = 0
        self.numberOfOperations = len(self._ops)

    @property
    def numberOfCompleted(self):
        return min(self._polls, self.numberOfOperations)

    @property
    def isGenerationCompleted(self):
        self._polls += 1
        if self._polls >= 2:
            for op in self._ops:
                op.hasToolpath = True
                op.isToolpathValid = True
            return True
        return False


class MachiningTime:
    machiningTime = 125.0
    totalFeedTime = 100.0
    totalRapidTime = 25.0
    totalFeedDistance = 250.0
    totalRapidDistance = 50.0
    toolChangeCount = 2


class NCProgram:
    def __init__(self, name, params, operations, post=None):
        self.name = name
        self.entityToken = f"nc-{name}"
        self.parameters = params
        self.operations = operations
        self.postConfiguration = post
        self.deleted = False
        self.posted_with = None

    def postProcess(self, options):
        folder = Path(self.parameters.get("nc_program_output_folder"))
        number = self.parameters.get("nc_program_name") or "0000"
        self.posted_with = self.postConfiguration
        (folder / f"{number}.nc").write_text("%\nO" + str(number) + "\n%")
        return True

    def deleteMe(self):
        self.deleted = True


class NCInput:
    def __init__(self):
        self.displayName = None
        self.operations = []
        self.parameters = Params(
            {
                "nc_program_filename": "",
                "nc_program_name": "",
                "nc_program_comment": "",
                "nc_program_openInEditor": True,
                "nc_program_output_folder": "",
            }
        )


class NCPrograms(Coll):
    def __init__(self, items=None):
        super().__init__(items)
        self.created = []

    def createInput(self):
        return NCInput()

    def add(self, nc_input):
        nc = NCProgram(nc_input.displayName, nc_input.parameters, nc_input.operations)
        self.created.append(nc)
        self._items.append(nc)
        return nc


class PostConfig:
    def __init__(self, description):
        self.description = description
        self.vendor = "Autodesk"
        self.capability = 1


class CAM:
    def __init__(self, setups, post_folder):
        self.setups = Coll(setups)
        self.ncPrograms = NCPrograms()
        self.genericPostFolder = str(post_folder)
        self.personalPostFolder = None
        self.unitsManager = types.SimpleNamespace(defaultLengthUnits="mm")
        self.generated = []
        self.post_inputs = []

    def getMachiningTime(self, target, feed_scale, rapid, tool_change):
        self.last_time_args = (feed_scale, rapid, tool_change)
        return MachiningTime()

    def generateToolpath(self, coll):
        self.generated.extend(coll)
        return Future(coll)

    def postProcess(self, setup, post_input):
        self.post_inputs.append(post_input)
        out = Path(post_input.outputFolder) / f"{post_input.programName}.nc"
        out.write_text("G0 X0")
        return True

    def generateSetupSheet(self, setup, fmt, folder, open_document):
        folder = Path(folder)
        (folder / "images").mkdir()
        (folder / "images" / "tool1.png").write_bytes(PNG_BYTES)
        (folder / "setup.css").write_text("h1 { background: url(images/tool1.png); }")
        (folder / f"{setup.name}.html").write_text(
            "<html><head><link rel='stylesheet' href='setup.css'></head><body>"
            f"<h1>{setup.name}</h1><img src='images/tool1.png'></body></html>"
        )
        return True


class PostProcessInput:
    @staticmethod
    def create(program_name, post_path, output_folder, units):
        obj = types.SimpleNamespace(
            programName=program_name,
            postConfiguration=post_path,
            outputFolder=output_folder,
            units=units,
        )
        return obj


def install_fake_adsk(state):
    adsk = types.ModuleType("adsk")
    core = types.ModuleType("adsk.core")
    cam = types.ModuleType("adsk.cam")
    fusion = types.ModuleType("adsk.fusion")
    adsk.core, adsk.cam, adsk.fusion = core, cam, fusion
    adsk.doEvents = lambda: None

    class Application:
        @staticmethod
        def get():
            return state["app"]

    core.Application = Application
    core.ObjectCollection = types.SimpleNamespace(create=lambda: Coll())
    core.URL = types.SimpleNamespace(create=lambda s: types.SimpleNamespace(toString=lambda: s))

    cam.CAM = types.SimpleNamespace(cast=lambda p: p if isinstance(p, CAM) else None)
    cam.Setup = types.SimpleNamespace(cast=lambda p: p if isinstance(p, Setup) else None)
    cam.OperationTypes = types.SimpleNamespace(MillingOperation=0, TurningOperation=1)
    cam.PostOutputUnitOptions = types.SimpleNamespace(
        DocumentUnitsOutput="doc", MillimetersOutput="mm", InchesOutput="in"
    )
    cam.PostProcessInput = PostProcessInput
    cam.SetupSheetFormats = types.SimpleNamespace(HTMLFormat="html")
    cam.NCProgramPostProcessOptions = types.SimpleNamespace(create=lambda: object())
    cam.LibraryLocations = types.SimpleNamespace(LocalLibraryLocation="local")

    class Library:
        def urlByLocation(self, loc):
            return types.SimpleNamespace(toString=lambda: f"{loc}://")

        def childAssetURLs(self, root):
            return [
                types.SimpleNamespace(toString=lambda: "local://my-haas.cps", leafName="my-haas")
            ]

        def childFolderURLs(self, root):
            return []

        def postConfigurationAtURL(self, url):
            return PostConfig("My Haas " + url.toString())

    cam.CAMManager = types.SimpleNamespace(
        get=lambda: types.SimpleNamespace(
            libraryManager=types.SimpleNamespace(postLibrary=Library())
        )
    )
    for name, module in (
        ("adsk", adsk),
        ("adsk.core", core),
        ("adsk.cam", cam),
        ("adsk.fusion", fusion),
    ):
        sys.modules[name] = module


STATE: dict = {}
install_fake_adsk(STATE)

from bridge_lib import cam_manager as cm  # noqa: E402
from bridge_lib.messages import BridgeError  # noqa: E402


class _Log:
    def info(self, *a):
        pass

    warning = error = info


cm.BridgeLogger = types.SimpleNamespace(instance=lambda: _Log())


class CamManagerCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.posts = self.root / "posts"
        self.posts.mkdir()
        (self.posts / "haas.cps").write_text("// post")
        self._old_dir = cm.config.CAM_TEMP_DIR
        cm.config.CAM_TEMP_DIR = self.root / "cam"

        tool = Tool(
            {"tool_number": 5, "tool_description": "1/2 EM", "tool_diameter": 1.27},
            {"type": "flat end mill", "holder": {"description": "CAT40 ER32"}},
        )
        self.op1 = Op("Adaptive1", tool)
        self.op2 = Op("Contour2", Tool({}, {"post-process": {"number": 9}}), valid=False)
        self.setup = Setup("Setup1", [self.op1, self.op2], machine=Machine())
        self.lathe = Setup("Lathe", [], machine=BrokenMachine())
        self.lathe.operationType = 1
        self.cam = CAM([self.setup, self.lathe], self.posts)

        class Products:
            def __init__(inner, cam):
                inner.cam = cam

            def itemByProductType(inner, t):
                return inner.cam if t == "CAMProductType" else None

        data_file = types.SimpleNamespace(
            id="urn:df",
            name="Bracket",
            versionNumber=7,
            latestVersionNumber=8,
            parentProject=types.SimpleNamespace(name="Demo Project"),
        )
        self.doc = types.SimpleNamespace(
            name="Bracket v7", isSaved=True, dataFile=data_file, products=Products(self.cam)
        )
        STATE["app"] = types.SimpleNamespace(activeDocument=self.doc)
        self.mgr = cm.CamManager()
        self.progress_events = []

    def tearDown(self):
        cm.config.CAM_TEMP_DIR = self._old_dir
        self._tmp.cleanup()

    def progress(self, payload):
        self.progress_events.append(payload)

    def test_read_shapes_payload(self):
        result = self.mgr.read({})
        json.dumps(result)
        self.assertEqual(result["document"]["versionNumber"], 7)
        self.assertEqual(result["document"]["projectName"], "Demo Project")
        s = result["setups"][0]
        self.assertEqual(s["name"], "Setup1")
        self.assertEqual(s["id"], "setup-Setup1")
        self.assertEqual(s["operationType"], "milling")
        self.assertEqual(s["programName"], "1001")
        self.assertEqual(s["programComment"], "OP10")
        self.assertEqual(s["wcs"]["workOffset"], 1)
        self.assertEqual(s["wcs"]["originMode"], "stockPoint")
        self.assertIsNone(s["wcs"]["orientationMode"])
        self.assertEqual(s["machine"]["name"], "Haas VF-2")
        self.assertEqual(s["stock"]["mode"], "fixedbox")
        self.assertEqual(s["stock"]["dimensions"]["fixedX"]["valueMm"], 101.6)
        self.assertEqual(s["machiningTime"]["totalSec"], 125.0)
        self.assertEqual(s["machiningTime"]["feedDistanceMm"], 2500.0)
        self.assertIn("job_workOffset", s["parameters"])
        self.assertNotIn("unrelated_param", s["parameters"])
        op = s["operations"][0]
        self.assertEqual(op["tool"]["number"], 5)
        self.assertEqual(op["tool"]["diameterMm"], 12.7)
        self.assertEqual(op["tool"]["type"], "flat end mill")
        self.assertEqual(op["tool"]["holderDescription"], "CAT40 ER32")
        self.assertEqual(op["spindleRpm"], 8000)
        self.assertEqual(op["cuttingFeed"]["expression"], "1000 mm/min")
        self.assertEqual(s["operations"][1]["tool"]["number"], 9)
        # rapid default 5000 mm/min -> cm/s
        self.assertAlmostEqual(self.cam.last_time_args[1], 5000 / 600)

    def test_read_survives_broken_members(self):
        result = self.mgr.read({})
        lathe = result["setups"][1]
        self.assertEqual(lathe["operationType"], "turning")
        self.assertIsNone(lathe["machine"]["name"])
        self.assertEqual(lathe["operations"], [])

    def test_no_cam(self):
        self.doc.products = types.SimpleNamespace(itemByProductType=lambda t: None)
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.read({})
        self.assertEqual(ctx.exception.code, "NO_CAM")

    def test_no_document(self):
        STATE["app"] = types.SimpleNamespace(activeDocument=None)
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.read({})
        self.assertEqual(ctx.exception.code, "NO_DOCUMENT")

    def test_list_posts(self):
        result = self.mgr.list_posts({})
        ids = [p["id"] for p in result["posts"]]
        self.assertIn(f"file:{self.posts / 'haas.cps'}", ids)
        self.assertIn("url:local://my-haas.cps", ids)

    def test_post_setup_with_file_post(self):
        self.mgr.begin()
        result = self.mgr.post(
            {
                "setups": ["Setup1"],
                "postId": f"file:{self.posts / 'haas.cps'}",
                "programNumber": "2001",
                "units": "mm",
            },
            self.progress,
        )
        self.mgr.end()
        self.assertEqual(self.cam.generated, [self.op2])
        self.assertEqual(len(result["files"]), 1)
        f = result["files"][0]
        self.assertEqual(f["fileName"], "2001.nc")
        self.assertEqual(f["programNumber"], "2001")
        self.assertEqual(f["programName"], "OP10")
        self.assertEqual(f["setupName"], "Setup1")
        self.assertEqual(f["sizeBytes"], 5)
        self.assertEqual(self.cam.post_inputs[0].units, "mm")
        self.assertIsNotNone(self.mgr.resolve_upload_path(f["localPath"]))
        self.assertIsNone(self.mgr.resolve_upload_path(str(self.posts / "haas.cps")))
        self.assertTrue(any(e["stage"] == "generating" for e in self.progress_events))
        self.assertEqual(result["warnings"], [])

    def test_post_rejects_post_outside_folders(self):
        outside = self.root / "evil.cps"
        outside.write_text("x")
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.post({"setups": ["Setup1"], "postId": f"file:{outside}"}, self.progress)
        self.assertEqual(ctx.exception.code, "POST_NOT_FOUND")

    def test_post_unknown_setup(self):
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.post(
                {"setups": ["Nope"], "postId": f"file:{self.posts / 'haas.cps'}"}, self.progress
            )
        self.assertEqual(ctx.exception.code, "SETUP_NOT_FOUND")

    def test_post_bad_program_number(self):
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.post(
                {
                    "setups": ["Setup1"],
                    "postId": f"file:{self.posts / 'haas.cps'}",
                    "programNumber": "../x",
                },
                self.progress,
            )
        self.assertEqual(ctx.exception.code, "INVALID_PROGRAM_NUMBER")

    def test_post_setup_with_library_post_uses_temp_program(self):
        result = self.mgr.post(
            {"setups": ["Setup1"], "postId": "url:local://my-haas.cps", "programNumber": "3001"},
            self.progress,
        )
        self.assertEqual(result["files"][0]["fileName"], "3001.nc")
        temp = self.cam.ncPrograms.created[0]
        self.assertTrue(temp.deleted)
        self.assertEqual(temp.posted_with.description, "My Haas local://my-haas.cps")

    def test_post_existing_nc_program_restores_params(self):
        params = Params(
            {
                "nc_program_name": "4001",
                "nc_program_comment": "MAIN",
                "nc_program_filename": "main",
                "nc_program_openInEditor": True,
                "nc_program_output_folder": "/Users/someone/nc",
            }
        )
        original_post = PostConfig("Fanuc")
        nc = NCProgram("Main", params, [self.setup], post=original_post)
        self.cam.ncPrograms._items.append(nc)

        listed = self.mgr.list_nc_programs({})["ncPrograms"][0]
        self.assertEqual(listed["programNumber"], "4001")
        self.assertEqual(listed["setupNames"], ["Setup1"])
        self.assertEqual(listed["post"]["description"], "Fanuc")

        result = self.mgr.post(
            {"ncProgramName": "Main", "programNumber": "4002", "postId": "url:local://my-haas.cps"},
            self.progress,
        )
        f = result["files"][0]
        self.assertEqual(f["fileName"], "4002.nc")
        self.assertEqual(f["ncProgramName"], "Main")
        self.assertEqual(f["programNumber"], "4002")
        self.assertEqual(f["setupName"], "Setup1")
        self.assertEqual(params.get("nc_program_output_folder"), "/Users/someone/nc")
        self.assertEqual(params.get("nc_program_name"), "4001")
        self.assertTrue(params.get("nc_program_openInEditor"))
        self.assertIs(nc.postConfiguration, original_post)
        self.assertEqual(nc.posted_with.description, "My Haas local://my-haas.cps")

    def test_nc_program_is_not_changed_when_its_output_folder_cannot_be_read(self):
        params = Params({"nc_program_output_folder": None, "nc_program_name": "1"})
        self.cam.ncPrograms._items.append(NCProgram("Main", params, [self.setup]))
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.post({"ncProgramName": "Main", "programNumber": "2"}, self.progress)
        self.assertEqual(ctx.exception.code, "POST_FAILED")
        self.assertIsNone(params.get("nc_program_output_folder"))
        self.assertEqual(params.get("nc_program_name"), "1")

    def test_nc_program_rejects_file_post(self):
        params = Params({"nc_program_output_folder": "/tmp/x", "nc_program_name": "1"})
        self.cam.ncPrograms._items.append(NCProgram("Main", params, [self.setup]))
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.post(
                {"ncProgramName": "Main", "postId": f"file:{self.posts / 'haas.cps'}"},
                self.progress,
            )
        self.assertEqual(ctx.exception.code, "POST_NOT_SUPPORTED")
        self.assertEqual(params.get("nc_program_output_folder"), "/tmp/x")

    def test_setup_sheet_single_file(self):
        result = self.mgr.setup_sheet({"setup": "Setup1"}, self.progress)
        f = result["file"]
        self.assertEqual(f["fileName"], "Bracket_v7_Setup1_setup_sheet.html")
        self.assertEqual(f["contentType"], "text/html")
        text = Path(f["localPath"]).read_text(encoding="utf-8")
        self.assertNotIn("images/tool1.png", text)
        self.assertNotIn("setup.css", text)
        self.assertEqual(text.count("data:image/png;base64,"), 2)
        self.assertEqual(f["missingResources"], [])
        self.assertIsNotNone(self.mgr.resolve_upload_path(f["localPath"]))

    def test_setup_sheet_needs_one_setup(self):
        with self.assertRaises(BridgeError):
            self.mgr.setup_sheet({"setups": ["Setup1", "Lathe"]}, self.progress)

    def test_busy_guard(self):
        self.mgr.begin()
        with self.assertRaises(BridgeError) as ctx:
            self.mgr.begin()
        self.assertEqual(ctx.exception.code, "BUSY")
        self.mgr.end()
        self.mgr.begin()
        self.mgr.end()


if __name__ == "__main__":
    unittest.main()
