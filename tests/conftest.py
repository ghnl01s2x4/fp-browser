"""Shared pytest fixtures for fpbrowser unit tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fpbrowser.audit import AuditStore
from fpbrowser.profiles import GroupStore, ProfileStore, ProxyStore
from fpbrowser.settings import SettingsStore
from fpbrowser.storage_sqlite import SQLiteStorage


@pytest.fixture()
def tmp_fp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated FPBROWSER_HOME workspace with a fresh ``data/`` directory."""
    home = tmp_path / "fp_home"
    (home / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FPBROWSER_HOME", str(home))
    return home


@pytest.fixture()
def tmp_db_path(tmp_fp_home: Path) -> Path:
    return tmp_fp_home / "data" / "fpbrowser.db"


@pytest.fixture()
def sqlite_storage(tmp_db_path: Path) -> SQLiteStorage:
    return SQLiteStorage(tmp_db_path)


@pytest.fixture()
def group_store(tmp_fp_home: Path) -> GroupStore:
    return GroupStore(store_file=tmp_fp_home / "data" / "groups.json")


@pytest.fixture()
def proxy_store(tmp_fp_home: Path) -> ProxyStore:
    return ProxyStore(store_file=tmp_fp_home / "data" / "proxies.json")


@pytest.fixture()
def profile_store(tmp_fp_home: Path) -> ProfileStore:
    return ProfileStore(
        store_file=tmp_fp_home / "data" / "profiles.json",
        profiles_dir=tmp_fp_home / "data" / "profiles",
    )


@pytest.fixture()
def settings_store(tmp_db_path: Path) -> SettingsStore:
    return SettingsStore(db_path=tmp_db_path)


@pytest.fixture()
def audit_store(tmp_db_path: Path) -> AuditStore:
    return AuditStore(db_path=tmp_db_path)
