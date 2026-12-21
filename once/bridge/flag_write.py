"""固定 flags.json 的源文件快照与最小单键写入。"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid

from once.domain.canonical import strict_loads
from once.domain.events import valid_reference
from once.domain.flags import REGISTRY_PATH, valid_flag_key
from once.registry.flag_workflow import valid_registry


@dataclass(frozen=True)
class RegistrySnapshot:
    document: dict
    raw: bytes
    file_digest: str
    identity: tuple[int, int]
    directory_identity: tuple[int, int]
    mode: int


class WorkspaceDrift(ValueError):
    def __init__(self):
        super().__init__("workspace_drift")


class ArtifactConflict(ValueError):
    def __init__(self):
        super().__init__("unverified_artifact")


def _identity(info) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _check_scope(scope: Path, directory: int) -> None:
    try:
        if (scope.resolve(strict=True) != scope
                or _identity(os.stat(scope, follow_symlinks=False)) != _identity(os.fstat(directory))):
            raise WorkspaceDrift()
    except (OSError, RuntimeError):
        raise WorkspaceDrift() from None


def _open_scope(scope: Path) -> int:
    try:
        directory = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise WorkspaceDrift() from None
    try:
        _check_scope(scope, directory)
    except BaseException:
        os.close(directory)
        raise
    return directory


def _read_at(directory: int) -> RegistrySnapshot:
    descriptor = os.open(REGISTRY_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
            raise ValueError("invalid_registry")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("invalid_registry")
        document = strict_loads(raw)
        if not valid_registry(document):
            raise ValueError("invalid_registry")
        return RegistrySnapshot(document, raw, hashlib.sha256(raw).hexdigest(), _identity(info),
                                _identity(os.fstat(directory)), stat.S_IMODE(info.st_mode))
    finally:
        os.close(descriptor)


def read_snapshot(scope: Path) -> RegistrySnapshot:
    try:
        directory = _open_scope(scope)
        try:
            snapshot = _read_at(directory)
            _check_scope(scope, directory)
            return snapshot
        finally:
            os.close(directory)
    except (OSError, ValueError, RecursionError):
        raise ValueError("invalid_registry") from None


def _skip_space(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _flags_bounds(text: str) -> tuple[int, int]:
    decoder = json.JSONDecoder()
    index = _skip_space(text, 0) + 1
    while True:
        key, index = decoder.raw_decode(text, _skip_space(text, index))
        start = _skip_space(text, _skip_space(text, index) + 1)
        _, end = decoder.raw_decode(text, start)
        if key == "flags":
            return start, end - 1
        index = _skip_space(text, end) + 1


def make_after(raw: bytes, key: str, value: bool) -> bytes:
    document = strict_loads(raw)
    if (not valid_registry(document) or not valid_flag_key(key) or type(value) is not bool
            or key in document["flags"]):
        raise ValueError("invalid_registry")
    text = raw.decode("utf-8")
    start, close = _flags_bounds(text)
    position = close
    while position > start + 1 and text[position - 1] in " \t\r\n":
        position -= 1
    gap = text[position:close]
    field = json.dumps(key, ensure_ascii=False) + ": " + ("true" if value else "false")
    if "\n" in gap:
        newline = "\r\n" if "\r\n" in gap else "\n"
        if document["flags"]:
            line = text[text.rfind("\n", 0, position) + 1:position]
            indent = line[:len(line) - len(line.lstrip(" \t"))]
            addition = "," + newline + indent + field
        else:
            addition = newline + gap.split("\n")[-1] + "  " + field
    else:
        addition = (", " if document["flags"] else "") + field
    updated = (text[:position] + addition + text[position:]).encode("utf-8")
    expected = {"layout": document["layout"], "flags": document["flags"] | {key: value}}
    if len(updated) > 1024 * 1024 or strict_loads(updated) != expected:
        raise ValueError("invalid_registry")
    return updated


def artifact_name(run_id):
    if not valid_reference(run_id):
        raise ValueError("invalid_context")
    return ".once-write-" + run_id


def _remove_verified_artifact(scope, directory, name, expected_digest, expected_bytes=None):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unverified"
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_size > 1024 * 1024):
            return "unverified"
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(1024 * 1024 + 1)
        full = hashlib.sha256(raw).hexdigest() == expected_digest
        partial = (expected_bytes is not None and stat.S_IMODE(info.st_mode) == 0o600
                   and expected_bytes.startswith(raw))
        if not full and not partial:
            return "unverified"
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (_identity(info), info.st_size, info.st_mtime_ns) != (_identity(current), current.st_size, current.st_mtime_ns):
            return "unverified"
        _check_scope(scope, directory)
        os.unlink(name, dir_fd=directory)
        os.fsync(directory)
        return "removed"
    except (OSError, ValueError):
        return "unverified"
    finally:
        os.close(descriptor)


def cleanup_artifact(scope, run_id, before_digest, after_digest, key, value):
    """只有登记运行的精确暂存文件及可核对的内容才可清理。"""
    try:
        directory = _open_scope(scope)
        try:
            expected = None
            try:
                current = _read_at(directory)
                if current.file_digest == before_digest:
                    candidate = make_after(current.raw, key, value)
                    if hashlib.sha256(candidate).hexdigest() == after_digest:
                        expected = candidate
            except (OSError, ValueError, RecursionError):
                pass
            return _remove_verified_artifact(scope, directory, artifact_name(run_id), after_digest, expected)
        finally:
            os.close(directory)
    except (OSError, ValueError):
        return "unverified"


def replace_verified(scope: Path, baseline: RegistrySnapshot, updated: bytes, *, run_id=None) -> None:
    """暂存完整内容，最后一次核对原文件后原子替换。"""
    directory = _open_scope(scope)
    try:
        if _identity(os.fstat(directory)) != baseline.directory_identity:
            raise WorkspaceDrift()
        name = artifact_name(run_id) if run_id is not None else ".once-write-" + uuid.uuid4().hex
        if run_id is not None:
            residue = _remove_verified_artifact(scope, directory, name, hashlib.sha256(updated).hexdigest(), updated)
            if residue == "unverified":
                raise ArtifactConflict()
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        created_identity = _identity(os.fstat(descriptor))
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
                os.fchmod(stream.fileno(), baseline.mode)
                os.fsync(stream.fileno())
            try:
                current = _read_at(directory)
            except (OSError, ValueError, RecursionError):
                raise WorkspaceDrift() from None
            if current.file_digest != baseline.file_digest or current.identity != baseline.identity:
                raise WorkspaceDrift()
            _check_scope(scope, directory)
            os.replace(name, REGISTRY_PATH, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                if _identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) == created_identity:
                    os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory)
