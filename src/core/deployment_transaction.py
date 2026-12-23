"""Durable journal and conservative recovery for deployment file operations."""

from __future__ import annotations

import contextvars
from copy import deepcopy
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
_ACTIVE_TRANSACTION = contextvars.ContextVar("deployment_transaction", default=None)
_JOURNAL_VERSION = 1


def _digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def _sync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except Exception:
        pass
    finally:
        os.close(fd)


def _atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".journal-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, indent=2, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _copy_durable(source: Path, destination: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    source_fd = os.open(source, flags)
    try:
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Deployment recovery only supports regular files: {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination_fd = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            with os.fdopen(source_fd, "rb", closefd=False) as input_file:
                with os.fdopen(destination_fd, "wb", closefd=False) as output_file:
                    shutil.copyfileobj(input_file, output_file)
                    output_file.flush()
                    os.fsync(output_file.fileno())
            os.chmod(destination, stat.S_IMODE(info.st_mode))
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)
    _sync_directory(destination.parent)


def active_transaction():
    return _ACTIVE_TRANSACTION.get()


@contextmanager
def deployment_transaction_scope(manager, operation: str, call_args=(), call_kwargs=None):
    """Group several decorated manager calls into one durable transaction."""
    current = active_transaction()
    if current is not None:
        yield current
        return
    from src.core.mod_manager import _DEPLOYMENT_OPERATION_LOCK
    if not _DEPLOYMENT_OPERATION_LOCK.acquire(blocking=False):
        raise RuntimeError("Another deployment operation is running; retry after it finishes.")
    transaction = DeploymentTransaction(manager, operation, call_args, call_kwargs or {})
    token = _ACTIVE_TRANSACTION.set(transaction)
    try:
        yield transaction
        transaction.finish()
    except BaseException as exc:
        try:
            transaction.rollback()
        except BaseException as rollback_error:
            try:
                exc.add_note(
                    f"Deployment rollback needs review: {rollback_error}. "
                    f"Recovery journal: {transaction.directory}"
                )
            except AttributeError:
                pass
        raise
    finally:
        _ACTIVE_TRANSACTION.reset(token)
        _DEPLOYMENT_OPERATION_LOCK.release()


class DeploymentTransaction:
    """Journal destination pre-state before writes and removals can occur."""

    def __init__(self, manager, operation: str, call_args=(), call_kwargs=None):
        self.manager = manager
        self.operation = operation
        self.directory = None
        self.manifest_path = None
        self.manifest = None
        self.allowed_roots = self._configured_roots(operation, call_args, call_kwargs or {})
        try:
            self.before_mods = deepcopy({
                mod.id: mod.to_dict() for mod in manager.db.all()
            })
        except Exception:
            logger.warning("Could not snapshot mod state for deployment transaction", exc_info=True)
            self.before_mods = {}
        try:
            self.before_texture_winners = deepcopy(manager.db.get_texture_winners())
        except Exception:
            self.before_texture_winners = {}

    @staticmethod
    def _configured_roots(operation, call_args, call_kwargs):
        roots = set()
        values = list(call_args) + list(call_kwargs.values())
        for value in values:
            for name in (
                "textures_path", "pnach_path", "cheats_path", "cover_art_path",
                "memcards_path", "partial_textures_path",
            ):
                path = getattr(value, name, "")
                if path:
                    roots.add(str(Path(os.path.abspath(path))))
        if (
            len(call_args) > 2 and hasattr(call_args[1], "value")
            and isinstance(call_args[2], (str, os.PathLike))
        ):
            roots.add(str(Path(os.path.abspath(call_args[2]))))
        if operation == "remove_mod" and len(call_args) > 1:
            try:
                mod = call_args[0].db.get(call_args[1])
                if mod:
                    roots.add(str(Path(os.path.abspath(mod.path))))
            except Exception:
                pass
        return sorted(roots)

    def _ensure_started(self):
        if self.manifest is not None:
            return
        from src.core import config_manager
        database_path = Path(config_manager.MODS_DB_FILE)
        root = database_path.parent / "deployment-transactions"
        root.mkdir(parents=True, exist_ok=True)
        self.directory = root / str(uuid.uuid4())
        self.directory.mkdir(mode=0o700)
        self.manifest_path = self.directory / "manifest.json"
        self.manifest = {
            "version": _JOURNAL_VERSION,
            "id": self.directory.name,
            "operation": self.operation,
            "status": "in_progress",
            "created_at": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ).isoformat(),
            "before_mods": self.before_mods,
            "before_texture_winners": (
                self.before_texture_winners
                if isinstance(self.before_texture_winners, dict) else {}
            ),
            "allowed_roots": self.allowed_roots,
            "files": {},
            "metadata": {},
            "completed": [],
            "diagnostics": [],
        }
        self._save()
        _sync_directory(root)

    def _save(self):
        _atomic_json(self.manifest_path, self.manifest)

    def _capture_path(self, path: Path, intended_digest):
        self._ensure_started()
        absolute = Path(os.path.realpath(path))
        if not any(
            absolute.is_relative_to(Path(root).resolve())
            for root in self.allowed_roots
        ):
            raise OSError(f"Deployment destination is outside configured roots: {absolute}")
        allowed_root = next(
            (
                Path(root).resolve() for root in self.allowed_roots
                if absolute.is_relative_to(Path(root).resolve())
            ),
            None,
        )
        current = absolute.parent
        while allowed_root is not None and current != allowed_root and current != current.parent:
            if current.is_symlink():
                raise OSError(f"Refusing a deployment destination below a symlink: {absolute}")
            current = current.parent
        key = str(absolute)
        existing = self.manifest["files"].get(key)
        if existing is None:
            if absolute.is_symlink():
                raise OSError(f"Refusing to journal a symlink destination: {absolute}")
            before = None
            if absolute.exists():
                info = absolute.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise OSError(f"Refusing to journal a non-file destination: {absolute}")
                backup_name = f"file-{len(self.manifest['files']):06d}.bin"
                backup = self.directory / backup_name
                _copy_durable(absolute, backup)
                before = {
                    "backup": backup_name,
                    "sha256": _digest(backup),
                    "mode": stat.S_IMODE(info.st_mode),
                    "size": info.st_size,
                }
            existing = {
                "before": before,
                "intended_sha256": intended_digest,
                "kind": "file",
            }
            self.manifest["files"][key] = existing
        else:
            existing["intended_sha256"] = intended_digest
        self._save()

    def before_copy(self, source: Path, destination: Path):
        self._capture_path(destination, _digest(Path(source)))

    def after_copy(self, destination: Path):
        if self.manifest is None:
            return
        key = str(Path(os.path.realpath(destination)))
        record = self.manifest["files"].get(key)
        if record is not None:
            record["intended_sha256"] = _digest(Path(destination))
            self._save()

    def before_delete(self, destination: Path):
        self._capture_path(destination, None)

    def after_delete(self, destination: Path):
        if self.manifest is None:
            return
        key = str(Path(os.path.realpath(destination)))
        record = self.manifest["files"].get(key)
        if record is not None:
            record["intended_sha256"] = None
            self._save()

    def before_directory_delete(self, directory: Path):
        self._ensure_started()
        absolute = Path(os.path.realpath(directory))
        if not any(
            absolute.is_relative_to(Path(root).resolve())
            for root in self.allowed_roots
        ):
            raise OSError(f"Deployment source is outside configured roots: {absolute}")
        if absolute.is_symlink() or not absolute.is_dir():
            raise OSError(f"Refusing to journal an unsafe directory removal: {absolute}")
        key = str(absolute)
        self.manifest["files"].setdefault(key, {
            "before": {"exists": True},
            "intended_exists": False,
            "kind": "directory",
        })
        self._save()

    def after_directory_delete(self, directory: Path):
        if self.manifest is None:
            return
        key = str(Path(os.path.realpath(directory)))
        record = self.manifest["files"].get(key)
        if record is not None and record.get("kind") == "directory":
            record["intended_exists"] = False
            self._save()
            _sync_directory(Path(directory).parent)

    def before_metadata_write(self, path: Path, serialized: bytes):
        self._ensure_started()
        absolute = Path(os.path.abspath(path))
        key = str(absolute)
        entry = self.manifest["metadata"].get(key)
        if entry is None:
            before = None
            if absolute.exists():
                info = absolute.lstat()
                if not stat.S_ISREG(info.st_mode) or absolute.is_symlink():
                    raise OSError(f"Refusing to journal unsafe metadata file: {absolute}")
                backup_name = f"metadata-{len(self.manifest['metadata']):04d}.json"
                backup = self.directory / backup_name
                _copy_durable(absolute, backup)
                before = {"backup": backup_name, "sha256": _digest(backup), "mode": stat.S_IMODE(info.st_mode)}
            entry = {"before": before, "known_sha256": []}
            self.manifest["metadata"][key] = entry
        entry["known_sha256"] = list(dict.fromkeys(
            entry["known_sha256"] + [_digest_bytes(serialized)]
        ))
        self._save()

    def after_metadata_write(self, path: Path):
        if self.manifest is None:
            return
        entry = self.manifest["metadata"].get(str(Path(os.path.abspath(path))))
        if entry is not None and Path(path).is_file():
            entry["known_sha256"] = list(dict.fromkeys(
                entry["known_sha256"] + [_digest(Path(path))]
            ))
            self._save()

    def finish(self):
        if self.manifest is not None:
            self.manifest["status"] = "completed"
            self._save()
            for record in list(self.manifest.get("files", {}).values()) + list(
                self.manifest.get("metadata", {}).values()
            ):
                before = record.get("before") if isinstance(record, dict) else None
                backup_name = before.get("backup") if isinstance(before, dict) else None
                if backup_name:
                    backup = self.directory / backup_name
                    if backup.parent == self.directory and not backup.is_symlink():
                        try:
                            backup.unlink(missing_ok=True)
                        except OSError:
                            logger.warning("Could not prune completed transaction backup %s", backup)
            _prune_completed_transactions(self.directory.parent, keep=100)

    def rollback(self):
        if self.manifest is None:
            return
        self.manifest["status"] = "rollback_in_progress"
        self._save()
        errors = _rollback_manifest(self.directory, self.manifest)
        if not errors:
            try:
                self._restore_memory_state()
            except Exception as exc:
                errors.append(str(exc))
        self.manifest["status"] = "rolled_back" if not errors else "recovery_required"
        self.manifest["diagnostics"] = errors
        self._save()
        if errors:
            raise RuntimeError("; ".join(errors))

    def _restore_memory_state(self):
        try:
            from src.models.mod import ModInfo
            database = self.manager.db
            current = getattr(database, "_mods", None)
            current_by_id = {
                mod.id: mod for mod in database.all()
                if isinstance(getattr(mod, "id", None), str)
            }
            restored = {}
            for mod_id, values in self.manifest.get("before_mods", {}).items():
                prior = (
                    current.get(mod_id) if isinstance(current, dict)
                    else current_by_id.get(mod_id)
                )
                replacement = ModInfo.from_dict(values)
                if prior is not None and hasattr(prior, "__dict__"):
                    prior.__dict__.clear()
                    prior.__dict__.update(replacement.__dict__)
                    restored[mod_id] = prior
                else:
                    restored[mod_id] = replacement
            if isinstance(current, dict):
                database._mods = restored
            winners = getattr(database, "_texture_winners", None)
            if isinstance(winners, dict):
                database._texture_winners = dict(
                    self.manifest.get("before_texture_winners", {})
                )
            for mod in restored.values():
                for path, record in mod.deployed_files.items():
                    if not isinstance(record, dict):
                        continue
                    try:
                        info = Path(path).stat()
                    except OSError:
                        continue
                    record["stat"] = [
                        info.st_dev, info.st_ino, info.st_size,
                        info.st_mtime_ns, info.st_ctime_ns,
                    ]
            if isinstance(current, dict):
                database.save()
        except Exception:
            raise RuntimeError("Could not restore in-memory mod and ownership state after rollback")


def _digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _prune_completed_transactions(root: Path, *, keep: int):
    try:
        completed = []
        for directory in root.iterdir():
            if directory.is_symlink() or not directory.is_dir():
                continue
            try:
                manifest = _read_manifest(directory)
                if manifest.get("status") == "completed":
                    completed.append((directory.stat().st_mtime_ns, directory))
            except Exception:
                continue
        completed.sort(reverse=True)
        for _modified, directory in completed[keep:]:
            shutil.rmtree(directory)
    except OSError as exc:
        logger.warning("Could not prune completed deployment journals in %s: %s", root, exc)


def _matches(path: Path, expected):
    if expected is None:
        return not path.exists() and not path.is_symlink()
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return _digest(path) == expected
    except OSError:
        return False


def _restore_file(path: Path, before, journal_dir: Path):
    if before is None:
        path.unlink()
        _sync_directory(path.parent)
        return
    backup = journal_dir / before["backup"]
    if backup.parent != journal_dir or backup.is_symlink() or _digest(backup) != before["sha256"]:
        raise ValueError(f"Recovery backup failed validation: {backup}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".deploy-rollback-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output, backup.open("rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, before.get("mode", 0o600))
        os.replace(temporary, path)
        _sync_directory(path.parent)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _rollback_manifest(journal_dir: Path, manifest: dict):
    errors = []
    for path_text, record in manifest.get("files", {}).items():
        path = Path(path_text)
        if record.get("kind") == "directory":
            if path.is_dir() and not path.is_symlink():
                continue
            if path.exists() or path.is_symlink() or record.get("intended_exists") is not False:
                errors.append(f"External or unknown directory state preserved: {path}")
                continue
            try:
                path.mkdir(parents=True, exist_ok=True)
                _sync_directory(path.parent)
                manifest.setdefault("completed", []).append(path_text)
                _atomic_json(journal_dir / "manifest.json", manifest)
            except Exception as exc:
                errors.append(f"Could not restore directory {path}: {exc}")
            continue
        before = record.get("before")
        original_digest = before.get("sha256") if before else None
        intended = record.get("intended_sha256")
        if _matches(path, original_digest):
            continue
        if not _matches(path, intended):
            errors.append(f"External or unknown file state preserved: {path}")
            continue
        try:
            if path.is_symlink():
                raise OSError("destination became a symlink")
            _restore_file(path, before, journal_dir)
            manifest.setdefault("completed", []).append(path_text)
            _atomic_json(journal_dir / "manifest.json", manifest)
        except Exception as exc:
            errors.append(f"Could not restore {path}: {exc}")

    for path_text, record in manifest.get("metadata", {}).items():
        path = Path(path_text)
        before = record.get("before")
        original_digest = before.get("sha256") if before else None
        if _matches(path, original_digest):
            continue
        if path.is_symlink() or not path.is_file():
            errors.append(f"Metadata changed or disappeared outside the transaction: {path}")
            continue
        try:
            current = _digest(path)
            if current not in record.get("known_sha256", []):
                errors.append(f"External metadata change preserved: {path}")
                continue
            _restore_file(path, before, journal_dir)
            manifest.setdefault("completed", []).append(path_text)
            _atomic_json(journal_dir / "manifest.json", manifest)
        except Exception as exc:
            errors.append(f"Could not restore metadata {path}: {exc}")
    return errors


def _journal_expected_database_rewrite(journal_dir: Path, manifest: dict, database):
    from src.core.config_manager import MODS_DB_FILE
    path = Path(MODS_DB_FILE).absolute()
    payload = json.dumps(
        {mod.id: mod.to_dict() for mod in database.all()},
        indent=2,
    ).encode("utf-8")
    key = str(path)
    entry = manifest.setdefault("metadata", {}).get(key)
    if entry is None:
        before = None
        if path.exists():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.is_symlink():
                raise OSError(f"Cannot safely journal recovered ownership metadata: {path}")
            backup_name = f"metadata-recovery-{uuid.uuid4().hex}.json"
            backup = journal_dir / backup_name
            _copy_durable(path, backup)
            before = {
                "backup": backup_name,
                "sha256": _digest(backup),
                "mode": stat.S_IMODE(info.st_mode),
            }
        entry = {"before": before, "known_sha256": []}
        manifest["metadata"][key] = entry
    entry["known_sha256"] = list(dict.fromkeys(
        entry.get("known_sha256", []) + [_digest_bytes(payload)]
    ))
    _atomic_json(journal_dir / "manifest.json", manifest)


def _read_manifest(directory: Path):
    manifest_path = directory / "manifest.json"
    if (
        directory.is_symlink() or manifest_path.is_symlink() or not manifest_path.is_file()
        or manifest_path.stat().st_size > 16 * 1024 * 1024
    ):
        raise ValueError("Deployment journal is not a regular transaction directory")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict) or data.get("version") != _JOURNAL_VERSION
        or data.get("id") != directory.name
        or not isinstance(data.get("files"), dict)
        or not isinstance(data.get("metadata"), dict)
        or len(data.get("files", {})) > 20000
        or len(data.get("metadata", {})) > 100
        or not isinstance(data.get("allowed_roots"), list)
    ):
        raise ValueError("Deployment journal manifest is malformed or unsupported")
    roots = [Path(root) for root in data["allowed_roots"] if isinstance(root, str)]
    if len(roots) != len(data["allowed_roots"]):
        raise ValueError("Deployment journal contains invalid recovery roots")
    for path_text in data["files"]:
        path = Path(path_text)
        if not path.is_absolute() or not any(
            path.is_relative_to(root.resolve()) for root in roots
        ):
            raise ValueError("Deployment journal contains a destination outside configured roots")
    from src.core.config_manager import MODS_DB_FILE, PROFILES_FILE
    allowed_metadata = {
        str(Path(MODS_DB_FILE).absolute()),
        str((Path(MODS_DB_FILE).parent / "texture_winners.json").absolute()),
        str(Path(PROFILES_FILE).absolute()),
    }
    if any(path not in allowed_metadata for path in data["metadata"]):
        raise ValueError("Deployment journal contains an unknown metadata destination")
    return data


def list_deployment_transactions(database_path: Path):
    """Return bounded-by-directory-entry transaction summaries without mutation."""
    root = Path(database_path).parent / "deployment-transactions"
    summaries = []
    if not root.exists() or root.is_symlink():
        return summaries, ""
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name, reverse=True)
        for directory in entries[:500]:
            if not directory.is_dir() or directory.is_symlink():
                continue
            try:
                manifest = _read_manifest(directory)
                summaries.append({
                    "id": directory.name,
                    "path": str(directory),
                    "operation": str(manifest.get("operation", "deployment")),
                    "status": str(manifest.get("status", "unknown")),
                    "created_at": str(manifest.get("created_at", "")),
                    "files": list(manifest.get("files", {})),
                    "mods": [
                        str(value.get("name", mod_id))
                        for mod_id, value in list(manifest.get("before_mods", {}).items())[:100]
                        if isinstance(value, dict)
                    ],
                    "recovery_copies": sum(
                        1 for backup in directory.iterdir()
                        if backup.is_file() and not backup.is_symlink()
                        and backup.name.startswith(("file-", "metadata-"))
                    ),
                    "diagnostics": list(manifest.get("diagnostics", [])),
                })
            except Exception as exc:
                summaries.append({
                    "id": directory.name, "path": str(directory), "operation": "unknown",
                    "status": "uncertain", "created_at": "", "files": [],
                    "diagnostics": [f"Journal inspection failed: {exc}"],
                })
        return summaries, "Transaction list limited to 500 entries." if len(entries) > 500 else ""
    except OSError as exc:
        return [], f"Could not inspect deployment journals: {exc}"


def recover_deployment_transaction(path: str, database=None):
    """Conservatively roll back a journal, preserving every unknown current state."""
    from src.core.mod_manager import _DEPLOYMENT_OPERATION_LOCK, _cfg
    expected_root = Path(_cfg.MODS_DB_FILE).parent / "deployment-transactions"
    directory = Path(path)
    if directory.parent != expected_root or directory.is_symlink():
        raise ValueError("Deployment journal is outside the configured recovery folder.")
    if not _DEPLOYMENT_OPERATION_LOCK.acquire(blocking=False):
        raise RuntimeError("Wait for the current deployment operation before recovering.")
    try:
        manifest = _read_manifest(directory)
        if manifest.get("status") in ("completed", "rolled_back"):
            return f"Transaction is already {manifest['status']}."
        manifest["status"] = "recovery_in_progress"
        _atomic_json(directory / "manifest.json", manifest)
        errors = _rollback_manifest(directory, manifest)
        manifest["status"] = "rolled_back" if not errors else "recovery_required"
        manifest["diagnostics"] = errors
        _atomic_json(directory / "manifest.json", manifest)
        if errors:
            raise RuntimeError("; ".join(errors))
        if database is not None:
            database.reload()
            changed = database.refresh_deployed_ownership_signatures(persist=False)
            if changed:
                _journal_expected_database_rewrite(directory, manifest, database)
                database.save()
        return "Deployment transaction rolled back to its recorded pre-operation state."
    finally:
        _DEPLOYMENT_OPERATION_LOCK.release()
