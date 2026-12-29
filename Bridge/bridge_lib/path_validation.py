import os
import stat
from pathlib import Path
from urllib.parse import urlparse


def validate_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return parsed.scheme == "https"
    except Exception:
        return False


def validate_safe_path(path_str: str, allowed_parent: Path | None = None) -> Path | None:
    try:
        raw = Path(path_str)
        if ".." in raw.parts:
            return None
        if raw.exists() and raw.is_symlink():
            return None
        p = raw.resolve()
        if allowed_parent is not None and not p.is_relative_to(allowed_parent.resolve()):
            return None
        return p
    except (OSError, ValueError):
        return None


def validate_filename(name: str) -> bool:
    if not name:
        return False
    if "/" in name or "\\" in name:
        return False
    return ".." not in name


def secure_mkdir(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, stat.S_IRWXU)


def secure_file_permissions(path: Path):
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def allowed_file_url(url, host_suffixes) -> bool:
    """True when the add-in may upload to or download from this URL.

    Only https URLs on a host that ends with one of `host_suffixes` pass.
    """
    if not isinstance(url, str) or not url:
        return False
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password or not host:
        return False
    return any(host.endswith(suffix) for suffix in host_suffixes)


def allowed_open_url(url, hosts, allow_localhost: bool = False) -> bool:
    """True when open-url may open this URL in the system browser.

    Only https URLs on `hosts` open. With `allow_localhost` (dev mode),
    http://localhost on any port also opens.
    """
    if not isinstance(url, str) or not url or len(url) > 2000:
        return False
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError:
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.scheme == "https" and host in hosts:
        return True
    return allow_localhost and parsed.scheme == "http" and host == "localhost"
