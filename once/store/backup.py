"""Explicit local snapshots and recovery into a new, paused data directory."""

from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3

from once.store.database import SCHEMA_VERSION, StoreUnavailable
from once.store.events import EventStore, utc_now
from once.store.keys import ProjectKeys
from once.store.queue import _LOSS_LIMIT, _TIMED_LOSS, loss_names, read_loss_marker


def _private_file(path, content=b""):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)


def _copy_losses(source, target, projects):
    directory = source / "capture-losses"
    if not directory.exists() and not directory.is_symlink():
        return
    if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise StoreUnavailable()
    (target / "capture-losses").mkdir(mode=0o700)
    for project, key_ref in projects:
        for name in loss_names(project, key_ref):
            try:
                timed, info = read_loss_marker(directory / name)
            except FileNotFoundError:
                continue
            content = b"1" * min(info.st_size, _LOSS_LIMIT)
            if timed and content:
                content = _TIMED_LOSS + content[1:]
            destination = target / "capture-losses" / name
            _private_file(destination, content)
            os.utime(destination, ns=(info.st_atime_ns, info.st_mtime_ns))


def _snapshot(directory, destination, *, restore=False):
    source = Path(directory).expanduser().resolve(strict=True)
    output = Path(destination).expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("output_exists")
    target = output.resolve()
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("data_directory_overlap")
    database = source / "once.sqlite3"
    if database.is_symlink() or not database.is_file():
        raise StoreUnavailable()
    keys = ProjectKeys(source, create=False)
    target.mkdir(mode=0o700)
    try:
        (target / "keys").mkdir(mode=0o700)
        saved = target / "once.sqlite3"
        _private_file(saved)
        # Reserve the source for a consistent database/key snapshot. Read through
        # another connection so SQLite's backup API never backs up a writer.
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.25)) as guard:
            guard.execute("BEGIN IMMEDIATE")
            version = guard.execute("PRAGMA user_version").fetchone()[0]
            if not 0 < version <= SCHEMA_VERSION:
                raise StoreUnavailable()
            projects = list(guard.execute("SELECT project_id, key_ref FROM projects"))
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as reader:
                with closing(sqlite3.connect(saved)) as writer:
                    reader.backup(writer)
                    if writer.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise StoreUnavailable()
            for _, key_ref in projects:
                _private_file(target / "keys" / key_ref, keys.read(key_ref))
            _copy_losses(source, target, projects)
        if restore:
            store = EventStore(target)
            current = utc_now()
            with store.database.transaction(write=True) as connection:
                connection.execute("UPDATE projects SET paused = 1, consent_version = consent_version + 1")
                for table in ("pending_events", "daily_turns", "workflow_turns", "procedure_observations"):
                    connection.execute(f"DELETE FROM {table}")
                connection.execute("UPDATE execution_grants SET enabled = 0, revision = revision + 1 WHERE enabled = 1")
                connection.execute("UPDATE schedules SET enabled = 0, revision = revision + 1, disabled_reason = 'restored_snapshot' WHERE enabled = 1")
                connection.execute("UPDATE runs SET state = 'stale', reason = 'restored_snapshot', updated_at = ? WHERE state IN ('planned','confirmed')", (current,))
                connection.execute("UPDATE runs SET state = 'unknown', reason = 'restored_snapshot', updated_at = ? WHERE state = 'applying'", (current,))
                connection.execute("UPDATE scheduled_tasks SET state = 'cancelled', reason = 'restored_snapshot', updated_at = ? WHERE state = 'pending'", (current,))
                connection.execute("UPDATE scheduled_tasks SET state = 'unknown', reason = 'restored_snapshot', updated_at = ? WHERE state = 'claimed'", (current,))
        return {"state": "restored_paused" if restore else "backed_up", "directory": str(target),
                "projects": len(projects), "schema_version": SCHEMA_VERSION if restore else version}
    except Exception:
        shutil.rmtree(target)
        raise


def backup_data(directory, destination):
    try:
        return _snapshot(directory, destination)
    except ValueError as error:
        return {"error": str(error) if str(error) in ("data_directory_overlap", "output_exists") else "backup_unavailable"}
    except (OSError, RuntimeError, StoreUnavailable, sqlite3.Error):
        return {"error": "backup_unavailable"}


def restore_data(directory, destination):
    try:
        return _snapshot(directory, destination, restore=True)
    except ValueError as error:
        return {"error": str(error) if str(error) in ("data_directory_overlap", "output_exists") else "backup_unavailable"}
    except (OSError, RuntimeError, StoreUnavailable, sqlite3.Error):
        return {"error": "backup_unavailable"}
