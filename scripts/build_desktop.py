"""Build the standalone desktop client, or preview its command and PE metadata offline."""

from __future__ import annotations

import argparse
import platform
import shlex
import subprocess
import sys
import tomllib
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HIDDEN_IMPORTS = (
    "sqlite3", "webview", "pystray", "PIL.Image", "aiohttp", "websockets",
    "yaml", "geoip2.database", "socksio", "mcp.server.fastmcp", "playwright.async_api",
)

WINDOWS_GUI_HIDDEN_IMPORTS = (
    "pystray._win32",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "clr",
    "pythonnet",
    "clr_loader",
    "proxy_tools",
    "bottle",
)

EXCLUDED_MODULES = (
    "numpy", "pandas", "scipy", "matplotlib", "numba", "llvmlite",
    "tkinter", "IPython", "pytest", "PyQt5", "PyQt6", "PySide2", "PySide6", "wx", "gi",
)


def verify_build_environment(*, windows: bool) -> None:
    """Fail fast before running PyInstaller if required runtime or GUI packages are missing."""
    required = ("PyInstaller", *HIDDEN_IMPORTS)
    if windows:
        required = (*required, *WINDOWS_GUI_HIDDEN_IMPORTS)
    missing: list[str] = []
    for mod in required:
        try:
            import_module(mod)
        except Exception as exc:
            missing.append(f"{mod} ({exc})")
    if missing:
        joined = ", ".join(missing)
        raise RuntimeError(
            f"Missing build/desktop dependencies in {sys.executable}: {joined}. "
            'Install them first with: python -m pip install -e ".[desktop,dev,build]"'
        )


def write_version_file(root: Path) -> Path:
    """Render PyInstaller's VSVersionInfo expression without importing PyInstaller."""
    with (root / "pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    major, minor, patch = map(int, version.split("."))
    numbers = (major, minor, patch, 0)
    fields = {
        "CompanyName": "FPBrowser Open Source",
        "FileDescription": "FPBrowser — Standalone C++ Fingerprint Browser & Multi-Account Workspace",
        "FileVersion": version,
        "InternalName": "FPBrowser",
        "OriginalFilename": "FPBrowser.exe",
        "ProductName": "FPBrowser",
        "ProductVersion": version,
        "LegalCopyright": "MIT / Open Source",
    }
    strings = ",\n".join(f"            StringStruct({key!r}, {value!r})" for key, value in fields.items())
    resource = f"""# -*- coding: utf-8 -*-
VSVersionInfo(
    ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}),
    kids=[
        StringFileInfo([StringTable('040904B0', [
{strings}
        ])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])])
    ]
)
"""
    path = root / "build" / "version_info.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(resource, encoding="utf-8")
    return path


def write_windows_manifest(root: Path) -> Path:
    # DPI must be set before the bootloader or any WinForms HWND is created.
    # PyInstaller supplies asInvoker and the Common Controls dependency.
    path = root / "build" / "FPBrowser.manifest"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">
    <application>
      <supportedOS Id="{e2011457-1546-43c5-a5fe-008deee3d3f0}"/>
      <supportedOS Id="{35138b9a-5d96-4fbd-8e2d-a2440225f93a}"/>
      <supportedOS Id="{4a2f28e3-53b9-4441-ba9c-d69d4a4a6e38}"/>
      <supportedOS Id="{1f676c76-80e1-4239-95bb-83d0f6d0da78}"/>
      <supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/>
    </application>
  </compatibility>
  <application xmlns="urn:schemas-microsoft-com:asm.v3">
    <windowsSettings>
      <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/pm</dpiAware>
      <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2,PerMonitor</dpiAwareness>
      <longPathAware xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">true</longPathAware>
    </windowsSettings>
  </application>
</assembly>
""", encoding="utf-8")
    return path


def build_command(root: Path, *, windows: bool, distpath: Path | None = None) -> list[str]:
    package = root / "fpbrowser"
    sep = ";" if windows else ":"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
        "--specpath", str(root / "build"), "--paths", str(root), "--name", "FPBrowser",
        "--add-data", f"{package / 'web'}{sep}fpbrowser/web",
        "--add-data", f"{package / 'assets'}{sep}fpbrowser/assets",
        "--collect-submodules", "fpbrowser",
    ]
    if distpath is not None:
        cmd.extend(["--distpath", str(distpath)])
    # Explicitly include lazy SDK exports and dynamically discovered route plugins.
    # Derive the list from the package so a new top-level module cannot be missed.
    modules = [
        "fpbrowser" if p.stem == "__init__" else f"fpbrowser.{p.stem}"
        for p in sorted(package.glob("*.py"))
    ]
    for name in (*HIDDEN_IMPORTS, *modules):
        cmd.extend(["--hidden-import", name])
    for excluded in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", excluded])

    version_file = write_version_file(root)
    if windows:
        cmd.extend(["--runtime-hook", str(package / "_win32_platform.py")])
        for win_hidden in WINDOWS_GUI_HIDDEN_IMPORTS:
            cmd.extend(["--hidden-import", win_hidden])
        cmd.extend([
            "--collect-data", "webview",
            "--collect-binaries", "webview",
            "--collect-all", "pythonnet",
            "--collect-all", "clr_loader",
        ])
        cmd.extend(["--version-file", str(version_file)])
        cmd.extend(["--manifest", str(write_windows_manifest(root))])
        icon = package / "assets" / "fpbrowser.ico"
        if icon.is_file():
            cmd.extend(["--icon", str(icon)])
    cmd.append(str(package / "desktop_entry.py"))
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-build", action="store_true", help="Generate the resource without compiling")
    parser.add_argument("--print-cmd", action="store_true", help="Print the full command without compiling")
    parser.add_argument("--distpath", type=Path, default=None, help="Optional custom output dist directory")
    args = parser.parse_args(argv)
    windows = platform.system() == "Windows"
    out_dist = (args.distpath if args.distpath.is_absolute() else (ROOT / args.distpath)) if args.distpath else None
    cmd = build_command(ROOT, windows=windows, distpath=out_dist)
    if args.print_cmd or args.skip_build:
        print(subprocess.list2cmdline(cmd) if windows else shlex.join(cmd))
        return 0

    verify_build_environment(windows=windows)
    print("Building FPBrowser Desktop Client ...", flush=True)
    rc = subprocess.call(cmd, cwd=ROOT)
    if rc == 0:
        executable = "FPBrowser.exe" if windows else "FPBrowser"
        final_dist = out_dist if out_dist is not None else (ROOT / "dist")
        print(f"Build complete! Executable: {final_dist / 'FPBrowser' / executable}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
