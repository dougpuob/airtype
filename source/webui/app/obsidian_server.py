"""Direct server-side Obsidian saving and read-only directory browsing."""

from __future__ import annotations

from datetime import datetime
import os
import re
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from . import clip_requests
from . import obsidian_exports
from .service_log import append_service_log

DEFAULT_SERVER_PATH = "/mnt/obsidian/airtype"
MOUNT_ROOT = Path("/mnt/obsidian")
_write_lock = threading.RLock()


def configured_path(settings: dict[str, Any]) -> str:
    return str(settings.get("server_vault_path") or "").strip() or DEFAULT_SERVER_PATH


def resolve_path(value: str) -> Path:
    text = str(value or "").strip()
    if not text:
        raise ValueError("Server directory is required")
    if "\x00" in text:
        raise ValueError("Invalid server directory")
    try:
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise ValueError("Server directory must be an absolute path, for example /mnt/obsidian/airtype")
        return path.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError(f"Cannot resolve server directory {text}: {error}") from error


def _error_text(path: Path, error: OSError) -> str:
    return f"Cannot access {path}: {error.strerror or str(error)}"


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _mount_error(path: Path) -> Optional[str]:
    """Do not write into the container's local disk when the NFS mount is missing."""
    if sys.platform.startswith("linux") and _inside(path, MOUNT_ROOT):
        # The whole Obsidian folder or only a subdirectory (such as airtype) may be mounted.
        current = path
        while True:
            if os.path.ismount(current):
                return None
            if current == MOUNT_ROOT:
                break
            current = current.parent
        return f"Obsidian is not mounted on the server for {path}"
    return None


def browse(value: Optional[str], settings: dict[str, Any]) -> dict[str, Any]:
    configured = configured_path(settings)
    path = resolve_path(value if value is not None and value.strip() else configured)
    result: dict[str, Any] = {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else None,
        "directories": [],
        "exists": False,
        "is_dir": False,
        "writable": False,
        "error": None,
        "roots": [],
    }
    roots: list[dict[str, str]] = []

    def add_root(label: str, root: str) -> None:
        if root and not any(item["path"] == root for item in roots):
            roots.append({"label": label, "path": root})

    try:
        default_dir = Path(DEFAULT_SERVER_PATH)
        if default_dir.is_dir() and not os.path.ismount(MOUNT_ROOT) and os.path.ismount(default_dir):
            add_root("Obsidian mount", str(default_dir))
        if MOUNT_ROOT.is_dir():
            add_root("Obsidian mount" if not roots else "Obsidian parent", str(MOUNT_ROOT))
    except OSError:
        pass
    try:
        add_root("Saved directory", str(resolve_path(configured)))
    except ValueError:
        pass
    add_root("Server root", "/")
    result["roots"] = roots

    try:
        info = path.stat()
        result["exists"] = True
        result["is_dir"] = stat.S_ISDIR(info.st_mode)
    except FileNotFoundError:
        result["error"] = _mount_error(path) or f"Directory does not exist: {path}"
        return result
    except NotADirectoryError:
        result["error"] = f"Not a directory: {path}"
        return result
    except OSError as error:
        result["error"] = _error_text(path, error)
        return result

    if not result["is_dir"]:
        result["error"] = f"Not a directory: {path}"
        return result

    mount_error = _mount_error(path)
    result["writable"] = not mount_error and os.access(path, os.W_OK | os.X_OK, effective_ids=True)
    try:
        directories = []
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        directories.append({"name": entry.name, "path": str(path / entry.name)})
                except OSError:
                    continue
        directories.sort(key=lambda item: (item["name"].casefold(), item["name"]))
        result["directories"] = directories
    except OSError as error:
        result["error"] = _error_text(path, error)
    if mount_error:
        # Allow browsing the ordinary parent folder when it contains mounted subfolders.
        parent_of_mount = False
        if path == MOUNT_ROOT:
            try:
                parent_of_mount = any(os.path.ismount(item["path"]) for item in result["directories"])
            except OSError:
                parent_of_mount = False
        if not parent_of_mount:
            result["error"] = mount_error
    return result


def safe_name(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|;；：\x00-\x1f]', " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lstrip(".").strip()
    # Leave room for a collision suffix and ".md" within the 255-byte limit.
    encoded = cleaned.encode("utf-8")
    if len(encoded) > 230:
        cleaned = encoded[:230].decode("utf-8", errors="ignore").rstrip()
    return cleaned or "Untitled"


def _match_vault_owner(path: Path, owner_source: Path) -> None:
    """Give a newly created entry the vault owner's uid/gid when running as root."""
    try:
        if not hasattr(os, "geteuid") or os.geteuid() != 0:
            return
        owner = owner_source.stat()
        current = os.lstat(path)
        if (current.st_uid, current.st_gid) != (owner.st_uid, owner.st_gid):
            os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
    except OSError as error:
        try:
            append_service_log("webui", f"WARNING: could not match Obsidian owner for {path}: {error}")
        except Exception:
            pass


def prepare_directory(value: str) -> Path:
    path = resolve_path(value)
    mount_error = _mount_error(path)
    if mount_error:
        raise ValueError(mount_error)
    try:
        if path.exists():
            if not path.is_dir():
                raise ValueError(f"Not a directory: {path}")
        else:
            # Create a new subfolder only inside an existing parent directory.
            if not path.parent.is_dir():
                raise ValueError(f"Server directory does not exist: {path}")
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                # Preserve exist_ok behavior without changing an existing directory.
                if not path.is_dir():
                    raise
            else:
                os.chmod(path, 0o700)
                # The configured vault itself is new, so inherit its parent's owner.
                _match_vault_owner(path, path.parent)
        if not os.access(path, os.W_OK | os.X_OK, effective_ids=True):
            raise ValueError(f"Server directory is not writable: {path}")
    except OSError as error:
        raise ValueError(_error_text(path, error)) from error
    return path


def write_note(directory: Path, title: str, markdown: str) -> tuple[Path, bool]:
    """Write a note without overwriting. Reuse an identical existing note."""
    base = safe_name(title)
    data = markdown.encode("utf-8")
    with _write_lock:
        for index in range(1, 10_000):
            name = f"{base}.md" if index == 1 else f"{base} {index}.md"
            path = directory / name
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                try:
                    if not path.is_symlink() and path.is_file() and path.read_bytes() == data:
                        return path, True
                except OSError:
                    pass
                continue
            try:
                with os.fdopen(fd, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(data)
            except OSError:
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
            _match_vault_owner(path, directory)
            return path, False
    raise ValueError(f"Too many notes named {base}")


def save_all(settings: dict[str, Any], ids: Optional[list[str]] = None) -> dict[str, Any]:
    with _write_lock:
        notes, note_ids = obsidian_exports._collect_notes(ids)
        if not notes:
            raise ValueError("No completed notes ready to export")
        try:
            directory = prepare_directory(configured_path(settings))
        except ValueError as error:
            for request_id in note_ids:
                record = clip_requests.get(request_id) or {}
                if record.get("obsidian_save_error"):
                    _record_save_error(request_id, str(error))
            raise
        saved_files: list[dict[str, Any]] = []
        saved_ids: list[str] = []
        errors: list[dict[str, str]] = []
        rejected: list[dict[str, str]] = []
        for note in notes:
            request_id = str(note["id"])
            try:
                path, reused = write_note(directory, str(note["title"]), str(note["markdown"]))
            except (OSError, ValueError) as error:
                message = _error_text(directory, error) if isinstance(error, OSError) else str(error)
                errors.append({"id": request_id, "error": message})
                continue
            saved_files.append({"id": request_id, "path": str(path), "reused": reused})
            try:
                reason = obsidian_exports._confirm_exported_note(request_id, note.get("revision"))
            except Exception as error:
                errors.append({"id": request_id, "error": f"File written, but the request could not be marked saved: {error}"})
                continue
            if reason == "saved":
                saved_ids.append(request_id)
            else:
                rejected.append({"id": request_id, "reason": reason})
        skipped = max(0, len({str(item).strip() for item in ids if str(item or "").strip()}) - len(note_ids)) if ids is not None else 0
        return {
            "mode": "server",
            "ok": not errors and not rejected,
            "note_count": len(saved_files),
            "saved_dir": str(directory),
            "saved_files": saved_files,
            "note_ids": saved_ids,
            "failed": len(errors),
            "errors": errors,
            "skipped": skipped,
            "rejected": rejected,
        }


def _record_save_error(request_id: str, message: str) -> None:
    try:
        record = clip_requests.get(request_id)
        if record and record.get("status") == "completed" and record.get("obsidian_save") != "complete":
            clip_requests.update(request_id, obsidian_save_error=message)
    except Exception as error:
        append_service_log("webui", f"could not record Obsidian save error for {request_id}: {error}")


def autosave(request_id: str, settings: dict[str, Any]) -> None:
    """Save a newly completed clip in server mode without failing the clip."""
    try:
        if str(settings.get("save_mode") or "localapp") != "server":
            return
        record = clip_requests.get(request_id) or {}
        if record.get("status") != "completed" or record.get("obsidian_save") == "complete":
            return
        if not str(record.get("note") or "").strip():
            _record_save_error(request_id, "Clip completed without an Obsidian note")
            return
        result = save_all(settings, ids=[request_id])
        if result["ok"]:
            return
        details = [item["error"] for item in result["errors"]]
        details.extend(f"Note was not marked saved: {item['reason']}" for item in result["rejected"])
        message = "; ".join(details) or "Unknown error"
    except Exception as error:
        message = str(error) or type(error).__name__
    _record_save_error(request_id, message)
    try:
        append_service_log("webui", f"Obsidian auto-save failed for {request_id}: {message}")
    except Exception:
        pass


def save_draft(settings: dict[str, Any], title: str, markdown: str) -> dict[str, Any]:
    if not markdown.strip():
        raise ValueError("Note is empty")
    title = str(title or "").strip() or "Untitled"
    # Accept the current prefix and the legacy prefix with seconds.
    if not re.match(r"^\d{4}-\d{2}-\d{2}(?: T\d{4}|T\d{6})(?: |$)", title):
        title = re.sub(r"^\d{4}-\d{2}-\d{2}(?: |$)", "", title).strip() or "Untitled"
        title = datetime.now().astimezone().strftime("%Y-%m-%d T%H%M") + " " + title
    directory = prepare_directory(configured_path(settings))
    try:
        path, reused = write_note(directory, title, markdown)
    except OSError as error:
        raise ValueError(_error_text(directory, error)) from error
    return {
        "mode": "server",
        "note_count": 1,
        "saved_dir": str(directory),
        "saved_files": [{"path": str(path), "reused": reused}],
    }

