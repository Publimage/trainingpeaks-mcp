"""Shared host-only coordinates and private file boundary for existing result sinks.

No new store, remote path parameter, writer role or transport. The legacy
directories remain defaults. Relocated directories must be preprovisioned.
"""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_BRIDGE_CONFIG = Path("/home/ironman/.config/ironman/private_bridge.json")
RESULT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,249}\.json")
SOURCE_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise PermissionError(code)


def _directory(path: Path, *, create: bool = False) -> tuple[int, int]:
    from scripts.ironman_jobs.ironman_local_state import require_private_path

    require_private_path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            raise
        # The trusted parent must already exist. Never repair unsafe permissions.
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
             and stat.S_IMODE(info.st_mode) == 0o700, "RESULT_DIRECTORY_UNSAFE")
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class ResultStorageProfile:
    radar_directory: Path
    admin_directory: Path
    admin_source_host: str

    def __post_init__(self):
        a, b = self.radar_directory, self.admin_directory
        _require(isinstance(a, Path) and isinstance(b, Path)
                 and a.is_absolute() and b.is_absolute()
                 and ".." not in a.parts and ".." not in b.parts
                 and a != b and a not in b.parents and b not in a.parents,
                 "RESULT_DIRECTORY_PROFILE_INVALID")
        _require(type(self.admin_source_host) is str and SOURCE_HOST.fullmatch(self.admin_source_host) is not None,
                 "RESULT_SOURCE_HOST_INVALID")
        _require(_directory(a) != _directory(b), "RESULT_DIRECTORY_PROFILE_INVALID")


def parse_result_storage(value: Any) -> ResultStorageProfile:
    _require(type(value) is dict and set(value) == {"radar_directory", "admin_directory", "admin_source_host"}
             and all(type(value[k]) is str for k in value), "RESULT_STORAGE_PROFILE_INVALID")
    return ResultStorageProfile(Path(value["radar_directory"]), Path(value["admin_directory"]),
                                value["admin_source_host"])


def read_result_profile() -> ResultStorageProfile | None:
    """Readers consume the same protected config file as the running bridge."""
    from scripts.ironman_jobs.ironman_authorization import _json, read_host_file

    configured = os.environ.get("IRONMAN_PRIVATE_BRIDGE_CONFIG")
    path = Path(configured) if configured else DEFAULT_BRIDGE_CONFIG
    try:
        path.lstat()
    except FileNotFoundError:
        if configured:
            raise PermissionError("RESULT_STORAGE_CONFIG_MISSING") from None
        return None
    raw = _json(read_host_file(path, 65536))
    _require(type(raw) is dict, "RESULT_STORAGE_PROFILE_INVALID")
    return parse_result_storage(raw["result_storage"]) if "result_storage" in raw else None


def result_directory(kind: str, default: Path, profile: ResultStorageProfile | None) -> Path:
    _require(kind in ("radar", "admin"), "RESULT_STORAGE_KIND_INVALID")
    if profile is None:
        return default
    _require(isinstance(profile, ResultStorageProfile), "RESULT_STORAGE_PROFILE_INVALID")
    return profile.radar_directory if kind == "radar" else profile.admin_directory


def _file_path(directory: Path, filename: str) -> Path:
    _require(type(filename) is str and RESULT_NAME.fullmatch(filename) is not None,
             "RESULT_FILENAME_INVALID")
    return directory / filename


def _check_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
             and stat.S_IMODE(info.st_mode) == 0o600, "RESULT_FILE_UNSAFE")
    return True


def read_private_receipt(directory: Path, filename: str, limit: int) -> dict | None:
    from scripts.ironman_jobs.ironman_authorization import _json, read_host_file

    path = _file_path(directory, filename)
    try:
        _directory(directory)
    except FileNotFoundError:
        return None
    if not _check_file(path):
        return None
    value = _json(read_host_file(path, limit))
    _require(type(value) is dict, "RESULT_RECEIPT_INVALID")
    return value


def store_result_pair(directory: Path, history_name: str, latest_name: str,
                      payload: dict, limit: int) -> None:
    """Serialize existing history/latest updates; never open predictable temp names.

    Each replacement is atomic. A crash between the two replacements still
    requires reconciliation; this is not a two-file distributed transaction.
    """
    from scripts.ironman_jobs.ironman_file_lock import FileLockBusy, exclusive_file_lock

    history, latest = (_file_path(directory, name) for name in (history_name, latest_name))
    _require(history != latest, "RESULT_FILENAME_COLLISION")
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    _require(len(raw) <= limit, "RESULT_RECEIPT_TOO_LARGE")
    identity = _directory(directory, create=True)
    try:
        with exclusive_file_lock(directory / ".ironman-result.lock"):
            _require(_directory(directory) == identity, "RESULT_DIRECTORY_CHANGED")
            # Refuse unsafe preexisting destinations BEFORE either replacement.
            for path in (history, latest):
                _check_file(path)
            temporary = []
            try:
                for path in (history, latest):
                    fd, name = tempfile.mkstemp(prefix=".ironman-result-", dir=directory)
                    temp = Path(name)
                    temporary.append((temp, path))
                    with os.fdopen(fd, "wb") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                _require(_directory(directory) == identity, "RESULT_DIRECTORY_CHANGED")
                for temp, path in temporary:
                    _check_file(path)
                    os.replace(temp, path)
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    info = os.fstat(descriptor)
                    _require((info.st_dev, info.st_ino) == identity, "RESULT_DIRECTORY_CHANGED")
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                for temp, _ in temporary:
                    temp.unlink(missing_ok=True)
    except FileLockBusy as exc:
        raise ConnectionError("RESULT_STORAGE_BUSY") from exc
