import copy
import datetime
import errno
import filecmp
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

from mealie.core.config import get_app_settings
from mealie.core.settings.static import APP_VERSION
from mealie.schema.admin.backup import (
    RestoreErrorKind,
    RestoreFileResult,
    RestoreFileStatus,
    RestoreTaskOut,
    RestoreTaskStatus,
)
from mealie.services._base_service import BaseService
from mealie.services.backups_v2.alchemy_exporter import AlchemyExporter
from mealie.services.backups_v2.backup_file import (
    BackupArchiveError,
    BackupContents,
    BackupError,
    BackupFile,
    BackupValidationError,
)
from mealie.services.backups_v2.restore_tasks import RestoreAlreadyRunning, RestoreTaskStore


class BackupSchemaMismatch(Exception): ...


class RestoreTaskError(Exception):
    """A restore failed before there was a task record to attach the failure to."""

    def __init__(self, message: str, *, error_kind: RestoreErrorKind) -> None:
        super().__init__(message)
        self.error_kind = error_kind


BackupRestoreError = RestoreTaskError


@dataclass
class _RestoreFilePlan:
    source: Path
    relative_path: str
    target: Path
    result: RestoreFileResult
    should_write: bool


class BackupV2(BaseService):
    EXCLUDE_DIRS = {"backups", ".temp"}
    EXCLUDE_FILES = {"mealie.db"}
    EXCLUDE_FILES_REGEX = {re.compile(r"^mealie\.log(?:\.\d+)?$")}
    EXCLUDE_EXTENTIONS = {".zip"}

    RESTORE_FILES = {".secret"}

    def __init__(self, db_url: str | None = None) -> None:
        super().__init__()

        # type - one of these has to be a string
        self.db_url: str = db_url or self.settings.DB_URL  # type: ignore

        self.db_exporter = AlchemyExporter(self.db_url)
        self._active_plans: list[_RestoreFilePlan] | None = None
        self._active_task: RestoreTaskOut | None = None
        self._active_store: RestoreTaskStore | None = None

    def _sqlite(self) -> None:
        db_file = self.settings.DB_URL.removeprefix("sqlite:///")  # type: ignore

        # Create a backup of the SQLite database
        timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y.%m.%d")
        shutil.copy(db_file, self.directories.DATA_DIR.joinpath(f"mealie_{timestamp}.bak.db"))

    def _postgres(self) -> None:
        pass

    def backup(self) -> Path:
        # sourcery skip: merge-nested-ifs, reintroduce-else, remove-redundant-continue
        timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y.%m.%d.%H.%M.%S")
        short_hash = self.settings.GIT_COMMIT_HASH[:7]

        if APP_VERSION == "develop":
            backup_name = f"mealie_dev-{short_hash}_{timestamp}.zip"
        elif APP_VERSION == "nightly":
            backup_name = f"mealie_nightly-{short_hash}_{timestamp}.zip"
        else:
            backup_name = f"mealie_{APP_VERSION}_{timestamp}.zip"

        backup_file = self.directories.BACKUP_DIR / backup_name

        database_json = self.db_exporter.dump()

        with ZipFile(backup_file, "w") as zip_file:
            zip_file.writestr("database.json", json.dumps(database_json))

            for data_file in self.directories.DATA_DIR.glob("**/*"):
                if data_file.name in self.EXCLUDE_FILES:
                    continue

                if any(pattern.search(data_file.name) for pattern in self.EXCLUDE_FILES_REGEX):
                    continue

                if data_file.is_file() and data_file.suffix not in self.EXCLUDE_EXTENTIONS:
                    relative = data_file.relative_to(self.directories.DATA_DIR)
                    if relative.parts and relative.parts[0] in self.EXCLUDE_DIRS:
                        continue

                    zip_file.write(data_file, f"data/{relative}")

        return backup_file

    def _ensure_directory(self, directory: Path, task: RestoreTaskOut) -> None:
        if directory.is_dir():
            return

        missing: list[Path] = []
        cursor = directory
        while not cursor.exists():
            missing.append(cursor)
            cursor = cursor.parent

        directory.mkdir(parents=True, exist_ok=True)
        for created in reversed(missing):
            if str(created) not in task.directories_created:
                task.directories_created.append(str(created))

    @staticmethod
    def _iter_backup_files(data_path: Path) -> list[Path]:
        files: list[Path] = []
        for path in sorted(data_path.rglob("*")):
            if not path.is_file():
                continue

            relative = path.relative_to(data_path)
            if ".." in relative.parts:
                raise RestoreTaskError(
                    f"backup contains an unsafe data path: {relative}", error_kind=RestoreErrorKind.invalid_backup
                )

            files.append(path)
        return files

    def _build_file_plan(
        self,
        data_path: Path,
        task: RestoreTaskOut,
        retry_files: list[str] | None,
    ) -> list[_RestoreFilePlan]:
        self._ensure_directory(self.directories.DATA_DIR, task)

        previous = {file.path: file for file in task.files}
        retry_set = set(retry_files) if retry_files else None
        plans: list[_RestoreFilePlan] = []

        for source in self._iter_backup_files(data_path):
            relative_path = source.relative_to(data_path).as_posix()
            target = self.directories.DATA_DIR.joinpath(*Path(relative_path).parts)
            target_existed = target.exists()
            old_result = previous.get(relative_path)
            size = source.stat().st_size

            if Path(relative_path).parts[0] in self.EXCLUDE_DIRS or source.name in self.EXCLUDE_FILES:
                plans.append(
                    _RestoreFilePlan(
                        source=source,
                        relative_path=relative_path,
                        target=target,
                        result=RestoreFileResult(
                            path=relative_path,
                            status=RestoreFileStatus.conflict,
                            retryable=False,
                            message="backup may not modify Mealie's internal backup/temp directories",
                            size=size,
                            target_existed=target_existed,
                        ),
                        should_write=False,
                    )
                )
                continue

            if retry_set is not None and relative_path not in retry_set:
                if old_result:
                    plans.append(
                        _RestoreFilePlan(
                            source=source,
                            relative_path=relative_path,
                            target=target,
                            result=old_result.model_copy(update={"size": size}),
                            should_write=False,
                        )
                    )
                continue

            if (
                old_result
                and old_result.status in {RestoreFileStatus.restored, RestoreFileStatus.overwritten}
                and target_existed
            ):
                result = old_result.model_copy(update={"size": size})
                plans.append(
                    _RestoreFilePlan(
                        source=source,
                        relative_path=relative_path,
                        target=target,
                        result=result,
                        should_write=False,
                    )
                )
                continue

            if target.exists() and target.is_dir():
                result = RestoreFileResult(
                    path=relative_path,
                    status=RestoreFileStatus.conflict,
                    retryable=True,
                    message="target path is a directory, not a file",
                    size=size,
                    target_existed=True,
                )
                plans.append(
                    _RestoreFilePlan(
                        source=source,
                        relative_path=relative_path,
                        target=target,
                        result=result,
                        should_write=False,
                    )
                )
                continue

            if target_existed and not task.overwrite_existing:
                try:
                    unchanged = filecmp.cmp(source, target, shallow=False)
                except PermissionError:
                    raise
                except Exception:
                    unchanged = False

                if unchanged:
                    result = RestoreFileResult(
                        path=relative_path,
                        status=RestoreFileStatus.unchanged,
                        message="existing file already matches the backup",
                        size=size,
                        target_existed=True,
                        success=True,
                    )
                    plans.append(
                        _RestoreFilePlan(
                            source=source,
                            relative_path=relative_path,
                            target=target,
                            result=result,
                            should_write=False,
                        )
                    )
                    continue

                result = RestoreFileResult(
                    path=relative_path,
                    status=RestoreFileStatus.conflict,
                    retryable=True,
                    message="target file already exists and overwrite was not explicitly requested",
                    size=size,
                    target_existed=True,
                )
                plans.append(
                    _RestoreFilePlan(
                        source=source,
                        relative_path=relative_path,
                        target=target,
                        result=result,
                        should_write=False,
                    )
                )
                continue

            result = RestoreFileResult(
                path=relative_path,
                status=RestoreFileStatus.pending,
                size=size,
                target_existed=target_existed,
            )
            # Create missing parent directories before the database is touched; a
            # permission problem here is then reportable without a half-done restore.
            self._ensure_directory(target.parent, task)
            plans.append(
                _RestoreFilePlan(
                    source=source,
                    relative_path=relative_path,
                    target=target,
                    result=result,
                    should_write=True,
                )
            )

        return plans

    def _write_transaction_manifest(self, plans: list[_RestoreFilePlan], transaction_dir: Path) -> Path:
        originals_dir = transaction_dir.joinpath("originals")
        originals_dir.mkdir(parents=True, exist_ok=True)

        entries: list[dict] = []
        for plan in plans:
            if not plan.should_write:
                continue

            original: str | None = None
            existed = plan.target.is_file()
            if existed:
                original = plan.relative_path
                snapshot = originals_dir.joinpath(*Path(plan.relative_path).parts)
                snapshot.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(plan.target, snapshot)

            entries.append(
                {
                    "path": plan.relative_path,
                    "target": str(plan.target),
                    "existed": existed,
                    "original": original,
                }
            )

        manifest_path = transaction_dir.joinpath("manifest.json")
        temp_path = manifest_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with temp_path.open("w") as manifest_file:
            json.dump({"files": entries}, manifest_file, indent=2)
            manifest_file.flush()
            os.fsync(manifest_file.fileno())
        os.replace(temp_path, manifest_path)
        return manifest_path

    def _copy_data(self, data_path: Path, overwrite_existing: bool = False) -> list[RestoreFileResult]:
        """Restore only the data directory, without touching the database.

        Kept as a small, explicit entry point for callers that already have validated backup
        contents. The full :meth:`restore` flow wraps this in the same transaction and task
        persistence used by the HTTP endpoint.
        """
        plans = self._active_plans
        task = self._active_task
        store = self._active_store
        if plans is not None and task is not None and store is not None:
            task.overwrite_existing = task.overwrite_existing or overwrite_existing
            self._apply_file_plan(plans, task, store)
            return task.files

        store = store or RestoreTaskStore(self.directories)
        task = task or store.create(data_path.parent.name or "data", overwrite_existing=overwrite_existing)
        task.status = RestoreTaskStatus.in_progress
        task.started_at = datetime.datetime.now(datetime.UTC)
        transaction_dir = store.transaction_dir(str(task.id))
        transaction_dir.mkdir(parents=True, exist_ok=True)

        plans = plans or self._build_file_plan(data_path, task, None)
        task.files = [plan.result for plan in plans]
        store.save(task)
        self._write_transaction_manifest(plans, transaction_dir)

        try:
            self._apply_file_plan(plans, task, store)
            task.status = RestoreTaskStatus.partial if task.retryable_files else RestoreTaskStatus.success
            task.completed_at = datetime.datetime.now(datetime.UTC)
            store.save(task)
            shutil.rmtree(transaction_dir, ignore_errors=True)

            # A restored .secret changes AppSettings, so the cached singleton is stale.
            self.logger.info("invalidating appsettings cache")
            get_app_settings.cache_clear()
            self.settings = get_app_settings()
            return task.files
        except Exception as exc:
            self.logger.exception("data directory restore failed: %s", exc)
            self._rollback_files(transaction_dir, task)
            task.status = RestoreTaskStatus.failure
            task.error = True
            task.success = False
            task.error_kind = self._error_kind(exc, "files")
            task.message = str(exc)
            task.exception = repr(exc)
            task.completed_at = datetime.datetime.now(datetime.UTC)
            task.rollback_performed = True
            store.save(task)
            return task.files

    def _rollback_files(self, transaction_dir: Path, task: RestoreTaskOut) -> None:
        manifest_path = transaction_dir.joinpath("manifest.json")
        if not manifest_path.is_file():
            return

        try:
            manifest = json.loads(manifest_path.read_text())
        except Exception as e:
            self.logger.error("could not read restore rollback manifest: %s", e)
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
            except Exception as e:
                self.logger.error("could not roll back restored file '%s': %s", relative_path, e)

        for file in task.files:
            if file.status in {RestoreFileStatus.restored, RestoreFileStatus.overwritten, RestoreFileStatus.failed}:
                file.status = RestoreFileStatus.rolled_back
                file.retryable = True
                file.success = False

    def _copy_file_atomically(self, plan: _RestoreFilePlan, task: RestoreTaskOut) -> None:
        self._ensure_directory(plan.target.parent, task)

        temp_target = plan.target.with_name(f".{plan.target.name}.{uuid.uuid4().hex}.restore")
        try:
            shutil.copy2(plan.source, temp_target)
            os.replace(temp_target, plan.target)
        finally:
            if temp_target.exists():
                temp_target.unlink()

        plan.result.status = RestoreFileStatus.overwritten if plan.result.target_existed else RestoreFileStatus.restored
        plan.result.message = (
            "existing file was explicitly replaced" if plan.result.target_existed else "file restored"
        )
        plan.result.exception = ""
        plan.result.success = True

    def _apply_file_plan(
        self,
        plans: list[_RestoreFilePlan],
        task: RestoreTaskOut,
        store: RestoreTaskStore,
    ) -> None:
        task.files = [plan.result for plan in plans]
        store.save(task)

        for plan in plans:
            if not plan.should_write:
                continue

            task.heartbeat_at = datetime.datetime.now(datetime.UTC)
            try:
                self._copy_file_atomically(plan, task)
            except Exception as e:
                plan.result.status = RestoreFileStatus.failed
                plan.result.retryable = True
                plan.result.message = "failed to restore file"
                plan.result.exception = str(e)
                plan.result.success = False
                store.save(task)
                raise
            finally:
                task.heartbeat_at = datetime.datetime.now(datetime.UTC)

            # Persist after every file so a second admin, a retry, and a restarted service
            # all see exactly the same per-file progress.
            store.save(task)

    def _dump_database(self, transaction_dir: Path) -> Path:
        snapshot = self.db_exporter.dump()

        snapshot_path = transaction_dir.joinpath("database-before.json")
        temp_path = snapshot_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        with temp_path.open("w") as snapshot_file:
            json.dump(snapshot, snapshot_file)
            snapshot_file.flush()
            os.fsync(snapshot_file.fileno())
        os.replace(temp_path, snapshot_path)
        return snapshot_path

    def _rollback_database(self, snapshot_path: Path | None) -> bool:
        if not snapshot_path or not snapshot_path.is_file():
            return False

        try:
            snapshot = json.loads(snapshot_path.read_text())
            exporter = AlchemyExporter(self.db_url)
            exporter.drop_all()
            exporter.restore(copy.deepcopy(snapshot))
            exporter.engine.dispose()
            return True
        except Exception:
            self.logger.exception("could not roll the database back after a failed restore")
            return False

    def _restore_database(self, database_json: dict, transaction_dir: Path) -> Path:
        # Snapshot first: if we cannot capture the current database we must not drop it.
        snapshot_path = self._dump_database(transaction_dir)

        if self.settings.DB_ENGINE == "sqlite":
            self._sqlite()
        elif self.settings.DB_ENGINE == "postgres":
            self._postgres()

        self.logger.info("dropping all database tables")
        self.db_exporter.drop_all()

        self.logger.info("importing database tables")
        self.db_exporter.restore(copy.deepcopy(database_json))
        self.logger.info("database tables imported successfully")
        return snapshot_path

    @staticmethod
    def _error_kind(exc: Exception, phase: str) -> RestoreErrorKind:
        if isinstance(exc, BackupValidationError):
            return RestoreErrorKind(exc.error_kind)
        if isinstance(exc, BackupArchiveError):
            return RestoreErrorKind.corrupt_backup
        if isinstance(exc, RestoreTaskError):
            return exc.error_kind
        if isinstance(exc, PermissionError):
            return RestoreErrorKind.permission_denied
        if isinstance(exc, OSError) and exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
            return RestoreErrorKind.permission_denied
        if isinstance(exc, OSError) and exc.errno in {errno.EEXIST, errno.EISDIR, errno.ENOTDIR, errno.ENOSPC}:
            return RestoreErrorKind.filesystem_error
        if isinstance(exc, FileNotFoundError):
            return RestoreErrorKind.missing_data_directory
        if phase == "database":
            return RestoreErrorKind.database_error
        if phase == "files":
            return RestoreErrorKind.filesystem_error
        return RestoreErrorKind.unknown

    def _finish_failure(
        self,
        task: RestoreTaskOut,
        store: RestoreTaskStore,
        *,
        exc: Exception,
        error_kind: RestoreErrorKind,
        transaction_dir: Path | None,
        database_snapshot: Path | None,
        database_touched: bool,
        files_touched: bool,
    ) -> RestoreTaskOut:
        rollback_performed = False
        if files_touched and transaction_dir:
            self._rollback_files(transaction_dir, task)
            rollback_performed = True

        database_rolled_back = False
        if database_touched:
            database_rolled_back = self._rollback_database(database_snapshot)
            rollback_performed = database_rolled_back or rollback_performed

        task.status = RestoreTaskStatus.failure
        task.error = True
        task.success = False
        task.error_kind = error_kind
        task.message = str(exc) or "restore failed"
        if database_touched and not database_rolled_back:
            task.message = f"{task.message} (database rollback failed)"
        task.exception = repr(exc)
        task.completed_at = datetime.datetime.now(datetime.UTC)
        task.rollback_performed = rollback_performed
        task.database_restored = False
        store.save(task)

        if transaction_dir and transaction_dir.is_dir() and rollback_performed:
            shutil.rmtree(transaction_dir, ignore_errors=True)
        return task

    def _execute_restore(
        self,
        backup_path: Path,
        task: RestoreTaskOut,
        store: RestoreTaskStore,
        retry_files: list[str] | None,
    ) -> RestoreTaskOut:
        transaction_dir = store.transaction_dir(str(task.id))
        if transaction_dir.exists():
            shutil.rmtree(transaction_dir, ignore_errors=True)
        transaction_dir.mkdir(parents=True, exist_ok=True)

        phase = "validation"
        database_snapshot: Path | None = None
        database_touched = False
        files_touched = False

        try:
            self.logger.info("initializing backup restore")

            if not backup_path.is_file():
                raise RestoreTaskError(
                    f"backup file does not exist: {backup_path.name}", error_kind=RestoreErrorKind.invalid_backup
                )

            with BackupFile(backup_path) as contents:
                self._validate_contents(contents)
                database_json = copy.deepcopy(contents.read_tables())

                plans = self._build_file_plan(contents.data_directory, task, retry_files)
                task.files = [plan.result for plan in plans]
                store.save(task)

                self._write_transaction_manifest(plans, transaction_dir)

                phase = "database"
                database_touched = True
                database_snapshot = self._restore_database(database_json, transaction_dir)
                task.database_restored = True
                task.heartbeat_at = datetime.datetime.now(datetime.UTC)
                store.save(task)

                phase = "files"
                files_touched = True
                self._active_plans = plans
                self._active_task = task
                self._active_store = store
                try:
                    self._copy_data(contents.data_directory)
                finally:
                    self._active_plans = None
                    self._active_task = None
                    self._active_store = None

            # Restoring .secret changes authentication/session secrets, so drop the cached
            # settings object regardless of whether we replaced or skipped the file.
            self.logger.info("invalidating appsettings cache")
            get_app_settings.cache_clear()
            self.settings = get_app_settings()

            if task.retryable_files:
                task.status = RestoreTaskStatus.partial
                task.message = (
                    f"database restored, but {len(task.retryable_files)} file(s) could not be restored safely"
                )
            else:
                task.status = RestoreTaskStatus.success
                task.message = "Restore successful"

            task.completed_at = datetime.datetime.now(datetime.UTC)
            task.database_restored = True
            store.save(task)

            shutil.rmtree(transaction_dir, ignore_errors=True)
            self.logger.info("backup restore complete")
            return task
        except RestoreAlreadyRunning:
            raise
        except Exception as exc:
            self.logger.exception("backup restore failed: %s", exc)
            return self._finish_failure(
                task,
                store,
                exc=exc,
                error_kind=self._error_kind(exc, phase),
                transaction_dir=transaction_dir,
                database_snapshot=database_snapshot,
                database_touched=database_touched,
                files_touched=files_touched,
            )

    def _validate_contents(self, contents: BackupContents) -> None:
        try:
            contents.validate_or_raise()
        except BackupError:
            raise
        except PermissionError:
            raise
        except Exception as e:
            raise BackupValidationError(f"backup could not be validated: {e}", error_kind="invalid_backup") from e

    def restore(
        self,
        backup_path: Path,
        overwrite_existing: bool = False,
        *,
        overwrite: bool | None = None,
        task_id: str | None = None,
        retry_files: list[str] | None = None,
        store: RestoreTaskStore | None = None,
    ) -> RestoreTaskOut:
        """Restore a backup and return the shared, per-file restore task.

        ``overwrite_existing`` defaults to False: an existing file is reported as a
        retryable conflict rather than silently replaced. Callers can explicitly opt in
        to replacing files, in which case every replacement is recorded per file and the
        old content is snapshotted until the restore finishes.
        """
        store = store or RestoreTaskStore(self.directories)
        if overwrite is not None:
            overwrite_existing = overwrite

        task = store.get(task_id) if task_id else store.create(backup_path.name, overwrite_existing=overwrite_existing)
        if task.status == RestoreTaskStatus.in_progress:
            raise RestoreAlreadyRunning(f"restore task {task.id} is already running")

        if task_id:
            store.reset_files_for_retry(task, retry_files)

        task.backup_name = backup_path.name
        task.overwrite_existing = overwrite_existing or task.overwrite_existing
        task.status = RestoreTaskStatus.in_progress
        task.error = False
        task.success = False
        task.error_kind = None
        task.message = ""
        task.exception = ""
        task.completed_at = None
        task.rollback_performed = False
        task.attempts += 1
        task.started_at = datetime.datetime.now(datetime.UTC)
        task.heartbeat_at = task.started_at
        store.save(task)

        try:
            with store.exclusive_nonblocking():
                return self._execute_restore(backup_path, task, store, retry_files)
        except RestoreAlreadyRunning as exc:
            task.status = RestoreTaskStatus.failure
            task.error = True
            task.success = False
            task.error_kind = RestoreErrorKind.already_running
            task.message = str(exc)
            task.exception = repr(exc)
            task.completed_at = datetime.datetime.now(datetime.UTC)
            store.save(task)
            return task

    def get_restore_task(self, task_id: str) -> RestoreTaskOut:
        """Read the persisted progress for a restore task, from any process."""
        return RestoreTaskStore(self.directories).get(task_id)

    def get_restore_tasks(self) -> list[RestoreTaskOut]:
        return RestoreTaskStore(self.directories).list()

    def list_restore_tasks(self) -> list[RestoreTaskOut]:
        return self.get_restore_tasks()

    def retry_restore(
        self,
        task_id: str,
        *,
        overwrite_existing: bool | None = None,
        retry_files: list[str] | None = None,
    ) -> RestoreTaskOut:
        store = RestoreTaskStore(self.directories)
        task = store.get(task_id)
        return self.restore(
            self.directories.BACKUP_DIR.joinpath(task.backup_name),
            overwrite_existing=task.overwrite_existing if overwrite_existing is None else overwrite_existing,
            task_id=str(task.id),
            retry_files=retry_files,
            store=store,
        )

    def retry(self, task_id: str, **kwargs) -> RestoreTaskOut:
        return self.retry_restore(task_id, **kwargs)
