"""Offline SDK, desktop startup, packaging and documentation contracts."""

from __future__ import annotations

import ast
import asyncio
import ctypes
import io
import os
import re
import shutil
import subprocess
import sys
import tomllib
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import fpbrowser
from fpbrowser import cli, desktop, desktop_entry, logging_setup
from scripts import build_desktop

ROOT = Path(__file__).resolve().parents[2]


def test_sdk_and_distribution():
    with (ROOT / "pyproject.toml").open("rb") as f:
        project = tomllib.load(f)["project"]
    assert project["version"] == fpbrowser.__version__ == "2.0.0"
    assert "pytest>=8.0" in project["optional-dependencies"]["dev"]
    assert "pyinstaller>=6.0" in project["optional-dependencies"]["build"]

    exports = {
        "manager": "BrowserManager",
        "profiles": "BrowserProfile ProfileStore GroupStore ProxyStore check_proxy_connectivity",
        "clash": "ClashManager SubscriptionStore",
        "engine": "build_launch_args explain_profile",
        "config": "get_home_dir get_engine_path get_mihomo_path",
        "settings": "SettingsStore",
        "audit": "AuditStore",
        "storage_sqlite": "SQLiteStorage",
        "kernels": "KernelManager",
        "extensions": "ExtensionStore",
        "bookmarks": "BookmarkStore",
        "syncer": "WindowSyncer",
        "rpa": "RPAStore RPAEngine RPAScheduler",
        "totp": "generate_totp",
        "vault": "encrypt_secret decrypt_secret",
    }
    for module, names in exports.items():
        implementation = import_module(f"fpbrowser.{module}")
        for name in names.split():
            assert name in fpbrowser.__all__ and name in dir(fpbrowser)
            assert getattr(fpbrowser, name) is getattr(implementation, name)
    with pytest.raises(AttributeError):
        getattr(fpbrowser, "not_an_sdk_export")


def test_documented_mcp_tools_are_registered(tmp_fp_home):
    from fpbrowser.mcp_server import create_mcp_server

    tools = asyncio.run(create_mcp_server().list_tools())
    names = {tool.name for tool in tools}
    assert len(names) == 39
    guide = (ROOT / "docs" / "AI_GUIDE.md").read_text(encoding="utf-8")
    assert not {name for name in names if f"`{name}`" not in guide}


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_needs_no_site_packages(flag):
    result = subprocess.run(
        [sys.executable, "-S", "-m", "fpbrowser.desktop_entry", flag],
        cwd=ROOT, text=True, capture_output=True, check=True,
    )
    assert result.stdout == "FPBrowser 2.0.0\n"
    assert result.stderr == ""


def test_frozen_cli_leaves_a_flushable_stream(monkeypatch):
    streams = SimpleNamespace(argv=["FPBrowser.exe", "mcp"], stdout=io.StringIO(), stderr=sys.stderr, frozen=True)
    streams.__stdout__ = streams.stdout
    monkeypatch.setattr(desktop_entry, "sys", streams)

    def close_output(args):
        assert args == ["mcp"]
        streams.stdout.close()

    monkeypatch.setattr(cli, "main", close_output)
    desktop_entry.main()
    with streams.stdout:
        streams.stdout.flush()
        streams.__stdout__.flush()


def test_desktop_failure_is_logged_and_visible(monkeypatch, tmp_path, caplog):
    streams = SimpleNamespace(argv=["FPBrowser.exe"], stdout=None, stderr=None, platform="win32")
    monkeypatch.setattr(desktop_entry, "sys", streams)
    monkeypatch.setattr(desktop_entry.tempfile, "tempdir", str(tmp_path))
    setup = Mock(return_value=None)  # Simulate an unwritable application home.
    monkeypatch.setattr(logging_setup, "setup_logging", setup)
    dialog = Mock()
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=dialog)), raising=False)

    def fail():
        setup.assert_called_once_with()
        assert streams.stdout.writable() and streams.stderr.writable()
        raise RuntimeError("test startup failure")

    monkeypatch.setattr(desktop, "run_desktop", fail)
    try:
        with pytest.raises(SystemExit) as exc:
            desktop_entry.main()
        assert exc.value.code == 1
        assert "test startup failure" in caplog.text
        (log,) = tmp_path.glob("fpbrowser-*.log")
        assert "test startup failure" in log.read_text(encoding="utf-8")
        dialog.assert_called_once()
        assert str(log) in dialog.call_args.args[1]
    finally:
        for stream in (streams.stdout, streams.stderr):
            if stream:
                stream.close()


def test_desktop_logging_compatibility(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["FPBrowser.exe"])
    monkeypatch.setitem(sys.modules, "fpbrowser.logging_setup", None)
    launch = Mock()
    monkeypatch.setattr(desktop, "run_desktop", launch)
    desktop_entry.main()
    launch.assert_called_once_with()


@pytest.fixture
def build_root(tmp_path):
    shutil.copyfile(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    package = tmp_path / "fpbrowser"
    package.mkdir()
    for module in (ROOT / "fpbrowser").glob("*.py"):
        (package / module.name).touch()
    return tmp_path


def test_windows_build_command_and_version_resource(build_root):
    cmd = build_desktop.build_command(build_root, windows=True)
    hidden = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--hidden-import"}
    assert {"sqlite3", "fpbrowser", "pystray._win32"} <= hidden
    for source in (ROOT / "fpbrowser").glob("*.py"):
        if source.name != "__init__.py":
            assert f"fpbrowser.{source.stem}" in hidden
    assert cmd[cmd.index("--collect-submodules") + 1] == "fpbrowser"
    assert "--windowed" in cmd
    assert "--console" not in cmd and "--hide-console" not in cmd

    version = Path(cmd[cmd.index("--version-file") + 1])
    assert version.parent == build_root / "build"
    expression = ast.parse(version.read_text(encoding="utf-8"), mode="eval").body
    assert expression.func.id == "VSVersionInfo"
    calls = [node for node in ast.walk(expression) if isinstance(node, ast.Call)]
    (fixed,) = [call for call in calls if call.func.id == "FixedFileInfo"]
    numbers = {kw.arg: ast.literal_eval(kw.value) for kw in fixed.keywords}
    assert numbers["filevers"] == numbers["prodvers"] == (2, 0, 0, 0)
    fields = {
        ast.literal_eval(call.args[0]): ast.literal_eval(call.args[1])
        for call in calls if call.func.id == "StringStruct"
    }
    assert fields == {
        "CompanyName": "FPBrowser Open Source",
        "FileDescription": "FPBrowser — Standalone C++ Fingerprint Browser & Multi-Account Workspace",
        "FileVersion": "2.0.0",
        "InternalName": "FPBrowser",
        "OriginalFilename": "FPBrowser.exe",
        "ProductName": "FPBrowser",
        "ProductVersion": "2.0.0",
        "LegalCopyright": "MIT / Open Source",
    }
    if sys.platform == "win32" and find_spec("PyInstaller") is not None:
        from PyInstaller.utils.win32 import versioninfo

        info = versioninfo.load_version_info_from_text_file(str(version))
        assert info.toRaw() and info.ffi.fileVersionMS == 2 << 16

    other = build_desktop.build_command(build_root, windows=False)
    assert "--version-file" not in other and "--hide-console" not in other


@pytest.mark.parametrize("args", [["--skip-build"], ["--print-cmd"], ["--skip-build", "--print-cmd"]])
def test_preview_never_compiles(build_root, monkeypatch, capsys, args):
    monkeypatch.setattr(build_desktop, "ROOT", build_root)
    build = Mock(side_effect=AssertionError("offline preview must not run PyInstaller"))
    monkeypatch.setattr(subprocess, "call", build)
    assert build_desktop.main(args) == 0
    build.assert_not_called()
    assert (build_root / "build" / "version_info.txt").is_file()
    command = capsys.readouterr().out
    assert "PyInstaller" in command and "--hidden-import fpbrowser.desktop_bridge" in command
    assert "--hidden-import fpbrowser.storage_sqlite" in command and "desktop_entry.py" in command


def test_real_build_preflight_rejects_missing_webview(monkeypatch):
    real_import = build_desktop.import_module

    def fake_import(name: str):
        if name == "webview":
            raise ModuleNotFoundError("No module named 'webview'")
        return real_import(name)

    monkeypatch.setattr(build_desktop, "import_module", fake_import)
    with pytest.raises(RuntimeError, match="webview"):
        build_desktop.verify_build_environment(windows=False)


def test_repository_docs_have_no_machine_paths():
    machine_path = re.compile(r"(?i)(?<!\w)[a-z]:[\\/]|\\\\[^\\\s]+\\|/(?:Users|home)/[^/\s]+/")
    ignored = {".git", ".venv", "venv", ".pytest_cache", "node_modules", "build", "dist", "engine", "data"}
    checked = set()
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [name for name in dirs if name not in ignored]
        for name in files:
            path = Path(base) / name
            if path.suffix.lower() in {".md", ".mdx", ".rst"}:
                checked.add(path.relative_to(ROOT).as_posix())
                assert not machine_path.search(path.read_text(encoding="utf-8")), path
    assert {"README.md", "AGENTS.md", "CLAUDE.md", "docs/AI_GUIDE.md", "skill/fp-browser/SKILL.md"} <= checked
