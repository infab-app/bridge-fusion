import json
import os
import re
import shutil
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

import adsk.core
import adsk.fusion
import bridge_config as config

from bridge_lib import context_manager as ctx
from bridge_lib.auth_manager import AuthManager
from bridge_lib.bridge_logger import BridgeLogger
from bridge_lib.cam_helpers import prune_old_dirs
from bridge_lib.cam_manager import CamManager
from bridge_lib.export_manager import ExportManager
from bridge_lib.messages import (
    BridgeError,
    clean_request_ids,
    error_payload,
    request_id_of,
)
from bridge_lib.outbox import Outbox
from bridge_lib.path_validation import (
    allowed_file_url,
    allowed_open_url,
    secure_mkdir,
    validate_filename,
)
from bridge_lib.task_runner import BusyLock, TaskRunner

# Matches export and download folder names in TEMP_EXPORT_DIR.
# The cam folder deletes its own old files.
_TEMP_DIR_NAME = re.compile(r"^(download_)?[0-9a-f]{12}$")

_FORMAT_LABELS = {"f3d": "F3D", "step": "STEP", "stl": "STL", "igs": "IGES"}

# CAM actions: (CamManager method, sends progress, checks expectedDocumentKey).
_CAM_ACTIONS = {
    "cam-read": ("read", False, True),
    "cam-list-posts": ("list_posts", False, False),
    "cam-list-nc-programs": ("list_nc_programs", False, False),
    "cam-post": ("post", True, True),
    "cam-setup-sheet": ("setup_sheet", True, True),
}

# Actions with -complete and -error replies. These replies go to the outbox.
_TRACKED_ACTIONS = (
    "export",
    "upload",
    "open-file",
    "set-document-link",
    "open-url",
    "cam-read",
    "cam-list-posts",
    "cam-list-nc-programs",
    "cam-post",
    "cam-setup-sheet",
)


class _PaletteHTMLHandler(adsk.core.HTMLEventHandler):
    """Routes incoming HTML events from Palettes to the PaletteManager."""

    def __init__(self):
        super().__init__()

    def notify(self, args: adsk.core.HTMLEventArgs):
        try:
            PaletteManager.instance().handle_html_event(args)
        except Exception:
            BridgeLogger.instance().error("PALETTE_EVENT_ERROR", traceback.format_exc())


class _PaletteCloseHandler(adsk.core.UserInterfaceGeneralEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        pass


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
            raise urllib.error.URLError("The download redirects to a URL that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_download_opener = urllib.request.build_opener(_HttpsOnlyRedirects)


def _download(url: str, filepath: str, timeout: float):
    """Downloads a URL to a file. Runs on the worker thread.

    Raises an error when a redirect is not https or the file is larger than MAX_DOWNLOAD_BYTES.
    """
    limit = config.MAX_DOWNLOAD_BYTES
    with _download_opener.open(url, timeout=timeout) as response, open(filepath, "wb") as out:
        total = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("The download is larger than the size limit")
            out.write(chunk)


def _remove_file(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


def _remove_empty_parents(folder: Path, root: Path):
    """Deletes `folder` and its empty parents, up to but not including `root`."""
    try:
        root = root.resolve()
        folder = folder.resolve()
        while folder != root and root in folder.parents:
            folder.rmdir()
            folder = folder.parent
    except OSError:
        pass


def _requested_formats(data: dict) -> list[str]:
    """Returns the allowed export formats of the request, in order, without duplicates."""
    raw = data.get("formats")
    formats: list[str] = []
    if isinstance(raw, list):
        for fmt in raw:
            if fmt in config.ALLOWED_EXPORT_FORMATS and fmt not in formats:
                formats.append(fmt)
    return formats


def _export_format(fmt: str, path: Path) -> dict:
    """Exports one format. Returns the file entry, or a failed entry with a code."""
    exporters = {
        "f3d": ExportManager.export_fusion_archive,
        "step": ExportManager.export_step,
        "stl": ExportManager.export_stl,
        "igs": ExportManager.export_iges,
    }
    filepath = str(path)
    try:
        ok = bool(exporters[fmt](filepath))
    except Exception:
        BridgeLogger.instance().error("EXPORT_FORMAT_ERROR", traceback.format_exc())
        ok = False
    if ok and os.path.isfile(filepath):
        return {
            "format": fmt,
            "filename": path.name,
            "filepath": filepath,
            "size": os.path.getsize(filepath),
        }
    return {
        "format": fmt,
        "error": f"Fusion did not export {_FORMAT_LABELS.get(fmt, fmt)}.",
        "code": "EXPORT_FAILED",
    }


def _put_files(client, plan: list, report: Callable[[dict], None]) -> list[bool]:
    """Uploads each planned file. Runs on the worker thread."""
    total = len(plan)
    report({"completed": 0, "total": total})
    done = []
    for index, item in enumerate(plan):
        done.append(bool(client.upload_to_s3(item["url"], item["path"], item["contentType"])))
        report({"completed": index + 1, "total": total})
    return done


def _as_dict(data: Any) -> dict:
    return data if isinstance(data, dict) else {}


def _session_key_of(data: Any) -> str:
    return data if isinstance(data, str) else _as_dict(data).get("sessionKey", "")


class PaletteManager:
    _instance: Optional["PaletteManager"] = None

    def __init__(self):
        self._palettes: dict[str, adsk.core.Palette] = {}
        self._handlers: list = []
        self._export_paths: dict[str, dict[str, str]] = {}
        self.outbox = Outbox()
        self.lock = BusyLock(on_release=self._on_lock_released)
        self._sign_out_pending = False
        self.tasks = TaskRunner(
            on_callback_error=lambda tb: BridgeLogger.instance().error("TASK_CALLBACK_ERROR", tb)
        )
        self._context_events = ctx.ContextEvents(self.push_context)
        self._download: Callable[[str, str, float], None] = _download
        self._open_browser: Callable[[str], Any] = webbrowser.open

    @classmethod
    def instance(cls) -> "PaletteManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def install_events(self, app):
        """Registers the document events and the worker thread event. Call it from run()."""
        log = BridgeLogger.instance()
        self._prune_temp_dirs(include_cam=True)
        try:
            self.tasks.install_fusion(app, config.CUSTOM_EVENT_TASK_DONE)
        except Exception:
            log.error("TASK_EVENT_REGISTER_FAILED", traceback.format_exc())
        try:
            self._context_events.install(app)
        except Exception:
            log.error("CONTEXT_EVENTS_FAILED", traceback.format_exc())

    def uninstall_events(self):
        self._context_events.uninstall()
        self.tasks.uninstall_fusion()

    def show_bridge_palette(self):
        """Opens the bridge app Palette pointed at bridge.infab.app."""
        from bridge_lib.settings import Settings

        app = adsk.core.Application.get()
        ui = app.userInterface

        palette = ui.palettes.itemById(config.PALETTE_BRIDGE_ID)
        if palette:
            palette.isVisible = True
            self.push_context("shown")
            return

        bridge_url = Settings.instance().bridge_app_url
        html_handler = _PaletteHTMLHandler()
        self._handlers.append(html_handler)

        palette = ui.palettes.add(
            config.PALETTE_BRIDGE_ID,
            config.PALETTE_BRIDGE_NAME,
            bridge_url,
            True,
            True,
            True,
            config.PALETTE_BRIDGE_WIDTH,
            config.PALETTE_BRIDGE_HEIGHT,
            True,
        )

        palette.incomingFromHTML.add(html_handler)
        self._palettes[config.PALETTE_BRIDGE_ID] = palette
        palette.isVisible = True

    def close_palette(self, palette_id: str):
        app = adsk.core.Application.get()
        palette = app.userInterface.palettes.itemById(palette_id)
        if palette:
            palette.isVisible = False

    def send_to_palette(self, palette_id: str, action: str, data: dict):
        app = adsk.core.Application.get()
        palette = app.userInterface.palettes.itemById(palette_id)
        if palette and palette.isVisible:
            palette.sendInfoToHTML(action, json.dumps(data))

    def destroy_all(self):
        app = adsk.core.Application.get()
        if not app:
            return
        ui = app.userInterface
        for pid in list(self._palettes.keys()):
            try:
                palette = ui.palettes.itemById(pid)
                if palette:
                    palette.deleteMe()
            except Exception:
                pass
        self._palettes.clear()
        self._handlers.clear()

    def _reply(self, event: str, payload: dict):
        """Sends a reply and keeps it in the outbox until the web app acknowledges it."""
        self.outbox.record(event, payload)
        try:
            self.send_to_palette(config.PALETTE_BRIDGE_ID, event, payload)
        except Exception:
            BridgeLogger.instance().warning("PALETTE_SEND_FAILED", f"event={event}")

    def _error(
        self,
        action: str,
        request_id: Optional[str],
        code: str,
        message: str,
        details: Optional[dict] = None,
    ):
        self._reply(f"{action}-error", error_payload(request_id, code, message, details))

    def _busy_error(self, action: str, request_id: Optional[str]):
        running = self.lock.current or {}
        self._error(
            action,
            request_id,
            "BUSY",
            "Fusion is busy with another Bridge task. Try again when it ends.",
            {
                "runningAction": running.get("action"),
                "runningRequestId": running.get("requestId"),
            },
        )

    def push_context(self, reason: str, request_id: Optional[str] = None):
        """Sends `bridge-context` with the active document. Never takes the busy lock."""
        app = adsk.core.Application.get()
        payload = ctx.build_context(
            reason,
            request_id,
            ctx.active_document(app),
            ctx.read_theme(app),
            self.lock.current,
            config.VERSION,
        )
        try:
            self.send_to_palette(config.PALETTE_BRIDGE_ID, "bridge-context", payload)
        except Exception:
            BridgeLogger.instance().warning("PALETTE_SEND_FAILED", "event=bridge-context")

    def handle_html_event(self, args: adsk.core.HTMLEventArgs):
        """Routes events from Palette HTML to appropriate handlers."""
        action = args.action
        BridgeLogger.instance().info("PALETTE_EVENT", f"action={action}")
        try:
            data = json.loads(args.data) if args.data else {}
        except (json.JSONDecodeError, TypeError):
            data = {}
        # Worker results wait for the custom event. A palette message also runs them.
        self.tasks.drain()

        request_id = request_id_of(data)
        if action in _TRACKED_ACTIONS:
            self.outbox.start(request_id)
        try:
            self._dispatch(action, data)
        except Exception:
            BridgeLogger.instance().error(
                "PALETTE_ACTION_ERROR", f"action={action} {traceback.format_exc()}"
            )
            if action in _TRACKED_ACTIONS:
                self._error(action, request_id, "INTERNAL", "Unexpected error in the Bridge add-in")

    def _dispatch(self, action: str, data: Any):
        if action in _CAM_ACTIONS:
            self._handle_cam_action(action, data)
            return
        handler = self._action_handlers().get(action)
        if handler is not None:
            handler(data)

    def _action_handlers(self) -> dict[str, Callable[[Any], None]]:
        return {
            "auth-complete": lambda data: self._handle_auth_complete(_session_key_of(data)),
            "request-session": lambda data: self._handle_request_session(),
            "session-rotated": lambda data: self._handle_session_rotated(_as_dict(data)),
            "get-context": lambda data: self.push_context("requested", request_id_of(data)),
            "get-replies": self._handle_get_replies,
            "ack-replies": self._handle_ack_replies,
            "set-document-link": self._handle_set_document_link,
            "open-url": self._handle_open_url,
            "export": self._handle_export,
            "upload": self._handle_upload,
            "open-file": self._handle_open_file,
            "sign-out": lambda data: self._handle_sign_out(),
        }

    def _handle_get_replies(self, data: Any):
        request_id = request_id_of(data)
        ids = clean_request_ids(data.get("requestIds") if isinstance(data, dict) else None)
        status = self.outbox.status(ids)
        self.send_to_palette(
            config.PALETTE_BRIDGE_ID,
            "replies-status",
            {"requestId": request_id, **status},
        )
        for event, payload in self.outbox.replay(ids):
            self.send_to_palette(config.PALETTE_BRIDGE_ID, event, payload)

    def _handle_ack_replies(self, data: Any):
        ids = clean_request_ids(data.get("requestIds") if isinstance(data, dict) else None)
        self.outbox.ack(ids)

    def _handle_set_document_link(self, data: Any):
        action = "set-document-link"
        request_id = request_id_of(data)
        raw = data.get("link") if isinstance(data, dict) else None
        if not isinstance(data, dict) or "link" not in data:
            self._error(action, request_id, "INVALID_REQUEST", "The request has no link")
            return
        link = None
        if raw is not None:
            link = ctx.parse_link(raw)
            if link is None:
                self._error(action, request_id, "INVALID_REQUEST", "The link is not valid")
                return
        if self.lock.current:
            self._busy_error(action, request_id)
            return
        app = adsk.core.Application.get()
        doc = ctx.active_document(app)
        if doc is None:
            self._error(action, request_id, "NO_DOCUMENT", "No active document in Fusion")
            return
        try:
            ctx.write_link(doc, link)
        except Exception:
            BridgeLogger.instance().error("SET_DOCUMENT_LINK_FAILED", traceback.format_exc())
            self._error(action, request_id, "INTERNAL", "Fusion did not save the link")
            return
        self._reply(
            f"{action}-complete", {"requestId": request_id, "document": ctx.document_info(doc)}
        )
        self.push_context("requested")

    def _handle_open_url(self, data: Any):
        request_id = request_id_of(data)
        url = data.get("url") if isinstance(data, dict) else None
        if not allowed_open_url(url, config.OPEN_URL_HOSTS, allow_localhost=config.DEV_MODE):
            self._error("open-url", request_id, "INVALID_REQUEST", "Bridge cannot open this URL")
            return
        try:
            self._open_browser(url)
        except Exception:
            BridgeLogger.instance().error("OPEN_URL_FAILED", traceback.format_exc())
            self._error("open-url", request_id, "INTERNAL", "The system browser did not open")
            return
        self._reply("open-url-complete", {"requestId": request_id})

    # Palette action -> (CamManager method name, reports progress, checks expectedDocumentKey)
    def _handle_cam_action(self, action: str, data):
        """Runs a CAM action and replies with `<action>-complete` or `<action>-error`.

        Every reply echoes the request's `requestId`. Long actions also send
        `<action>-progress` events while toolpaths generate.
        """
        request_id = request_id_of(data)
        if not isinstance(data, dict):
            data = {}

        def progress(payload: dict):
            try:
                self._reply(f"{action}-progress", {"requestId": request_id, **payload})
            except Exception:
                pass

        token = self.lock.acquire(action, request_id)
        if token is None:
            self._busy_error(action, request_id)
            return
        try:
            self._run_cam_action(action, request_id, data, progress)
        finally:
            self.lock.release(token)

    def _run_cam_action(self, action: str, request_id: Optional[str], data: dict, progress):
        log = BridgeLogger.instance()
        method_name, with_progress, guarded = _CAM_ACTIONS[action]
        cam = CamManager.instance()
        try:
            if guarded:
                ctx.check_expected_document(adsk.core.Application.get(), data)
            cam.begin()
        except BridgeError as e:
            self._error(action, request_id, e.code, e.message, e.details)
            return
        try:
            method = getattr(cam, method_name)
            result = method(data, progress) if with_progress else method(data)
            log.info("CAM_ACTION_COMPLETE", f"action={action}")
            self._reply(f"{action}-complete", {"requestId": request_id, **result})
        except BridgeError as e:
            log.warning("CAM_ACTION_FAILED", f"action={action} code={e.code} {e.message}")
            self._error(action, request_id, e.code, e.message, cam.error_details(e))
        except Exception:
            log.error("CAM_ACTION_ERROR", f"action={action} {traceback.format_exc()}")
            self._error(action, request_id, "INTERNAL", "Unexpected error in the Bridge add-in")
        finally:
            cam.end()

    def _handle_auth_complete(self, exchange_token):
        """Receives exchange token from auth page and exchanges it for a session."""
        if isinstance(exchange_token, str) and exchange_token:
            if AuthManager.instance().exchange_and_set_session(exchange_token):
                BridgeLogger.instance().info(
                    "AUTH_COMPLETE", "Session established via token exchange"
                )
            else:
                BridgeLogger.instance().warning("AUTH_EXCHANGE_FAILED", "Token exchange failed")
        else:
            BridgeLogger.instance().warning(
                "AUTH_EMPTY_TOKEN",
                "Received empty exchange token from auth",
            )

    def _handle_request_session(self):
        """Responds to the bridge web app's request for a stored session key."""
        auth = AuthManager.instance()
        self.send_to_palette(
            config.PALETTE_BRIDGE_ID,
            "set-session",
            {
                "sessionKey": auth.session_key,
            },
        )

    def _handle_session_rotated(self, data: dict):
        """Updates the stored session key after server-side rotation."""
        new_key = data.get("sessionKey", "")
        if new_key:
            AuthManager.instance().update_session_key(new_key)
            BridgeLogger.instance().info("SESSION_ROTATED", "Session key rotated")

    @staticmethod
    def _prune_temp_dirs(include_cam: bool = False):
        try:
            prune_old_dirs(
                config.TEMP_EXPORT_DIR,
                config.TEMP_MAX_AGE,
                name_filter=lambda name: bool(_TEMP_DIR_NAME.match(name)),
            )
            if include_cam:
                prune_old_dirs(config.CAM_TEMP_DIR, config.TEMP_MAX_AGE)
        except Exception:
            BridgeLogger.instance().warning("TEMP_PRUNE_FAILED", traceback.format_exc())

    def _handle_export(self, data: Any):
        """Exports the active design to a temp folder, one format at a time.

        Replies `export-complete` with the files and the formats that failed, or
        `export-error` when no file was made.
        """
        action = "export"
        request_id = request_id_of(data)
        if not isinstance(data, dict):
            data = {}
        token = self.lock.acquire(action, request_id)
        if token is None:
            self._busy_error(action, request_id)
            return
        try:
            self._export(request_id, data)
        except BridgeError as e:
            self._error(action, request_id, e.code, e.message, e.details)
        finally:
            self.lock.release(token)

    def _export(self, request_id: Optional[str], data: dict):
        app = adsk.core.Application.get()
        doc = ctx.active_document(app)
        if doc is None:
            raise BridgeError("NO_DOCUMENT", "No active document in Fusion")
        ctx.check_expected_document(app, data)
        doc_key = ctx.document_key(doc)
        formats = _requested_formats(data)
        if not formats:
            raise BridgeError("INVALID_REQUEST", "Choose at least one export format")

        self._prune_temp_dirs()
        export_id = uuid.uuid4().hex[:12]
        export_dir = config.TEMP_EXPORT_DIR / export_id
        secure_mkdir(export_dir)

        doc_name = (ctx.document_info(doc) or {}).get("name") or "document"
        design_name = re.sub(r"[\\/:*?\"<>|]", "_", str(doc_name)).replace(" ", "_")
        files = []
        failed = []
        for index, fmt in enumerate(formats):
            self._reply(
                "export-progress",
                {"requestId": request_id, "format": fmt, "completed": index, "total": len(formats)},
            )
            # Let Fusion paint and handle palette messages between formats.
            try:
                adsk.doEvents()
            except Exception:
                pass
            # The exporters use the active design. Stop if the user opened a different document.
            if ctx.document_key(ctx.active_document(app)) != doc_key:
                shutil.rmtree(export_dir, ignore_errors=True)
                ctx.check_expected_document(app, {"expectedDocumentKey": doc_key})
                raise BridgeError("DOCUMENT_CHANGED", "Fusion shows a different document")
            result = _export_format(fmt, export_dir / f"{design_name}.{fmt}")
            (files if "filepath" in result else failed).append(result)

        if not files:
            shutil.rmtree(export_dir, ignore_errors=True)
            raise BridgeError("EXPORT_FAILED", "Fusion did not export any file", {"failed": failed})

        self._export_paths[export_id] = {f["filename"]: f["filepath"] for f in files}
        self._reply(
            "export-complete",
            {
                "requestId": request_id,
                "exportId": export_id,
                "document": ctx.document_info(doc),
                "files": [
                    {"format": f["format"], "filename": f["filename"], "size": f["size"]}
                    for f in files
                ],
                "failed": failed,
            },
        )

    def _handle_upload(self, data: Any):
        """Uploads files to S3 using presigned URLs, on the worker thread.

        Each file is either an export (`filename` within `exportId`) or a CAM output
        (`localPath` returned by cam-post / cam-setup-sheet). Every file gets a
        result. When the add-in does not have the file, the result has
        `code: NOT_UPLOADABLE`. When the PUT fails, the result has `code: UPLOAD_FAILED`.
        """
        action = "upload"
        request_id = request_id_of(data)
        if not isinstance(data, dict):
            data = {}
        client = AuthManager.instance().client
        if not client:
            self._error(action, request_id, "NOT_SIGNED_IN", "Not signed in")
            return
        token = self.lock.acquire(action, request_id)
        if token is None:
            self._busy_error(action, request_id)
            return
        try:
            plan, results = self._plan_upload(data)
        except Exception:
            self.lock.release(token)
            raise
        total = len(plan)

        def on_progress(payload):
            self._reply("upload-progress", {"requestId": request_id, **payload})

        def on_done(done, error):
            try:
                if error is not None:
                    BridgeLogger.instance().error("UPLOAD_WORKER_FAILED", repr(error))
                    done = [False] * total
                self._finish_upload(request_id, plan, results, done)
            finally:
                self.lock.release(token)

        try:
            self.tasks.run(lambda report: _put_files(client, plan, report), on_done, on_progress)
        except Exception:
            self.lock.release(token)
            raise

    def _plan_upload(self, data: dict):
        """Splits the request into PUTs to run and results that are known now."""
        export_id = data.get("exportId") or ""
        files = data.get("files")
        if not isinstance(files, list):
            files = []
        paths = self._export_paths.get(export_id, {}) if isinstance(export_id, str) else {}
        plan = []
        results: list[Optional[dict]] = []
        for file_info in files:
            item, failure = self._plan_upload_file(file_info, paths, export_id)
            results.append(failure)
            if item is not None:
                plan.append({**item, "slot": len(results) - 1})
        return plan, results

    @staticmethod
    def _upload_failure(base: dict, filename, code: str, message: str) -> dict:
        return {**base, "filename": filename, "error": message, "code": code}

    def _plan_upload_file(self, file_info: Any, paths: dict, export_id: str):
        """Returns (plan item, None) for a file to upload, or (None, failed result)."""
        if not isinstance(file_info, dict):
            failure = self._upload_failure(
                {"uuid": None, "success": False},
                None,
                "INVALID_REQUEST",
                "The file entry is not valid",
            )
            return None, failure
        local_path = file_info.get("localPath")
        base = {"uuid": file_info.get("uuid"), "success": False}
        if local_path:
            base["localPath"] = local_path
            path = CamManager.instance().resolve_upload_path(local_path)
            filename = path.name if path is not None else None
            filepath = str(path) if path is not None else None
            if path is None:
                BridgeLogger.instance().warning(
                    "UPLOAD_REJECTED", f"Local path not uploadable: {str(local_path)[:200]}"
                )
        else:
            filename = file_info.get("filename") or None
            filepath = paths.get(filename) if isinstance(filename, str) else None
            if filepath and not os.path.isfile(filepath):
                filepath = None
        if not filepath:
            failure = self._upload_failure(
                base, filename, "NOT_UPLOADABLE", "Fusion no longer has this file"
            )
            return None, failure
        presigned_url = file_info.get("presignedUrl") or ""
        if not allowed_file_url(presigned_url, config.FILE_URL_HOST_SUFFIXES):
            BridgeLogger.instance().warning(
                "UPLOAD_REJECTED", "The upload URL is not https or is not on an allowed host"
            )
            failure = self._upload_failure(
                base, filename, "INVALID_REQUEST", "The upload URL is not allowed"
            )
            return None, failure
        item = {
            "uuid": base["uuid"],
            "filename": filename,
            "path": filepath,
            "url": presigned_url,
            "contentType": file_info.get("contentType") or "application/octet-stream",
            "localPath": local_path or None,
            "exportId": None if local_path else export_id,
            "deleteAfterUpload": bool(file_info.get("deleteAfterUpload")),
        }
        return item, None

    def _finish_upload(self, request_id, plan: list, results: list, done: list):
        for item, ok in zip(plan, done):
            entry = {"uuid": item["uuid"], "success": ok, "filename": item["filename"]}
            if item["localPath"]:
                entry["localPath"] = item["localPath"]
            if ok:
                self._discard_uploaded(item)
            else:
                entry["error"] = "Upload failed"
                entry["code"] = "UPLOAD_FAILED"
            results[item["slot"]] = entry
        self._reply(
            "upload-complete",
            {"requestId": request_id, "results": [r for r in results if r is not None]},
        )

    def _discard_uploaded(self, item: dict):
        """Deletes an uploaded temp file. Failed export files stay for a retry."""
        if item["exportId"]:
            export_files = self._export_paths.get(item["exportId"])
            if export_files is None:
                return
            export_files.pop(item["filename"], None)
            _remove_file(item["path"])
            if not export_files:
                del self._export_paths[item["exportId"]]
                shutil.rmtree(config.TEMP_EXPORT_DIR / item["exportId"], ignore_errors=True)
        elif item["deleteAfterUpload"]:
            cam = CamManager.instance()
            path = cam.resolve_upload_path(item["path"])
            if path is not None:
                cam.forget(path)
            _remove_file(item["path"])
            _remove_empty_parents(Path(item["path"]).parent, config.CAM_TEMP_DIR)

    def _handle_open_file(self, data: Any):
        """Downloads a model on the worker thread, then opens it in Fusion.

        With `link`, the add-in writes the Infab link attribute on the new document.
        Errors go back as `open-file-error` with a code. Fusion shows no message box.
        """
        action = "open-file"
        request_id = request_id_of(data)
        log = BridgeLogger.instance()
        if not isinstance(data, dict):
            data = {}
        url = data.get("url") or ""
        filename = data.get("filename") or ""
        log.info("OPEN_FILE", f"filename={filename}, url_length={len(str(url))}")

        if (
            not isinstance(url, str)
            or not isinstance(filename, str)
            or not url
            or not validate_filename(filename)
            or not allowed_file_url(url, config.FILE_URL_HOST_SUFFIXES)
        ):
            log.error("OPEN_FILE_INVALID", f"url={bool(url)} filename={filename!r}")
            self._error(action, request_id, "INVALID_REQUEST", "The file URL or name is not valid")
            return
        link = None
        if data.get("link") is not None:
            link = ctx.parse_link(data.get("link"))
            if link is None:
                self._error(action, request_id, "INVALID_REQUEST", "The link is not valid")
                return

        token = self.lock.acquire(action, request_id)
        if token is None:
            self._busy_error(action, request_id)
            return

        self._prune_temp_dirs()
        download_dir = config.TEMP_EXPORT_DIR / f"download_{uuid.uuid4().hex[:12]}"
        filepath = str(download_dir / filename)

        def work(report):
            secure_mkdir(download_dir)
            self._download(url, filepath, config.DOWNLOAD_TIMEOUT)
            return filepath

        def on_done(result, error):
            try:
                if error is not None:
                    log.error("OPEN_FILE_DOWNLOAD_FAILED", repr(error))
                    shutil.rmtree(download_dir, ignore_errors=True)
                    self._error(action, request_id, "DOWNLOAD_FAILED", "The download failed")
                    return
                self._reply(f"{action}-progress", {"requestId": request_id, "stage": "opening"})
                self._open_downloaded(request_id, filename, filepath, link)
            finally:
                # Fusion copies the model into the new document, so the download can go.
                shutil.rmtree(download_dir, ignore_errors=True)
                self.lock.release(token)

        self._reply(f"{action}-progress", {"requestId": request_id, "stage": "downloading"})
        try:
            self.tasks.run(work, on_done)
        except Exception:
            self.lock.release(token)
            raise

    def _open_downloaded(self, request_id, filename: str, filepath: str, link: Optional[dict]):
        action = "open-file"
        log = BridgeLogger.instance()
        app = adsk.core.Application.get()
        try:
            doc = self._import_file(app, filename, filepath)
        except Exception:
            log.error("OPEN_FILE_IMPORT_FAILED", traceback.format_exc())
            self._error(action, request_id, "IMPORT_FAILED", "Fusion did not open the file")
            return
        if link is not None and doc is not None:
            try:
                ctx.write_link(doc, link)
            except Exception:
                log.warning("OPEN_FILE_LINK_FAILED", traceback.format_exc())
        log.info("OPEN_FILE_SUCCESS", f"opened {filename} in Fusion")
        self._reply(
            f"{action}-complete",
            {"requestId": request_id, "filename": filename, "document": ctx.document_info(doc)},
        )

    @staticmethod
    def _import_file(app, filename: str, filepath: str):
        """Opens the file in a new document. Returns the new document."""
        ext = os.path.splitext(filename)[1].lower()
        import_mgr = app.importManager
        creators = {
            ".f3d": "createFusionArchiveImportOptions",
            ".step": "createSTEPImportOptions",
            ".stp": "createSTEPImportOptions",
            ".igs": "createIGESImportOptions",
            ".iges": "createIGESImportOptions",
            ".stl": "createSTLImportOptions",
            ".sat": "createSATImportOptions",
            ".smt": "createSMTImportOptions",
        }
        creator = getattr(import_mgr, creators.get(ext, "createSTEPImportOptions"))
        result = import_mgr.importToNewDocument(creator(filepath))
        if result is False:
            raise RuntimeError("importToNewDocument returned False")
        # Older Fusion versions return a bool. The new document is then the active one.
        if result is None or result is True:
            return ctx.active_document(app)
        return result

    def _on_lock_released(self):
        # The web app gets a new context, so "Fusion is busy" clears.
        try:
            self.push_context("requested")
        except Exception:
            BridgeLogger.instance().error("PUSH_CONTEXT_FAILED", traceback.format_exc())
        if self._sign_out_pending:
            self._sign_out_pending = False
            try:
                self._reload_palette()
            except Exception:
                BridgeLogger.instance().error("SIGN_OUT_RELOAD_FAILED", traceback.format_exc())

    def _handle_sign_out(self):
        AuthManager.instance().sign_out()
        # Do not delete the palette while an action runs. Reload it when the action ends.
        if self.lock.current:
            self._sign_out_pending = True
            return
        self._reload_palette()

    def _reload_palette(self):
        app = adsk.core.Application.get()
        palette = app.userInterface.palettes.itemById(config.PALETTE_BRIDGE_ID)
        if palette:
            palette.deleteMe()
            self._palettes.pop(config.PALETTE_BRIDGE_ID, None)

        self.show_bridge_palette()
