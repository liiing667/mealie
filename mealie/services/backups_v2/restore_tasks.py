import contextlib
import json
import os
import shutil
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mealie.core.config import get_app_dirs
from mealie.core.settings.directories import AppDirectories
from mealie.schema.admin.backup import (
    RestoreErrorKind,
    RestoreFileResult,
    RestoreFileStatus,
    RestoreTaskOut,
    RestoreTaskStatus,
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Mealie is deployed on Unix, but keep local dev portable
    fcntl = None  # type: ignore[assignment]


class RestoreTaskNotFound(Exception): ...


class RestoreAlreadyRunning(Exception): ...


_THREAD_LOCK = threading.RLock()
_TASK_THREAD_LOCKS: dict[str, Any] = {}


def _now() -> datetime:
    return datetime.now(UTC)


class RestoreTaskStore:
    """Durable, cross-process restore task state.

    Restore replaces the database, so progress cannot live in the database. Instead the
    task files live next to the backups, which are deliberately excluded from every backup.
    Writes are atomic and guarded by an advisory file lock so a retry, a restarted service,
    or a second admin can all observe the same state.
    """

    def __init__(self, directories: AppDirectories | None = None) -> None:
        self.directories = directories or get_app_dirs()
        self.root = self.directories.BACKUP_DIR.joinpath(".restore")
        self.tasks_dir = self.root.joinpath("tasks")
        self.transactions_dir = self.root.joinpath("transactions")
        self.locks_dir = self.root.joinpath("locks")

        for directory in (self.root, self.tasks_dir, self.transactions_dir, self.locks_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def task_path(self, task_id: str) -> Path:
        # Task ids come from URL paths; only use the final component so a crafted id cannot
        # escape the restore task directory.
        return self.tasks_dir.joinpath(f"{Path(str(task_id)).name}.json")

    def transaction_dir(self, task_id: str) -> Path:
        return self.transactions_dir.joinpath(Path(str(task_id)).name)

    @contextlib.contextmanager
    def _file_lock(self, name: str) -> Iterator[None]:
        path = self.locks_dir.joinpath(f"{name}.lock")
        with path.open("a+") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Prevent two restores from mutating the data directory at the same time."""
        with _THREAD_LOCK:
            with self._file_lock("restore"):
                yield

    @contextlib.contextmanager
    def exclusive_nonblocking(self) -> Iterator[None]:
        if not _THREAD_LOCK.acquire(blocking=False):
            raise RestoreAlreadyRunning("another backup restore is already running")

        try:
            path = self.locks_dir.joinpath("restore.lock")
            with path.open("a+") as lock_file:
                acquired = False
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                    except BlockingIOError:
                        acquired = False
                else:
                    acquired = True

                if not acquired:
                    raise RestoreAlreadyRunning("another backup restore is already running")
                try:
                    yield
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            _THREAD_LOCK.release()

    def _task_lock(self, task_id: str) -> Any:
        with _THREAD_LOCK:
            return _TASK_THREAD_LOCKS.setdefault(task_id, threading.Lock())

    def create(self, backup_name: str, *, overwrite_existing: bool = False) -> RestoreTaskOut:
        task = RestoreTaskOut(
            id=uuid.uuid4(),
            backup_name=backup_name,
            status=RestoreTaskStatus.pending,
            overwrite_existing=overwrite_existing,
        )
        self.save(task)
        return task

    def get(self, task_id: str) -> RestoreTaskOut:
        path = self.task_path(task_id)
        if not path.is_file():
            raise RestoreTaskNotFound(task_id)

        with path.open() as task_file:
            return RestoreTaskOut.model_validate(json.load(task_file))

    def get_optional(self, task_id: str) -> RestoreTaskOut | None:
        try:
            return self.get(task_id)
        except RestoreTaskNotFound:
            return None

    def save(self, task: RestoreTaskOut) -> RestoreTaskOut:
        task.updated_at = _now()
        self._recount(task)
        path = self.task_path(str(task.id))
        path.parent.mkdir(parents=True, exist_ok=True)

        temp_path = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with temp_path.open("w") as task_file:
            json.dump(task.model_dump(mode="json"), task_file, indent=2, sort_keys=True)
            task_file.flush()
            os.fsync(task_file.fileno())
        os.replace(temp_path, path)
        return task

    def update(self, task: RestoreTaskOut) -> RestoreTaskOut:
        with self._task_lock(str(task.id)):
            latest = self.get_optional(str(task.id))
            if latest is None:
                return self.save(task)

            # Keep fields a concurrent reader may care about in sync, but never let an older
            # status overwrite a terminal one.
            if latest.status in {
                RestoreTaskStatus.success,
                RestoreTaskStatus.partial,
                RestoreTaskStatus.failure,
                RestoreTaskStatus.interrupted,
            } and task.status not in {RestoreTaskStatus.pending, RestoreTaskStatus.in_progress}:
                task.updated_at = _now()
            return self.save(task)

    def list(self, *, include_completed: bool = True) -> list[RestoreTaskOut]:
        tasks: list[RestoreTaskOut] = []
        for path in sorted(self.tasks_dir.glob("*.json")):
            try:
                task = RestoreTaskOut.model_validate(json.loads(path.read_text()))
            except Exception:
                continue
            if not include_completed and task.status not in {
                RestoreTaskStatus.success,
                RestoreTaskStatus.partial,
                RestoreTaskStatus.failure,
                RestoreTaskStatus.interrupted,
            }:
                tasks.append(task)
            elif include_completed:
                tasks.append(task)
        tasks.sort(key=lambda item: item.created_at, reverse=True)
        return tasks

    def recover_interrupted(self) -> list[RestoreTaskOut]:
        """Roll back and mark restore jobs that died with the process.

        A job that was still in progress can never be shown as successful. On startup we
        restore the snapshotted files and database, then expose the task as interrupted
        with a retryable file list.
        """
        recovered: list[RestoreTaskOut] = []
        for task in self.list():
            if task.status != RestoreTaskStatus.in_progress:
                continue

            transaction_dir = self.transaction_dir(str(task.id))
            self._rollback_transaction_files(transaction_dir, task)
            database_rolled_back = self._rollback_transaction_database(transaction_dir)

            for file in task.files:
                if file.status in {RestoreFileStatus.restored, RestoreFileStatus.overwritten}:
                    file.status = RestoreFileStatus.rolled_back
                if file.status == RestoreFileStatus.failed:
                    file.retryable = True

            task.status = RestoreTaskStatus.interrupted
            task.error = True
            task.success = False
            task.error_kind = RestoreErrorKind.interrupted
            task.message = "restore was interrupted before it completed"
            task.exception = "the service stopped while this restore was running"
            task.completed_at = _now()
            task.rollback_performed = database_rolled_back or bool(task.files)
            task.retryable_files = self._retryable_files(task)
            self.save(task)

            # Only remove the transaction after the task state is safely persisted.
            if transaction_dir.is_dir():
                shutil.rmtree(transaction_dir, ignore_errors=True)
            recovered.append(task)
        return recovered

    def _rollback_transaction_files(self, transaction_dir: Path, task: RestoreTaskOut) -> None:
        manifest_path = transaction_dir.joinpath("manifest.json")
        if not manifest_path.is_file():
            # No journal: only files that were newly created can be removed safely. Overwritten
            # originals cannot be reconstructed, so they are left in place and reported below.
            for file in task.files:
                if file.status != RestoreFileStatus.restored:
                    continue
                target = self.directories.DATA_DIR.joinpath(*Path(file.path).parts)
                try:
                    if target.is_file():
                        target.unlink()
                except Exception:
                    continue
            return

        try:
            manifest = json.loads(manifest_path.read_text())
        except Exception:
            return

        originals_dir = transaction_dir.joinpath("originals")
        for entry in manifest.get("files", []):
            relative_path = entry.get("path")
            target = Path(entry.get("target", ""))
            if not relative_path or not target:
                continue

            try:
                if entry.get("existed"):
                    original = originals_dir.joinpath(*Path(relative_path).parts)
                    if original.is_file():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(original, target)
                elif target.exists():
                    target.unlink()
            except Exception:
                continue

    def _rollback_transaction_database(self, transaction_dir: Path) -> bool:
        snapshot_path = transaction_dir.joinpath("database-before.json")
        if not snapshot_path.is_file():
            return False

        try:
            from mealie.core.config import get_app_settings
            from mealie.services.backups_v2.alchemy_exporter import AlchemyExporter

            snapshot = json.loads(snapshot_path.read_text())
            exporter = AlchemyExporter(get_app_settings().DB_URL)  # type: ignore[arg-type]
            exporter.drop_all()
            exporter.restore(snapshot)
            exporter.engine.dispose()
            return True
        except Exception:
            return False

    @staticmethod
    def _retryable_files(task: RestoreTaskOut) -> list[str]:
        return sorted(
            file.path
            for file in task.files
            if file.retryable
            or file.status
            in {
                RestoreFileStatus.pending,
                RestoreFileStatus.failed,
                RestoreFileStatus.conflict,
                RestoreFileStatus.rolled_back,
            }
        )

    @staticmethod
    def _recount(task: RestoreTaskOut) -> None:
        task.total_files = len(task.files)
        task.completed_files = sum(
            1
            for file in task.files
            if file.status in {RestoreFileStatus.restored, RestoreFileStatus.overwritten, RestoreFileStatus.unchanged}
        )
        task.failed_files = sum(
            1 for file in task.files if file.status in {RestoreFileStatus.failed, RestoreFileStatus.rolled_back}
        )
        task.skipped_files = sum(1 for file in task.files if file.status == RestoreFileStatus.conflict)
        task.retryable_files = RestoreTaskStore._retryable_files(task)
        if task.total_files:
            processed = task.completed_files + task.failed_files + task.skipped_files
            task.progress = round(processed / task.total_files * 100, 2)
        else:
            task.progress = 0.0

        # A task may only be called successful when every single file was restored and no
        # retryable work is left behind. Conflicting files deliberately produce partial.
        if task.status == RestoreTaskStatus.success and (
            task.failed_files or task.skipped_files or task.retryable_files
        ):
            task.status = RestoreTaskStatus.partial

        task.success = task.status == RestoreTaskStatus.success
        task.finished = task.status in {
            RestoreTaskStatus.success,
            RestoreTaskStatus.partial,
            RestoreTaskStatus.failure,
            RestoreTaskStatus.interrupted,
        }
        task.error = task.status in {
            RestoreTaskStatus.partial,
            RestoreTaskStatus.failure,
            RestoreTaskStatus.interrupted,
        }

    def reset_files_for_retry(
        self, task: RestoreTaskOut, retry_files: list[str] | None = None
    ) -> list[RestoreFileResult]:
        requested = set(retry_files or task.retryable_files)
        selected: list[RestoreFileResult] = []
        for file in task.files:
            if not requested or file.path in requested:
                if file.status in {
                    RestoreFileStatus.conflict,
                    RestoreFileStatus.failed,
                    RestoreFileStatus.rolled_back,
                }:
                    file.status = RestoreFileStatus.pending
                    file.retryable = False
                    file.message = ""
                    file.exception = ""
                    file.success = False
                selected.append(file)
        task.status = RestoreTaskStatus.pending
        task.error = False
        task.success = False
        task.error_kind = None
        task.message = ""
        task.exception = ""
        task.completed_at = None
        task.rollback_performed = False
        return selected
