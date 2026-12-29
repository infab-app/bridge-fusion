"""Pure helpers for the CAM palette actions.

Nothing in this module imports adsk, so unit tests can run it outside Fusion.
"""

import base64
import html
import json
import mimetypes
import os
import re
import shutil
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from bridge_lib.messages import BridgeError
from bridge_lib.path_validation import validate_safe_path

# Cap for a single resource inlined into the setup sheet (bytes).
MAX_INLINE_RESOURCE_BYTES = 20 * 1024 * 1024

# Only these kinds of files are inlined. Anything else stays a plain reference.
_INLINE_MIME_PREFIXES = ("image/", "font/")
_INLINE_EXTRA_MIME = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".css": "text/css",
}

_SKIP_SCHEMES = ("data:", "http:", "https:", "about:", "javascript:", "mailto:", "blob:")

_PROGRAM_NUMBER_RE = re.compile(r"^[A-Za-z0-9 _.\-]{1,64}$")


def to_jsonable(value: Any) -> Any:
    """Keeps primitives, drops anything that is not plain JSON (entities, lists of objects)."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return None
        return value
    if isinstance(value, str):
        return value
    return None


def cm_to_mm(value: Any) -> Optional[float]:
    """Converts a Fusion length in cm to mm. Returns None when the value is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value) * 10.0, 6)


def first_non_null(*values: Any) -> Any:
    for v in values:
        if v is not None and v != "":
            return v
    return None


def safe_name(value: Any, fallback: str = "file", max_len: int = 80) -> str:
    """Returns a name that is safe in a file path. It has no separators and no ".."."""
    text = str(value or "").strip()
    text = re.sub(r"[^A-Za-z0-9 _.\-]+", "_", text)
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"_+", "_", text)
    text = text.strip("._")
    text = text.replace("..", "_")
    return (text[:max_len] or fallback).rstrip("._") or fallback


def validate_program_number(value: Any) -> Optional[str]:
    """Returns the cleaned program number or None when it is not safe to use."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not _PROGRAM_NUMBER_RE.match(text) or ".." in text:
        return None
    return text


def normalize_units(value: Any) -> str:
    text = str(value or "document").strip().lower()
    aliases = {"mm": "mm", "millimeters": "mm", "metric": "mm", "in": "inch", "inch": "inch"}
    aliases.update({"inches": "inch", "document": "document", "": "document"})
    if text not in aliases:
        raise BridgeError("INVALID_UNITS", f"Unknown units '{value}'. Use document, mm or inch.")
    return aliases[text]


def normalize_setup_selectors(raw: Any) -> list[dict]:
    """Accepts ["Setup1", {"name": .., "id": .., "programNumber": .., "programComment": ..}]."""
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        raise BridgeError("INVALID_REQUEST", "setups must be a list")
    result = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            result.append({"name": item.strip(), "id": None})
        elif isinstance(item, dict):
            name = item.get("name") or item.get("setupName")
            sid = item.get("id") or item.get("setupId")
            if not name and not sid:
                raise BridgeError("INVALID_REQUEST", "Each setup needs a name or id")
            result.append(
                {
                    "name": str(name) if name else None,
                    "id": str(sid) if sid else None,
                    "programNumber": item.get("programNumber"),
                    "programComment": item.get("programComment"),
                }
            )
        else:
            raise BridgeError("INVALID_REQUEST", "Each setup must be a name or an object")
    return result


def parse_tool_json(text: Any) -> dict:
    """Gets the tool fields that the web app uses from the Tool.toJson() output.

    Shape of the Fusion tool JSON (library format): {"type", "description", "unit",
    "geometry": {"DC", "OAL", "LCF", "NOF"}, "holder": {"description"},
    "post-process": {"number", "comment"}, "vendor", "product-id"}.
    """
    empty = {
        "number": None,
        "description": None,
        "type": None,
        "unit": None,
        "diameter": None,
        "fluteCount": None,
        "overallLength": None,
        "fluteLength": None,
        "holderDescription": None,
        "comment": None,
        "vendor": None,
        "productId": None,
    }
    if not text:
        return empty
    try:
        data = json.loads(text) if isinstance(text, str) else text
    except (ValueError, TypeError):
        return empty
    if not isinstance(data, dict):
        return empty
    geometry = data.get("geometry") if isinstance(data.get("geometry"), dict) else {}
    holder = data.get("holder") if isinstance(data.get("holder"), dict) else {}
    post = data.get("post-process") if isinstance(data.get("post-process"), dict) else {}
    result = dict(empty)
    result.update(
        {
            "number": to_jsonable(post.get("number")),
            "description": to_jsonable(data.get("description")),
            "type": to_jsonable(data.get("type")),
            "unit": to_jsonable(data.get("unit")),
            "diameter": to_jsonable(geometry.get("DC")),
            "fluteCount": to_jsonable(geometry.get("NOF")),
            "overallLength": to_jsonable(geometry.get("OAL")),
            "fluteLength": to_jsonable(geometry.get("LCF")),
            "holderDescription": to_jsonable(holder.get("description")),
            "comment": to_jsonable(post.get("comment")),
            "vendor": to_jsonable(data.get("vendor")),
            "productId": to_jsonable(data.get("product-id")),
        }
    )
    return result


def tool_length_to_mm(value: Any, unit: Any) -> Optional[float]:
    """Converts a tool length to mm. The tool JSON uses "millimeters" or "inches"."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    u = str(unit or "").lower()
    if u.startswith("inch"):
        return round(float(value) * 25.4, 6)
    if u.startswith("millim") or u == "mm":
        return round(float(value), 6)
    return None


def make_post_id(kind: str, value: str) -> str:
    return f"{kind}:{value}"


def parse_post_id(post_id: Any) -> tuple[str, str]:
    """Splits a post id: file:/abs/path.cps or url:<fusion library url>."""
    if not isinstance(post_id, str) or ":" not in post_id:
        raise BridgeError("INVALID_POST", "postId must look like 'file:<path>' or 'url:<url>'")
    kind, _, value = post_id.partition(":")
    if kind not in ("file", "url") or not value:
        raise BridgeError("INVALID_POST", "postId must look like 'file:<path>' or 'url:<url>'")
    return kind, value


def list_post_files(folder: Any, source: str, max_depth: int = 2) -> list[dict]:
    """Lists the .cps files in a post folder, to a depth of max_depth."""
    results: list[dict] = []
    if not folder:
        return results
    base = Path(str(folder))
    if not base.is_dir():
        return results
    base_depth = len(base.parts)
    for root, dirs, files in os.walk(base):
        depth = len(Path(root).parts) - base_depth
        if depth >= max_depth:
            dirs[:] = []
        dirs.sort()
        for name in sorted(files):
            if not name.lower().endswith(".cps"):
                continue
            full = Path(root) / name
            if full.is_symlink():
                continue
            results.append(
                {
                    "id": make_post_id("file", str(full)),
                    "source": source,
                    "name": full.stem,
                    "description": None,
                    "vendor": None,
                    "capability": None,
                    "path": str(full),
                    "url": None,
                }
            )
    return results


def resolve_post_file(path_str: str, allowed_folders: Iterable[Any]) -> Optional[Path]:
    """Returns the .cps path only when it is in one of the Fusion post folders."""
    if not path_str.lower().endswith(".cps"):
        return None
    for folder in allowed_folders:
        if not folder:
            continue
        p = validate_safe_path(path_str, Path(str(folder)))
        if p is not None and p.is_file():
            return p
    return None


def list_files(folder: Path) -> list[Path]:
    out = []
    if not folder.is_dir():
        return out
    for root, _dirs, files in os.walk(folder):
        for name in sorted(files):
            p = Path(root) / name
            if p.is_file() and not p.is_symlink():
                out.append(p)
    return out


def prune_old_dirs(
    root: Path,
    max_age_seconds: float,
    now: Optional[float] = None,
    name_filter: Optional[Callable[[str], bool]] = None,
) -> int:
    """Deletes direct child directories of root older than max_age_seconds.

    With `name_filter`, only directories whose name passes the filter are deleted.
    """
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    removed = 0
    for child in root.iterdir():
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            if name_filter is not None and not name_filter(child.name):
                continue
            if now - child.stat().st_mtime > max_age_seconds:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def pick_setup_sheet_html(folder: Path) -> Optional[Path]:
    """Returns the largest .html or .htm file. Fusion writes one main HTML file and its images."""
    candidates = [p for p in list_files(folder) if p.suffix.lower() in (".html", ".htm")]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_size, p.name))


_IMG_SRC_RE = re.compile(
    r"(<img\b[^>]*?\bsrc\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.IGNORECASE | re.DOTALL
)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(
    r"\b([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.DOTALL
)
_STYLE_BLOCK_RE = re.compile(r"(<style\b[^>]*>)(.*?)(</style\s*>)", re.IGNORECASE | re.DOTALL)
_STYLE_ATTR_RE = re.compile(r"(\bstyle\s*=\s*)(\"[^\"]*\"|'[^']*')", re.IGNORECASE | re.DOTALL)
_CSS_URL_RE = re.compile(r"url\(\s*(\"[^\"]*\"|'[^']*'|[^)\s]*)\s*\)", re.IGNORECASE)
_CSS_IMPORT_RE = re.compile(
    r"@import\s+(?:url\(\s*)?(\"[^\"]*\"|'[^']*'|[^)\s;]+)\s*\)?\s*([^;]*);", re.IGNORECASE
)


def _unquote_attr(raw: str) -> tuple[str, str]:
    if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
        return raw[1:-1], raw[0]
    return raw, '"'


def _guess_mime(path: Path) -> Optional[str]:
    ext = path.suffix.lower()
    if ext in _INLINE_EXTRA_MIME:
        return _INLINE_EXTRA_MIME[ext]
    mime, _ = mimetypes.guess_type(str(path))
    return mime


def resolve_local_ref(ref: str, base_dir: Path) -> Optional[Path]:
    """Maps an href/src value to a local file, or None for remote/data/anchor refs."""
    ref = html.unescape(ref or "").strip()
    if not ref or ref.startswith("#"):
        return None
    lower = ref.lower()
    if lower.startswith(_SKIP_SCHEMES) or ref.startswith("//"):
        return None
    if lower.startswith("file:"):
        parsed = urllib.parse.urlparse(ref)
        # A file URL with a host is a network share. Do not open it.
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        path_part = parsed.path
        if path_part.startswith(("//", "\\\\")):
            return None
        candidate = Path(urllib.request.url2pathname(path_part))
    else:
        clean = ref.split("#", 1)[0].split("?", 1)[0]
        clean = urllib.parse.unquote(clean)
        # A path that starts with two slashes is a network share. Do not open it.
        if clean.startswith(("\\\\", "//", "/\\", "\\/")):
            return None
        if re.match(r"^[A-Za-z]:[\\/]", clean) or clean.startswith(("/", "\\")):
            candidate = Path(clean)
        else:
            candidate = base_dir / clean
    try:
        if candidate.is_file():
            return candidate
    except OSError:
        return None
    return None


class _Inliner:
    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.inlined = 0
        self.missing: list[str] = []
        self.skipped: list[str] = []
        self._cache: dict[str, str] = {}

    def data_uri(self, ref: str, base_dir: Path) -> Optional[str]:
        path = resolve_local_ref(ref, base_dir)
        if path is None:
            stripped = (ref or "").strip().lower()
            is_remote = stripped.startswith(_SKIP_SCHEMES) or stripped.startswith("//")
            if stripped and not stripped.startswith("#") and not is_remote:
                self.missing.append(ref)
            return None
        key = str(path.resolve())
        if key in self._cache:
            self.inlined += 1
            return self._cache[key]
        mime = _guess_mime(path)
        if not mime or not (mime.startswith(_INLINE_MIME_PREFIXES) or mime == "text/css"):
            self.skipped.append(ref)
            return None
        try:
            size = path.stat().st_size
            if size > self.max_bytes:
                self.skipped.append(ref)
                return None
            data = path.read_bytes()
        except OSError:
            self.missing.append(ref)
            return None
        if mime == "text/css":
            css = self.inline_css(_decode_text(data), path.parent)
            data = css.encode("utf-8")
            mime = "text/css;charset=utf-8"
        uri = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        self._cache[key] = uri
        self.inlined += 1
        return uri

    def stylesheet_tag(self, tag: str, attrs: dict, base_dir: Path) -> str:
        """Returns a <style> block for a local stylesheet <link>, or the tag unchanged."""
        href = attrs["href"]
        path = resolve_local_ref(href, base_dir)
        if path is None or _guess_mime(path) != "text/css":
            if path is None and not href.lower().startswith(_SKIP_SCHEMES):
                self.missing.append(href)
            return tag
        try:
            css = _decode_text(path.read_bytes())
        except OSError:
            self.missing.append(href)
            return tag
        self.inlined += 1
        media = attrs.get("media")
        media_attr = f' media="{html.escape(media, quote=True)}"' if media else ""
        css = self.inline_css(css, path.parent).replace("</style", "<\\/style")
        return f"<style{media_attr}>\n{css}\n</style>"

    def icon_tag(self, tag: str, href: str, base_dir: Path) -> str:
        """Returns the icon <link> with a data URI in href, or the tag unchanged."""
        uri = self.data_uri(href, base_dir)
        if not uri:
            return tag
        return _ATTR_RE.sub(
            lambda a: f'href="{uri}"' if a.group(1).lower() == "href" else a.group(0),
            tag,
        )

    def inline_css(self, css: str, base_dir: Path, depth: int = 0) -> str:
        def import_repl(m: re.Match) -> str:
            ref, _ = _unquote_attr(m.group(1))
            media = m.group(2).strip()
            path = resolve_local_ref(ref, base_dir)
            if path is None or depth > 4 or _guess_mime(path) != "text/css":
                return m.group(0)
            try:
                text = _decode_text(path.read_bytes())
            except OSError:
                self.missing.append(ref)
                return m.group(0)
            self.inlined += 1
            inner = self.inline_css(text, path.parent, depth + 1)
            return f"@media {media} {{\n{inner}\n}}" if media else inner

        css = _CSS_IMPORT_RE.sub(import_repl, css)

        def url_repl(m: re.Match) -> str:
            ref, _ = _unquote_attr(m.group(1))
            uri = self.data_uri(ref, base_dir)
            return f'url("{uri}")' if uri else m.group(0)

        return _CSS_URL_RE.sub(url_repl, css)


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def inline_html(text: str, base_dir: Path, max_bytes: int = MAX_INLINE_RESOURCE_BYTES) -> tuple:
    """Returns (html, stats) with local images, stylesheets and CSS url() inlined."""
    inliner = _Inliner(max_bytes)

    def img_repl(m: re.Match) -> str:
        ref, quote = _unquote_attr(m.group(2))
        uri = inliner.data_uri(ref, base_dir)
        if not uri:
            return m.group(0)
        return f"{m.group(1)}{quote}{uri}{quote}"

    def link_repl(m: re.Match) -> str:
        tag = m.group(0)
        attrs = {k.lower(): _unquote_attr(v)[0] for k, v in _ATTR_RE.findall(tag)}
        rel = attrs.get("rel", "").lower().split()
        if not attrs.get("href"):
            return tag
        if "stylesheet" in rel:
            return inliner.stylesheet_tag(tag, attrs, base_dir)
        if "icon" in rel or "shortcut" in rel:
            return inliner.icon_tag(tag, attrs["href"], base_dir)
        return tag

    def style_block_repl(m: re.Match) -> str:
        return f"{m.group(1)}{inliner.inline_css(m.group(2), base_dir)}{m.group(3)}"

    def style_attr_repl(m: re.Match) -> str:
        value, quote = _unquote_attr(m.group(2))
        css = inliner.inline_css(html.unescape(value), base_dir)
        css = css.replace(quote, "&quot;" if quote == '"' else "&#39;")
        return f"{m.group(1)}{quote}{css}{quote}"

    out = _IMG_SRC_RE.sub(img_repl, text)
    out = _LINK_TAG_RE.sub(link_repl, out)
    out = _STYLE_BLOCK_RE.sub(style_block_repl, out)
    out = _STYLE_ATTR_RE.sub(style_attr_repl, out)
    stats = {
        "inlined": inliner.inlined,
        "missing": sorted(set(inliner.missing)),
        "skipped": sorted(set(inliner.skipped)),
    }
    return out, stats


def inline_html_file(
    html_path: Path, out_path: Path, max_bytes: int = MAX_INLINE_RESOURCE_BYTES
) -> dict:
    """Writes a self-contained copy of html_path to out_path. Returns inlining stats."""
    text = _decode_text(Path(html_path).read_bytes())
    # The rewritten file is always UTF-8. Set the declared charset to UTF-8.
    text = re.sub(
        r"(<meta\b[^>]*\bcharset\s*=\s*[\"']?)([A-Za-z0-9_\-]+)",
        lambda m: m.group(1) + "utf-8",
        text,
        flags=re.IGNORECASE,
    )
    out, stats = inline_html(text, Path(html_path).parent, max_bytes)
    Path(out_path).write_text(out, encoding="utf-8")
    return stats


def resolve_registered_path(
    local_path: Any, allowed_root: Path, is_registered: Callable[[str], bool]
) -> Optional[Path]:
    """Returns the path when it is a regular file in allowed_root that the add-in made.

    The add-in must have made the file in this session. Else returns None.
    """
    if not isinstance(local_path, str) or not local_path:
        return None
    p = validate_safe_path(local_path, allowed_root)
    if p is None:
        return None
    try:
        if not p.is_file():
            return None
    except OSError:
        return None
    return p if is_registered(str(p)) else None
