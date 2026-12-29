"""Reads CAM data, posts NC programs and builds setup sheets for the Bridge palette.

Each Fusion API read is in a guarded call. CAM parameter names and API members change
between Fusion versions. When a read fails, the value is None and no exception occurs.
"""

import shutil
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import adsk.cam
import adsk.core
import bridge_config as config

from bridge_lib.bridge_logger import BridgeLogger
from bridge_lib.cam_helpers import (
    cm_to_mm,
    first_non_null,
    inline_html_file,
    list_files,
    list_post_files,
    make_post_id,
    normalize_setup_selectors,
    normalize_units,
    parse_post_id,
    parse_tool_json,
    pick_setup_sheet_html,
    prune_old_dirs,
    resolve_post_file,
    resolve_registered_path,
    safe_name,
    to_jsonable,
    tool_length_to_mm,
    validate_program_number,
)
from bridge_lib.context_manager import document_info
from bridge_lib.messages import BridgeError
from bridge_lib.path_validation import secure_mkdir

DEFAULT_FEED_SCALE = 100.0
DEFAULT_RAPID_MM_PER_MIN = 5000.0
DEFAULT_TOOL_CHANGE_SEC = 15.0

# The add-in copies setup parameters with these name prefixes into `parameters`.
# The web app can then find a value when a named lookup fails on this Fusion version.
_SETUP_PARAM_PREFIXES = ("job_", "wcs_", "stock")
_MAX_DUMPED_PARAMS = 150

_STOCK_DIMENSION_PARAMS = {
    "fixedX": "job_stockFixedX",
    "fixedY": "job_stockFixedY",
    "fixedZ": "job_stockFixedZ",
    "offsetSides": "job_stockOffsetSides",
    "offsetTop": "job_stockOffsetTop",
    "offsetBottom": "job_stockOffsetBottom",
    "diameter": "job_stockDiameter",
    "length": "job_stockLength",
}

ProgressFn = Callable[[dict], None]


def _log():
    return BridgeLogger.instance()


def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def _param(params, name: str):
    if params is None:
        return None
    try:
        return params.itemByName(name)
    except Exception:
        return None


def _param_value(params, *names: str) -> Any:
    """Returns the value of the first parameter that exists. Lengths are in cm."""
    for name in names:
        p = _param(params, name)
        if p is None:
            continue
        value = _safe(lambda p=p: to_jsonable(p.value.value))
        if value is not None:
            return value
    return None


def _param_expression(params, *names: str) -> Optional[str]:
    for name in names:
        p = _param(params, name)
        if p is None:
            continue
        expr = _safe(lambda p=p: p.expression)
        if isinstance(expr, str) and expr != "":
            return expr
    return None


def _strip_quotes(value: Any) -> Any:
    if isinstance(value, str) and len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def _dump_params(params, prefixes: tuple) -> dict:
    out: dict = {}
    count = _safe(lambda: params.count, 0) or 0
    for i in range(count):
        if len(out) >= _MAX_DUMPED_PARAMS:
            break
        p = _safe(lambda i=i: params.item(i))
        if p is None:
            continue
        name = _safe(lambda p=p: p.name)
        if not isinstance(name, str) or not name.lower().startswith(prefixes):
            continue
        out[name] = {
            "value": _safe(lambda p=p: to_jsonable(p.value.value)),
            "expression": _safe(lambda p=p: p.expression),
            "title": _safe(lambda p=p: p.title),
        }
    return out


def _entity_id(obj) -> Optional[str]:
    token = _safe(lambda: obj.entityToken)
    return token if isinstance(token, str) and token else None


def _iter_collection(coll):
    count = _safe(lambda: coll.count, 0) or 0
    for i in range(count):
        item = _safe(lambda i=i: coll.item(i))
        if item is not None:
            yield item


def _operation_type_name(setup) -> Optional[str]:
    value = _safe(lambda: setup.operationType)
    if value is None:
        return None
    names = {
        "MillingOperation": "milling",
        "TurningOperation": "turning",
        "JetOperation": "jet",
        "AdditiveOperation": "additive",
    }
    for attr, label in names.items():
        enum_value = _safe(lambda attr=attr: getattr(adsk.cam.OperationTypes, attr))
        if enum_value is not None and enum_value == value:
            return label
    return str(value)


class CamManager:
    _instance: Optional["CamManager"] = None

    def __init__(self):
        self._produced: dict[str, dict] = {}
        self._busy = False
        self._warnings: list[dict] = []
        # The setup or NC program that the running action works on, for error details.
        self._current: dict = {}

    @classmethod
    def instance(cls) -> "CamManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def begin(self):
        if self._busy:
            raise BridgeError(
                "BUSY", "Bridge is already running a CAM task. Try again when it ends."
            )
        self._busy = True
        self._warnings = []
        self._current = {}

    def end(self):
        self._busy = False

    def error_details(self, error: BridgeError) -> Optional[dict]:
        """Returns the error details.

        Adds the current setup or NC program name when the details have neither.
        """
        details = dict(error.details or {})
        if "setupName" not in details and "ncProgramName" not in details:
            details.update(self._current)
        return details or None

    def _new_work_dir(self, kind: str) -> Path:
        secure_mkdir(config.CAM_TEMP_DIR)
        _safe(lambda: prune_old_dirs(config.CAM_TEMP_DIR, config.TEMP_MAX_AGE))
        work = config.CAM_TEMP_DIR / f"{kind}_{uuid.uuid4().hex[:12]}"
        secure_mkdir(work)
        return work

    def _register(self, path: Path, meta: dict):
        self._produced[str(path.resolve())] = meta

    def resolve_upload_path(self, local_path: Any) -> Optional[Path]:
        return resolve_registered_path(
            local_path, config.CAM_TEMP_DIR, lambda p: str(Path(p).resolve()) in self._produced
        )

    def forget(self, path: Path):
        self._produced.pop(str(path.resolve()), None)

    @staticmethod
    def _document():
        app = adsk.core.Application.get()
        doc = _safe(lambda: app.activeDocument)
        if not doc:
            raise BridgeError("NO_DOCUMENT", "No active document in Fusion")
        return doc

    def _cam(self):
        doc = self._document()
        product = _safe(lambda: doc.products.itemByProductType("CAMProductType"))
        cam = _safe(lambda: adsk.cam.CAM.cast(product)) if product else None
        if not cam:
            raise BridgeError(
                "NO_CAM",
                "The active document has no Manufacture data. Open the Manufacture "
                "workspace and create a setup first.",
            )
        return doc, cam

    @staticmethod
    def _document_info(doc) -> dict:
        # Same shape as the `document` of `bridge-context` (key, isModified and link included).
        return document_info(doc) or {}

    def _setups(self, cam) -> list:
        return list(_iter_collection(_safe(lambda: cam.setups)))

    def _find_setup(self, cam, selector: dict):
        sid = selector.get("id")
        name = selector.get("name")
        for setup in self._setups(cam):
            if sid and _entity_id(setup) == sid:
                return setup
        for setup in self._setups(cam):
            if name and _safe(lambda s=setup: s.name) == name:
                return setup
        label = name or sid
        raise BridgeError(
            "SETUP_NOT_FOUND",
            f"Setup '{label}' was not found in this document",
            {"setupName": label},
        )

    @staticmethod
    def _setup_operations(setup) -> list:
        ops = _safe(lambda: setup.allOperations)
        if ops is None:
            ops = _safe(lambda: setup.operations)
        return list(_iter_collection(ops))

    @staticmethod
    def _time_options(data: dict) -> tuple[float, float, float]:
        def num(key, default):
            v = data.get(key)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default

        feed_scale = num("feedScalePercent", DEFAULT_FEED_SCALE)
        rapid_mm_min = num("rapidFeedMmPerMin", DEFAULT_RAPID_MM_PER_MIN)
        tool_change = num("toolChangeTimeSec", DEFAULT_TOOL_CHANGE_SEC)
        # getMachiningTime takes the rapid feed in database units (cm per second).
        rapid_cm_s = rapid_mm_min / 10.0 / 60.0
        return feed_scale, rapid_cm_s, tool_change

    @staticmethod
    def _machining_time(cam, target, time_opts) -> Optional[dict]:
        feed_scale, rapid_cm_s, tool_change = time_opts
        mt = _safe(lambda: cam.getMachiningTime(target, feed_scale, rapid_cm_s, tool_change))
        if mt is None:
            return None
        feed_dist = _safe(lambda: to_jsonable(mt.totalFeedDistance))
        rapid_dist = _safe(lambda: to_jsonable(mt.totalRapidDistance))
        return {
            "totalSec": _safe(lambda: to_jsonable(mt.machiningTime)),
            "feedSec": _safe(lambda: to_jsonable(mt.totalFeedTime)),
            "rapidSec": _safe(lambda: to_jsonable(mt.totalRapidTime)),
            "feedDistanceMm": cm_to_mm(feed_dist),
            "rapidDistanceMm": cm_to_mm(rapid_dist),
            "toolChangeCount": _safe(lambda: to_jsonable(mt.toolChangeCount)),
        }

    @staticmethod
    def _machine_info(setup) -> Optional[dict]:
        machine = _safe(lambda: setup.machine)
        if not machine:
            return None
        vendor = _safe(lambda: machine.vendor)
        model = _safe(lambda: machine.model)
        description = _safe(lambda: machine.description)
        joined = " ".join(str(x) for x in (vendor, model) if x) or None
        return {
            "name": first_non_null(description, joined),
            "vendor": vendor,
            "model": model,
            "description": description,
            "id": _safe(lambda: machine.id),
        }

    @staticmethod
    def _stock_info(params) -> dict:
        dims = {}
        for key, pname in _STOCK_DIMENSION_PARAMS.items():
            value = _param_value(params, pname)
            if value is None:
                continue
            dims[key] = {
                "valueMm": cm_to_mm(value),
                "expression": _param_expression(params, pname),
            }
        return {
            "mode": _strip_quotes(_param_value(params, "job_stockMode")),
            "offsetMode": _strip_quotes(_param_value(params, "job_stockOffsetMode")),
            "dimensions": dims,
        }

    def _tool_info(self, op) -> dict:
        tool = _safe(lambda: op.tool)
        tool_params = _safe(lambda: tool.parameters) if tool else None
        op_params = _safe(lambda: op.parameters)
        tj = parse_tool_json(_safe(lambda: tool.toJson()) if tool else None)

        def read(*names):
            return first_non_null(
                _param_value(tool_params, *names), _param_value(op_params, *names)
            )

        diameter_cm = read("tool_diameter")
        diameter_mm = cm_to_mm(diameter_cm)
        if diameter_mm is None:
            diameter_mm = tool_length_to_mm(tj["diameter"], tj["unit"])
        return {
            "number": first_non_null(read("tool_number"), tj["number"]),
            "description": first_non_null(read("tool_description"), tj["description"]),
            "type": first_non_null(_strip_quotes(read("tool_type")), tj["type"]),
            "diameterMm": diameter_mm,
            "diameterExpression": first_non_null(
                _param_expression(tool_params, "tool_diameter"),
                _param_expression(op_params, "tool_diameter"),
            ),
            "fluteCount": first_non_null(read("tool_numberOfFlutes"), tj["fluteCount"]),
            "comment": first_non_null(read("tool_comment"), tj["comment"]),
            "vendor": first_non_null(read("tool_vendor"), tj["vendor"]),
            "productId": first_non_null(read("tool_productId"), tj["productId"]),
            "holderDescription": first_non_null(
                read("holder_description"), tj["holderDescription"]
            ),
        }

    def _operation_info(self, cam, op, time_opts) -> dict:
        params = _safe(lambda: op.parameters)
        parent = _safe(lambda: op.parentSetup)
        return {
            "id": _entity_id(op),
            "name": _safe(lambda: op.name),
            "strategy": _safe(lambda: op.strategy),
            "setupName": _safe(lambda: parent.name) if parent else None,
            "isSuppressed": _safe(lambda: op.isSuppressed),
            "hasToolpath": _safe(lambda: op.hasToolpath),
            "isToolpathValid": _safe(lambda: op.isToolpathValid),
            "comment": _strip_quotes(_param_value(params, "comment")),
            "tool": self._tool_info(op),
            "spindleRpm": _param_value(params, "tool_spindleSpeed"),
            "cuttingFeed": {
                "value": _param_value(params, "tool_feedCutting"),
                "expression": _param_expression(params, "tool_feedCutting"),
            },
            "machiningTime": self._machining_time(cam, op, time_opts),
        }

    def _setup_info(self, cam, setup, time_opts) -> dict:
        params = _safe(lambda: setup.parameters)
        ops = self._setup_operations(setup)
        return {
            "id": _entity_id(setup),
            "name": _safe(lambda: setup.name),
            "operationType": _operation_type_name(setup),
            "isSuppressed": _safe(lambda: setup.isSuppressed),
            "programName": _strip_quotes(_param_value(params, "job_programName")),
            "programComment": _strip_quotes(_param_value(params, "job_programComment")),
            "wcs": {
                "workOffset": _param_value(params, "job_workOffset", "wcs_offset"),
                "originMode": _strip_quotes(_param_value(params, "wcs_origin_mode")),
                "orientationMode": _strip_quotes(_param_value(params, "wcs_orientation_mode")),
                "originBoxPoint": _strip_quotes(_param_value(params, "wcs_origin_boxPoint")),
            },
            "machine": self._machine_info(setup),
            "stock": self._stock_info(params),
            "machiningTime": self._machining_time(cam, setup, time_opts),
            "operations": [self._operation_info(cam, op, time_opts) for op in ops],
            "parameters": _dump_params(params, _SETUP_PARAM_PREFIXES) if params else {},
        }

    def read(self, data: dict) -> dict:
        doc, cam = self._cam()
        time_opts = self._time_options(data)
        setups = []
        for setup in self._setups(cam):
            try:
                setups.append(self._setup_info(cam, setup, time_opts))
            except Exception:
                _log().error("CAM_READ_SETUP_FAILED", traceback.format_exc())
                setups.append({"id": _entity_id(setup), "name": _safe(lambda s=setup: s.name)})
        feed_scale, rapid_cm_s, tool_change = time_opts
        return {
            "document": self._document_info(doc),
            "units": _safe(lambda: cam.unitsManager.defaultLengthUnits),
            "machiningTimeAssumptions": {
                "feedScalePercent": feed_scale,
                "rapidFeedMmPerMin": round(rapid_cm_s * 600.0, 3),
                "toolChangeTimeSec": tool_change,
            },
            "setups": setups,
            "ncPrograms": self._nc_program_list(cam),
        }

    def _nc_programs(self, cam) -> list:
        return list(_iter_collection(_safe(lambda: cam.ncPrograms)))

    def _nc_program_info(self, nc) -> dict:
        params = _safe(lambda: nc.parameters)
        post = _safe(lambda: nc.postConfiguration)
        ops = _safe(lambda: list(nc.operations)) or []
        setup_names: list[str] = []
        op_names: list[str] = []
        for op in ops:
            setup_obj = _safe(lambda op=op: adsk.cam.Setup.cast(op))
            if setup_obj:
                name = _safe(lambda: setup_obj.name)
            else:
                op_names.append(_safe(lambda op=op: op.name))
                parent = _safe(lambda op=op: op.parentSetup)
                name = _safe(lambda: parent.name) if parent else None
            if name and name not in setup_names:
                setup_names.append(name)
        return {
            "id": _entity_id(nc),
            "name": _safe(lambda: nc.name),
            "programNumber": _strip_quotes(_param_value(params, "nc_program_name")),
            "programComment": _strip_quotes(_param_value(params, "nc_program_comment")),
            "fileName": _strip_quotes(_param_value(params, "nc_program_filename")),
            "post": (
                {
                    "description": _safe(lambda: post.description),
                    "vendor": _safe(lambda: post.vendor),
                }
                if post
                else None
            ),
            "setupNames": setup_names,
            "operationNames": [n for n in op_names if n],
        }

    def _nc_program_list(self, cam) -> list:
        result = []
        for nc in self._nc_programs(cam):
            try:
                result.append(self._nc_program_info(nc))
            except Exception:
                _log().error("CAM_NC_PROGRAM_READ_FAILED", traceback.format_exc())
        return result

    def list_nc_programs(self, data: dict) -> dict:
        _doc, cam = self._cam()
        return {"ncPrograms": self._nc_program_list(cam)}

    def _find_nc_program(self, cam, selector: dict):
        nid = selector.get("ncProgramId")
        name = selector.get("ncProgramName")
        for nc in self._nc_programs(cam):
            if nid and _entity_id(nc) == nid:
                return nc
        for nc in self._nc_programs(cam):
            if name and _safe(lambda n=nc: n.name) == name:
                return nc
        raise BridgeError(
            "NC_PROGRAM_NOT_FOUND",
            f"NC program '{name or nid}' was not found",
            {"ncProgramName": name or nid},
        )

    @staticmethod
    def _post_library():
        manager = _safe(lambda: adsk.cam.CAMManager.get())
        lib_manager = _safe(lambda: manager.libraryManager) if manager else None
        return _safe(lambda: lib_manager.postLibrary) if lib_manager else None

    def _library_posts(self) -> list:
        library = self._post_library()
        if not library:
            return []
        locations = [
            ("LocalLibraryLocation", "localLibrary", True),
            ("CloudLibraryLocation", "cloudLibrary", True),
            ("Fusion360LibraryLocation", "fusionLibrary", False),
        ]
        results = []
        for attr, source, with_details in locations:
            location = _safe(lambda attr=attr: getattr(adsk.cam.LibraryLocations, attr))
            if location is None:
                continue
            for url in self._library_post_urls(library, location):
                entry = self._library_post_entry(library, url, source, with_details)
                if entry:
                    results.append(entry)
        return results

    @staticmethod
    def _library_post_urls(library, location) -> list:
        """Returns the post URLs at a library location and in its first level of folders."""
        root = _safe(lambda: library.urlByLocation(location))
        if not root:
            return []
        urls = list(_safe(lambda: library.childAssetURLs(root)) or [])
        for folder in _safe(lambda: library.childFolderURLs(root)) or []:
            urls.extend(_safe(lambda f=folder: library.childAssetURLs(f)) or [])
        return urls

    @staticmethod
    def _library_post_entry(library, url, source: str, with_details: bool) -> Optional[dict]:
        url_str = _safe(lambda: url.toString())
        if not url_str:
            return None
        entry = {
            "id": make_post_id("url", url_str),
            "source": source,
            "name": _safe(lambda: url.leafName) or url_str.rsplit("/", 1)[-1],
            "description": None,
            "vendor": None,
            "capability": None,
            "path": None,
            "url": url_str,
        }
        pc = _safe(lambda: library.postConfigurationAtURL(url)) if with_details else None
        if pc:
            entry["description"] = _safe(lambda: pc.description)
            entry["vendor"] = _safe(lambda: pc.vendor)
            entry["capability"] = _safe(lambda: str(pc.capability))
            if entry["description"]:
                entry["name"] = entry["description"]
        return entry

    def list_posts(self, data: dict) -> dict:
        _doc, cam = self._cam()
        generic = _safe(lambda: cam.genericPostFolder)
        personal = _safe(lambda: cam.personalPostFolder)
        posts = []
        posts.extend(list_post_files(personal, "personalFolder"))
        posts.extend(list_post_files(generic, "genericFolder"))
        if data.get("includeLibrary", True):
            try:
                posts.extend(self._library_posts())
            except Exception:
                _log().warning("CAM_POST_LIBRARY_FAILED", traceback.format_exc())
        return {
            "genericPostFolder": generic,
            "personalPostFolder": personal,
            "posts": posts,
            "ncPrograms": self._nc_program_list(cam),
        }

    def _resolve_post(self, cam, post_id: Any):
        """Returns ("file", Path) or ("url", PostConfiguration)."""
        kind, value = parse_post_id(post_id)
        if kind == "file":
            folders = [
                _safe(lambda: cam.genericPostFolder),
                _safe(lambda: cam.personalPostFolder),
            ]
            path = resolve_post_file(value, folders)
            if path is None:
                raise BridgeError(
                    "POST_NOT_FOUND",
                    "Post processor file not found in the Fusion post folders",
                    {"postId": post_id},
                )
            return "file", path
        library = self._post_library()
        url = _safe(lambda: adsk.core.URL.create(value))
        pc = _safe(lambda: library.postConfigurationAtURL(url)) if library and url else None
        if not pc:
            raise BridgeError("POST_NOT_FOUND", "Post processor not found in the library")
        return "url", pc

    def _ensure_toolpaths(self, cam, ops: list, timeout: float, progress: ProgressFn, label: str):
        stale = adsk.core.ObjectCollection.create()
        for op in ops:
            if _safe(lambda op=op: op.isSuppressed):
                continue
            has = _safe(lambda op=op: op.hasToolpath)
            valid = _safe(lambda op=op: op.isToolpathValid)
            if not has or not valid:
                stale.add(op)
        if stale.count == 0:
            return
        _log().info("CAM_GENERATE", f"{label}: generating {stale.count} toolpath(s)")
        progress({"stage": "generating", "setupName": label, "completed": 0, "total": stale.count})
        try:
            future = cam.generateToolpath(stale)
        except Exception:
            raise BridgeError(
                "TOOLPATH_FAILED", f"Fusion could not start toolpath generation for {label}"
            ) from None
        start = time.time()
        last_report = -1
        while not _safe(lambda: future.isGenerationCompleted, True):
            if time.time() - start > timeout:
                raise BridgeError(
                    "TOOLPATH_TIMEOUT",
                    f"Toolpath generation for {label} took longer than {int(timeout)} s",
                )
            adsk.doEvents()
            time.sleep(0.05)
            done = _safe(lambda: future.numberOfCompleted, 0) or 0
            if done != last_report:
                last_report = done
                progress(
                    {
                        "stage": "generating",
                        "setupName": label,
                        "completed": done,
                        "total": _safe(lambda: future.numberOfOperations, stale.count),
                    }
                )
        invalid = sorted(
            {
                name
                for op in ops
                if not _safe(lambda op=op: op.isSuppressed)
                and _safe(lambda op=op: op.isToolpathValid) is False
                for name in [_safe(lambda op=op: op.name)]
                if name
            }
        )
        if invalid:
            # Not fatal: ops such as manual NC have no toolpath. The post reports real failures.
            self._warnings.append(
                {
                    "code": "TOOLPATH_INVALID",
                    "message": f"Toolpaths in {label} still not valid: {', '.join(invalid)}",
                    "setupName": label,
                    "operations": invalid,
                }
            )

    @staticmethod
    def _timeout(data: dict) -> float:
        v = data.get("toolpathTimeoutSec")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(min(v, config.MAX_TOOLPATH_TIMEOUT))
        return float(config.DEFAULT_TOOLPATH_TIMEOUT)

    def _collect_outputs(self, folder: Path, meta: dict) -> list:
        files = []
        for path in list_files(folder):
            entry = dict(meta)
            entry.update(
                {
                    "fileName": path.name,
                    "localPath": str(path.resolve()),
                    "sizeBytes": path.stat().st_size,
                }
            )
            self._register(path, entry)
            files.append(entry)
        return files

    @staticmethod
    def _units_enum(units: str):
        opts = adsk.cam.PostOutputUnitOptions
        mapping = {
            "document": "DocumentUnitsOutput",
            "mm": "MillimetersOutput",
            "inch": "InchesOutput",
        }
        value = _safe(lambda: getattr(opts, mapping[units]))
        if value is None:
            raise BridgeError(
                "INVALID_UNITS", f"This Fusion version does not support units '{units}'"
            )
        return value

    def post(self, data: dict, progress: ProgressFn) -> dict:
        doc, cam = self._cam()
        timeout = self._timeout(data)
        generate = data.get("generateToolpaths", True) is not False
        work = self._new_work_dir("post")
        if data.get("ncProgramId") or data.get("ncProgramName"):
            files = self._post_nc_program(cam, data, work, timeout, generate, progress)
        else:
            files = self._post_setups(cam, data, work, timeout, generate, progress)
        if not files:
            raise BridgeError("POST_NO_OUTPUT", "The post processor finished but wrote no files")
        progress({"stage": "done", "completed": len(files), "total": len(files)})
        return {
            "document": self._document_info(doc),
            "files": files,
            "warnings": list(self._warnings),
        }

    def _post_setups(self, cam, data, work: Path, timeout, generate, progress) -> list:
        selectors = normalize_setup_selectors(data.get("setups"))
        if not selectors:
            raise BridgeError("INVALID_REQUEST", "Pick at least one setup to post")
        if not data.get("postId"):
            raise BridgeError("INVALID_REQUEST", "postId is required when posting setups")
        units = normalize_units(data.get("units"))
        kind, post = self._resolve_post(cam, data.get("postId"))
        default_number = data.get("programNumber")
        default_comment = data.get("programComment")

        files = []
        for index, selector in enumerate(selectors):
            setup = self._find_setup(cam, selector)
            setup_name = _safe(lambda s=setup: s.name) or f"Setup{index + 1}"
            self._current = {"setupName": setup_name}
            params = _safe(lambda s=setup: s.parameters)
            raw_number = first_non_null(
                selector.get("programNumber"),
                default_number,
                _strip_quotes(_param_value(params, "job_programName")),
                "1001",
            )
            number = validate_program_number(raw_number)
            if not number:
                raise BridgeError(
                    "INVALID_PROGRAM_NUMBER",
                    f"Program number '{raw_number}' may only use letters, digits, space, "
                    "dot, dash and underscore (max 64)",
                    {"programNumber": str(raw_number)[:100], "setupName": setup_name},
                )
            comment = first_non_null(
                selector.get("programComment"),
                default_comment,
                _strip_quotes(_param_value(params, "job_programComment")),
                setup_name,
            )
            comment = str(comment)[:200]
            if generate:
                self._ensure_toolpaths(
                    cam, self._setup_operations(setup), timeout, progress, setup_name
                )
            progress(
                {
                    "stage": "posting",
                    "setupName": setup_name,
                    "completed": index,
                    "total": len(selectors),
                }
            )
            out_dir = work / f"{index + 1:02d}_{safe_name(setup_name, 'setup')}"
            secure_mkdir(out_dir)
            if kind == "file":
                self._post_with_file(cam, setup, post, number, comment, units, out_dir)
            else:
                self._post_with_temp_nc_program(cam, setup, post, number, comment, out_dir)
            meta = {
                "setupName": setup_name,
                "setupId": _entity_id(setup),
                "programName": comment,
                "programNumber": number,
                "ncProgramName": None,
                "kind": "ncProgram",
            }
            files.extend(self._collect_outputs(out_dir, meta))
        return files

    def _post_with_file(self, cam, setup, post_path: Path, number, comment, units, out_dir):
        try:
            post_input = adsk.cam.PostProcessInput.create(
                number, str(post_path), str(out_dir), self._units_enum(units)
            )
        except BridgeError:
            raise
        except Exception:
            _log().error("CAM_POST_INPUT_FAILED", traceback.format_exc())
            raise BridgeError("POST_FAILED", "Could not set up the post processor input") from None
        _safe(lambda: setattr(post_input, "programComment", comment))
        _safe(lambda: setattr(post_input, "isOpenInEditor", False))
        try:
            ok = cam.postProcess(setup, post_input)
        except Exception:
            _log().error("CAM_POST_FAILED", traceback.format_exc())
            raise BridgeError(
                "POST_FAILED", "Fusion reported an error while post processing"
            ) from None
        if ok is False:
            raise BridgeError("POST_FAILED", "Fusion could not post process this setup")

    @staticmethod
    def _set_param(params, name: str, value) -> bool:
        p = _param(params, name)
        if p is None:
            return False
        try:
            p.value.value = value
            return True
        except Exception:
            return False

    def _post_with_temp_nc_program(self, cam, setup, post_config, number, comment, out_dir):
        """Posts through a temporary NC program. A library post has no file path."""
        programs = _safe(lambda: cam.ncPrograms)
        if programs is None:
            raise BridgeError(
                "POST_NOT_SUPPORTED",
                "This Fusion version cannot post with library posts. Pick a .cps file post.",
            )
        nc = None
        try:
            nc_input = programs.createInput()
            _safe(lambda: setattr(nc_input, "displayName", f"Bridge {number}"))
            params = nc_input.parameters
            self._set_param(params, "nc_program_filename", number)
            self._set_param(params, "nc_program_name", number)
            self._set_param(params, "nc_program_comment", comment)
            self._set_param(params, "nc_program_openInEditor", False)
            if not self._set_param(params, "nc_program_output_folder", str(out_dir)):
                raise BridgeError("POST_FAILED", "Could not set the NC program output folder")
            nc_input.operations = [setup]
            nc = programs.add(nc_input)
            nc.postConfiguration = post_config
            ok = nc.postProcess(adsk.cam.NCProgramPostProcessOptions.create())
            if ok is False:
                raise BridgeError("POST_FAILED", "Fusion could not post process this setup")
        except BridgeError:
            raise
        except Exception:
            _log().error("CAM_POST_TEMP_NC_FAILED", traceback.format_exc())
            raise BridgeError(
                "POST_FAILED", "Fusion reported an error while post processing"
            ) from None
        finally:
            if nc is not None and not _safe(lambda: nc.deleteMe() is not False, False):
                _log().error("CAM_TEMP_NC_DELETE_FAILED", "Could not delete the temp NC program")
                self._warnings.append(
                    {
                        "code": "NC_PROGRAM_CHANGED",
                        "message": "Bridge could not delete its temporary NC program",
                        "ncProgramName": _safe(lambda: nc.name),
                    }
                )

    @staticmethod
    def _requested_program_number(data: dict) -> Optional[str]:
        raw = data.get("programNumber")
        if raw is None:
            return None
        number = validate_program_number(raw)
        if not number:
            raise BridgeError(
                "INVALID_PROGRAM_NUMBER",
                "Program number is not valid",
                {"programNumber": str(raw)[:100]},
            )
        return number

    def _nc_program_operations(self, nc) -> list:
        ops = []
        for op in _safe(lambda: list(nc.operations)) or []:
            setup_obj = _safe(lambda op=op: adsk.cam.Setup.cast(op))
            ops.extend(self._setup_operations(setup_obj) if setup_obj else [op])
        return ops

    def _post_with_overrides(self, nc, nc_name: str, overrides: dict, post):
        """Posts the user's NC program with temporary parameter values and post.

        The add-in reads every original value first. It does not change the program
        when it cannot read the output folder, because it could not put it back.
        """
        params = _safe(lambda: nc.parameters)
        saved = self._read_params(params, overrides)
        if "nc_program_output_folder" not in saved:
            raise BridgeError("POST_FAILED", "This NC program has no output folder parameter")
        if saved["nc_program_output_folder"] is None:
            raise BridgeError("POST_FAILED", "Could not read the NC program output folder")
        old_post = _safe(lambda: nc.postConfiguration) if post is not None else None
        try:
            for name, value in overrides.items():
                if name in saved and not self._set_param(params, name, value):
                    if name == "nc_program_output_folder":
                        raise BridgeError(
                            "POST_FAILED", "Could not redirect the NC program output folder"
                        )
            if post is not None:
                nc.postConfiguration = post
            ok = nc.postProcess(adsk.cam.NCProgramPostProcessOptions.create())
            if ok is False:
                raise BridgeError("POST_FAILED", f"Fusion could not post process {nc_name}")
        except BridgeError:
            raise
        except Exception:
            _log().error("CAM_POST_NC_FAILED", traceback.format_exc())
            raise BridgeError(
                "POST_FAILED", "Fusion reported an error while post processing"
            ) from None
        finally:
            self._restore_nc_program(nc, params, saved, old_post)

    @staticmethod
    def _read_params(params, names) -> dict:
        """Returns the current value of each parameter that the NC program has."""
        saved: dict = {}
        for name in names:
            p = _param(params, name)
            if p is not None:
                saved[name] = _safe(lambda p=p: p.value.value)
        return saved

    def _restore_nc_program(self, nc, params, saved: dict, old_post):
        failed = [
            name
            for name, value in saved.items()
            if value is not None and not self._set_param(params, name, value)
        ]
        if old_post is not None:
            try:
                nc.postConfiguration = old_post
            except Exception:
                failed.append("postConfiguration")
        if failed:
            _log().error("CAM_NC_RESTORE_FAILED", f"Could not restore {failed}")
            self._warnings.append(
                {
                    "code": "NC_PROGRAM_CHANGED",
                    "message": "Bridge could not restore some NC program settings",
                    "ncProgramName": _safe(lambda: nc.name),
                    "settings": failed,
                }
            )

    def _post_nc_program(self, cam, data, work: Path, timeout, generate, progress) -> list:
        nc = self._find_nc_program(cam, data)
        info = self._nc_program_info(nc)
        nc_name = info["name"] or "NC Program"
        self._current = {"ncProgramName": nc_name}
        number = self._requested_program_number(data)
        comment = data.get("programComment")

        if generate:
            self._ensure_toolpaths(cam, self._nc_program_operations(nc), timeout, progress, nc_name)

        progress({"stage": "posting", "ncProgramName": nc_name, "completed": 0, "total": 1})
        out_dir = work / f"01_{safe_name(nc_name, 'nc_program')}"
        secure_mkdir(out_dir)

        overrides = {"nc_program_output_folder": str(out_dir), "nc_program_openInEditor": False}
        if number:
            overrides["nc_program_name"] = number
        if comment:
            overrides["nc_program_comment"] = str(comment)[:200]
        post = None
        if data.get("postId"):
            kind, post = self._resolve_post(cam, data.get("postId"))
            if kind != "url":
                raise BridgeError(
                    "POST_NOT_SUPPORTED",
                    "NC programs can only use library posts (postId 'url:...')",
                )
        self._post_with_overrides(nc, nc_name, overrides, post)

        setup_names = info["setupNames"]
        meta = {
            "setupName": setup_names[0] if len(setup_names) == 1 else ", ".join(setup_names),
            "setupId": None,
            "programName": first_non_null(comment, info["programComment"], nc_name),
            "programNumber": first_non_null(number, info["programNumber"]),
            "ncProgramName": nc_name,
            "kind": "ncProgram",
        }
        return self._collect_outputs(out_dir, meta)

    def setup_sheet(self, data: dict, progress: ProgressFn) -> dict:
        doc, cam = self._cam()
        selectors = normalize_setup_selectors(data.get("setup") or data.get("setups"))
        if len(selectors) != 1:
            raise BridgeError("INVALID_REQUEST", "Pick exactly one setup for the setup sheet")
        setup = self._find_setup(cam, selectors[0])
        setup_name = _safe(lambda: setup.name) or "Setup"
        self._current = {"setupName": setup_name}
        if data.get("generateToolpaths", True) is not False:
            self._ensure_toolpaths(
                cam, self._setup_operations(setup), self._timeout(data), progress, setup_name
            )

        progress({"stage": "setupSheet", "setupName": setup_name, "completed": 0, "total": 1})
        work = self._new_work_dir("sheet")
        raw_dir = work / "raw"
        secure_mkdir(raw_dir)

        formats = adsk.cam.SetupSheetFormats
        html_format = _safe(lambda: formats.HTMLFormat)
        if html_format is None:
            html_format = _safe(lambda: formats.HTMLSetupSheetFormat)
        if html_format is None:
            raise BridgeError("SETUP_SHEET_FAILED", "This Fusion version has no HTML setup sheet")
        try:
            ok = cam.generateSetupSheet(setup, html_format, str(raw_dir), False)
        except Exception:
            _log().error("CAM_SETUP_SHEET_FAILED", traceback.format_exc())
            raise BridgeError(
                "SETUP_SHEET_FAILED", "Fusion reported an error while building the setup sheet"
            ) from None
        if ok is False:
            raise BridgeError("SETUP_SHEET_FAILED", "Fusion could not build the setup sheet")

        source = pick_setup_sheet_html(raw_dir)
        if source is None:
            raise BridgeError("SETUP_SHEET_FAILED", "Fusion did not write an HTML setup sheet")
        doc_name = _safe(lambda: doc.name) or "document"
        file_name = (
            f"{safe_name(doc_name, 'document')}_{safe_name(setup_name, 'setup')}_setup_sheet.html"
        )
        out_path = work / file_name
        stats = inline_html_file(source, out_path)
        shutil.rmtree(raw_dir, ignore_errors=True)
        if stats["missing"]:
            _log().warning("CAM_SETUP_SHEET_MISSING", f"Unresolved refs: {stats['missing'][:20]}")
        entry = {
            "setupName": setup_name,
            "setupId": _entity_id(setup),
            "kind": "setupSheet",
            "fileName": file_name,
            "localPath": str(out_path.resolve()),
            "sizeBytes": out_path.stat().st_size,
            "contentType": "text/html",
            "inlinedResources": stats["inlined"],
            "missingResources": stats["missing"],
        }
        self._register(out_path, entry)
        return {
            "document": self._document_info(doc),
            "file": entry,
            "warnings": list(self._warnings),
        }
