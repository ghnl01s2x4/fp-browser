"""Small, opt-in pywebview API for the embedded local console."""

from __future__ import annotations

import base64
import os
import re
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from .config import get_home_dir
from .profiles import SAFE_ID_RE

_EXPORT_TYPES = {".csv", ".json", ".txt", ".zip"}
_ALL_FILES = "All Files (*.*)"


def _check_filename(name: str) -> None:
    if not isinstance(name, str) or not name or len(name) > 255:
        raise ValueError("无效的文件名")
    path = PureWindowsPath(name)
    if (re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith((".", " "))
            or path.is_reserved() or path.suffix.lower() not in _EXPORT_TYPES):
        raise ValueError("请使用 CSV、JSON、TXT 或 ZIP 文件名，不要包含路径")


def _folder(target: str, profile_id: str) -> Path:
    home = get_home_dir().resolve()
    data = home / "data"
    paths = {"home": home, "data": data, "logs": data / "logs", "extensions": data / "extensions"}
    if target == "profile":
        if (not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id)
                or profile_id.endswith(".") or PureWindowsPath(profile_id).is_reserved()):
            raise ValueError("无效的环境 ID")
        path = data / "profiles" / profile_id
    elif isinstance(target, str) and target in paths:
        path = paths[target]
    else:
        raise ValueError("不支持的目录")
    # Reject redirects, including junctions in intermediate components.
    if path.resolve() != path:
        raise ValueError("目录指向其他位置")
    if target == "profile" and not path.is_dir():
        raise ValueError("环境目录尚未创建")
    return path


class DesktopJSBridge:
    """Only public methods are exposed. Never expose the Window object to JS."""

    def __init__(self, console_url: str = "") -> None:
        self._window: Any = None
        self._url = urlsplit(console_url)

    def _trusted_window(self) -> Any:
        win = self._window
        if win is None:
            raise ValueError("桌面窗口不可用")
        current = urlsplit(win.get_current_url() or "")
        if (current.scheme != "http" or current.hostname not in {"localhost", "127.0.0.1", "::1"}
                or current.netloc != self._url.netloc or current.path != "/" or current.query):
            raise ValueError("仅本机控制台可以使用桌面功能")
        return win

    def _dialog(self, kind: str, **options: Any) -> Path | None:
        win = self._trusted_window()
        import webview

        mode = (getattr(webview.FileDialog, kind) if hasattr(webview, "FileDialog")
                else getattr(webview, f"{kind}_DIALOG"))
        result = win.create_file_dialog(mode, allow_multiple=False, **options)
        if not result:
            return None
        self._trusted_window()
        path = Path(result[0] if isinstance(result, (list, tuple)) else result)
        if not path.is_absolute():
            raise ValueError("请选择绝对路径")
        return path

    def _save(self, name: str, data: bytes, label: str) -> dict:
        _check_filename(name)
        if not isinstance(label, str) or not re.fullmatch(r"[\w .-]{1,64} \(\*\.[\w*]+\)", label):
            raise ValueError("无效的文件类型")
        path = self._dialog("SAVE", save_filename=name, file_types=(label,))
        if not path:
            return {"ok": False, "cancelled": True}
        _check_filename(path.name)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("请选择普通文件")
        path.write_bytes(data)
        return {"ok": True}

    def save_text_file(self, default_name: str, content: str, file_type_label: str = _ALL_FILES) -> dict:
        try:
            if not isinstance(content, str):
                raise ValueError("需要文本内容")
            return self._save(default_name, content.encode("utf-8"), file_type_label)
        except (ValueError, OSError, RuntimeError, ImportError) as exc:
            return {"ok": False, "error": str(exc)}

    def save_base64_file(self, default_name: str, b64_data: str) -> dict:
        try:
            if not isinstance(b64_data, str):
                raise ValueError("需要 Base64 字符串")
            return self._save(default_name, base64.b64decode(b64_data, validate=True), _ALL_FILES)
        except (ValueError, OSError, RuntimeError, ImportError) as exc:
            return {"ok": False, "error": str(exc)}

    def _pick(self, kind: str) -> dict:
        try:
            path = self._dialog(kind)
            if not path:
                return {"ok": False, "cancelled": True}
            if not (path.is_dir() if kind == "FOLDER" else path.is_file()):
                raise ValueError("所选路径不存在或类型不符")
            return {"ok": True, "path": str(path)}
        except (ValueError, OSError, RuntimeError, ImportError) as exc:
            return {"ok": False, "error": str(exc)}

    def pick_folder(self, title: str = "选择目录") -> dict:
        return self._pick("FOLDER")

    def pick_file(self, title: str = "选择文件") -> dict:
        return self._pick("OPEN")

    def open_folder(self, target: str = "data", profile_id: str = "") -> dict:
        try:
            self._trusted_window()
            path = _folder(target, profile_id)
            if not hasattr(os, "startfile"):
                raise ValueError("仅 Windows 支持打开目录")
            if target != "profile":
                path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path), "explore")
            return {"ok": True}
        except (ValueError, OSError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
