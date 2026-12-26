"""FPBrowser.exe: launch the desktop by default and forward subcommands to the CLI."""

from __future__ import annotations

import logging
import os
import shlex
import sys
import tempfile
import traceback
from pathlib import Path

if not __package__ and not getattr(sys, "frozen", False):
    # Allow running this entry point directly from an uninstalled checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


_MPO_FEATURES = ",DirectCompositionGpuOverlays,DirectCompositionVideoOverlays"
_WEBVIEW_SWITCHES = (
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-features=SpareRendererForSitePerProcess,HardwareMediaKeyHandling,msWebOOUI,msPdfOOUI"
    + _MPO_FEATURES,
    "--js-flags=--max-old-space-size=256",
)


def _webview_arguments(existing: str) -> str:
    """Augment host arguments without re-quoting paths or replacing user limits."""
    try:
        args = shlex.split(existing, posix=False)
    except ValueError:
        # A malformed inherited argument must not prevent the GUI from opening.
        args = existing.split()
    keys = {arg.strip('"').partition("=")[0] for arg in args}
    missing = [arg for arg in _WEBVIEW_SWITCHES if arg.partition("=")[0] not in keys]
    # MPO starts with Windows 8.1 / WDDM 1.3. Preserve the legacy WebView
    # defaults on older or unversioned hosts, without editing inherited flags.
    get_version = getattr(sys, "getwindowsversion", None)
    if get_version is None or get_version().platform_version < (6, 3):
        missing = [arg.removesuffix(_MPO_FEATURES) for arg in missing]
    return " ".join([existing.strip(), *missing]).strip()


def _configure_windows_desktop_environment() -> None:
    """Request low-power rendering and native DPI before loading WebView2/WinForms."""
    if sys.platform != "win32":
        return

    import ctypes

    os.environ.setdefault("SHIM_MCCOMPAT", "0x800000000")
    os.environ.setdefault("DXGI_GPU_PREFERENCE", "1")
    # Scope these switches to this WebView2 host. A registry entry for the
    # shared msedgewebview2.exe would affect unrelated applications as well.
    key = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"
    os.environ[key] = _webview_arguments(os.environ.get(key, ""))

    # Never register a preference for the shared Python interpreter.
    if getattr(sys, "frozen", False) and os.environ.get("FPBROWSER_SKIP_GPU_PREF_REGISTRY") != "1":
        try:
            import winreg

            path = r"Software\Microsoft\DirectX\UserGpuPreferences"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
                exe = str(Path(sys.executable).resolve())
                try:
                    current, _ = winreg.QueryValueEx(key, exe)
                except FileNotFoundError:
                    current = ""
                # The same value can contain other per-application graphics settings.
                if isinstance(current, str):
                    settings = [item for item in current.split(";") if item and not item.startswith("GpuPreference=")]
                    preference = ";".join([*settings, "GpuPreference=1", ""])
                    if preference != current:
                        winreg.SetValueEx(key, exe, 0, winreg.REG_SZ, preference)
        except (ImportError, OSError, RuntimeError) as exc:
            logging.debug("GPU preference unavailable: %s", exc)

    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except (AttributeError, OSError) as exc:
        logging.debug("Per-monitor DPI awareness unavailable: %s", exc)


def _attach_parent_console() -> None:
    """Interactive CLI only: borrow the caller's console, never allocate one."""
    import ctypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32")

    def valid(stream) -> bool:
        try:
            handle = msvcrt.get_osfhandle(stream.fileno())
            return bool(kernel.GetFileType(ctypes.c_void_p(handle)))
        except (AttributeError, OSError, ValueError):
            return False

    if valid(sys.stdout):
        return  # Includes redirected files and pipes supplied by a GUI host.
    keep_stderr = valid(sys.stderr)
    if kernel.AttachConsole(-1):  # ATTACH_PARENT_PROCESS
        sys.stdout = sys.__stdout__ = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        if not keep_stderr:
            sys.stderr = sys.__stderr__ = open("CONOUT$", "w", encoding="utf-8", buffering=1)


def _ensure_output_streams() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None or stream.closed:
            stream = open(os.devnull, "w", encoding="utf-8")
            setattr(sys, name, stream)
        # PyInstaller flushes both the current stream and its original alias.
        original = getattr(sys, f"__{name}__", None)
        if original is None or original.closed:
            setattr(sys, f"__{name}__", stream)


def _report_startup_error(log_path: Path | None) -> None:
    logging.exception("FPBrowser desktop startup failed")
    if log_path is None:
        # The home directory may be read-only, or logging itself may have failed.
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="fpbrowser-", suffix=".log", delete=False
            ) as fallback:
                traceback.print_exc(file=fallback)
                log_path = Path(fallback.name)
        except OSError:
            pass

    if sys.platform == "win32":
        import ctypes

        message = "FPBrowser 无法启动。请检查 WebView2 运行环境和数据目录的写入权限。"
        if log_path:
            message += f"\n\n详细信息已写入：{log_path}"
        try:
            ctypes.windll.user32.MessageBoxW(None, message, "FPBrowser 启动失败", 0x10)
        except (AttributeError, OSError):
            logging.exception("Could not show the startup error dialog")


def main() -> None:
    try:
        from fpbrowser.logging_setup import sanitize_no_proxy_env
    except ImportError:
        pass  # Compatibility with installations lacking logging_setup.
    else:
        sanitize_no_proxy_env()
    args = sys.argv[1:]
    if args and getattr(sys, "platform", None) == "win32" and getattr(sys, "frozen", False):
        if args[0] not in ("mcp", "desktop"):
            _attach_parent_console()
        _ensure_output_streams()
    if len(args) == 1 and args[0] in ("--version", "-V"):
        from fpbrowser import __version__

        print(f"FPBrowser {__version__}")
        return
    if args:
        from fpbrowser.cli import main as cli_main

        try:
            cli_main(args)
        finally:
            # MCP may close its UTF-8 wrapper before the bootloader flushes stdio.
            if getattr(sys, "frozen", False):
                _ensure_output_streams()
        return

    log_path = None
    try:
        _ensure_output_streams()
        try:
            from fpbrowser.logging_setup import setup_logging
        except ImportError:
            logging.basicConfig(level=logging.INFO)
        else:
            log_path = setup_logging()

        from fpbrowser.desktop import run_desktop

        run_desktop()
    except Exception:
        _report_startup_error(log_path)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
