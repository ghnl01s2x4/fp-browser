"""Prime platform.uname before dependencies (including PyInstaller hooks) import it."""

import sys


def _prime_uname() -> None:
    import platform

    # CPython 3.11's first platform.system() (e.g. in aiohttp) runs cmd /c ver
    # even in pythonw. Supply the same native version fallback that win32_ver
    # uses when ver is unavailable. Restore the helper as soon as uname caches.
    probe = getattr(platform, "_syscmd_ver", None)
    if probe is None or getattr(platform, "_uname_cache", None) is not None:
        return
    version = ".".join(map(str, sys.getwindowsversion().platform_version))
    try:
        platform._syscmd_ver = lambda system="", release="", *_: (system, release, version)
        platform.uname()
    finally:
        platform._syscmd_ver = probe


if sys.platform == "win32":
    _prime_uname()
