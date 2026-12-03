import operator
import shutil
from pathlib import Path

from fastapi import APIRouter, Body, File, HTTPException, Query, UploadFile, status

from mealie.core.config import get_app_dirs
from mealie.core.root_logger import get_logger
from mealie.core.security import create_file_token
from mealie.pkgs.stats.fs_stats import pretty_size
from mealie.routes._base import BaseAdminController, controller
from mealie.routes._base.permissions import not_found
from mealie.schema.admin.backup import (
    AllBackups,
    BackupFile,
    BackupRestoreRequest,
    RestoreErrorKind,
    RestoreTaskOut,
    RestoreTaskStatus,
)
from mealie.schema.response.responses import ErrorResponse, FileTokenResponse, SuccessResponse
from mealie.services.backups_v2.restore_tasks import RestoreAlreadyRunning, RestoreTaskNotFound, RestoreTaskStore

logger = get_logger()
router = APIRouter(prefix="/backups")


@controller(router)
class AdminBackupController(BaseAdminController):
    @staticmethod
    def _retry_files(payload: BackupRestoreRequest | None) -> list[str] | None:
        if not payload:
            return None
        return payload.retry_files or payload.retry_paths

    def _backup_path(self, name: str) -> Path:
        backup_dir = get_app_dirs().BACKUP_DIR
        candidate = (backup_dir / name).resolve()
        if not candidate.is_relative_to(backup_dir.resolve()):
            raise HTTPException(status.HTTP_400_BAD_REQUEST)
        return candidate

    @router.get("", response_model=AllBackups)
    def get_all(self):
        app_dirs = get_app_dirs()
        imports = []
        for archive in app_dirs.BACKUP_DIR.glob("*.zip"):
            backup = BackupFile(
                name=archive.name, date=archive.stat().st_mtime, size=pretty_size(archive.stat().st_size)
            )
            imports.append(backup)

        templates = [template.name for template in app_dirs.TEMPLATE_DIR.glob("*.*")]
        imports.sort(key=operator.attrgetter("date"), reverse=True)

        return AllBackups(imports=imports, templates=templates)

    @router.post("", status_code=status.HTTP_201_CREATED, response_model=SuccessResponse)
    def create_one(self):
        from mealie.services.backups_v2.backup_v2 import BackupV2

        backup = BackupV2()

        try:
            backup.backup()
        except Exception as e:
            logger.exception(e)
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR) from e

        return SuccessResponse.respond("Backup created successfully")

    @router.get("/restore-tasks", response_model=list[RestoreTaskOut])
    def get_restore_tasks(self, include_completed: bool = True):
        """List restore tasks.

        Restore progress is stored outside the database so every admin sees the same state,
        even after the database has been replaced or the service has restarted.
        """
        return RestoreTaskStore(self.folders).list(include_completed=include_completed)

    @router.get("/restore-tasks/{task_id}", response_model=RestoreTaskOut)
    def get_restore_task(self, task_id: str):
        try:
            return RestoreTaskStore(self.folders).get(task_id)
        except RestoreTaskNotFound as e:
            raise not_found() from e

    @router.post("/restore-tasks/{task_id}/retry", response_model=RestoreTaskOut)
    def retry_restore_task(self, task_id: str, payload: BackupRestoreRequest | None = Body(default=None)):
        from mealie.services.backups_v2.backup_v2 import BackupV2

        store = RestoreTaskStore(self.folders)
        try:
            task = store.get(task_id)
        except RestoreTaskNotFound as e:
            raise not_found() from e

        if task.status == RestoreTaskStatus.in_progress:
            raise HTTPException(status.HTTP_409_CONFLICT, ErrorResponse.respond("This restore is still running"))

        backup = BackupV2()
        file = self._backup_path(task.backup_name)

        try:
            task = backup.restore(
                file,
                overwrite_existing=payload.overwrite_existing if payload else task.overwrite_existing,
                task_id=str(task.id),
                retry_files=self._retry_files(payload),
                store=store,
            )
            if task.error_kind == RestoreErrorKind.already_running:
                raise HTTPException(status.HTTP_409_CONFLICT, ErrorResponse.respond(task.message))
            return task
        except RestoreAlreadyRunning as e:
            raise HTTPException(status.HTTP_409_CONFLICT, ErrorResponse.respond(str(e))) from e

    # Aliases for clients that read the task as part of the restore resource itself.
    @router.get("/restores", response_model=list[RestoreTaskOut], include_in_schema=False)
    def get_restore_tasks_alias(self, include_completed: bool = True):
        return self.get_restore_tasks(include_completed)

    @router.get("/restores/{task_id}", response_model=RestoreTaskOut, include_in_schema=False)
    def get_restore_task_alias(self, task_id: str):
        return self.get_restore_task(task_id)

    @router.post("/restores/{task_id}/retry", response_model=RestoreTaskOut, include_in_schema=False)
    def retry_restore_task_alias(self, task_id: str, payload: BackupRestoreRequest | None = Body(default=None)):
        return self.retry_restore_task(task_id, payload)

    @router.get("/restore/{task_id}", response_model=RestoreTaskOut, include_in_schema=False)
    def get_restore_task_short_alias(self, task_id: str):
        return self.get_restore_task(task_id)

    @router.post("/restore/{task_id}/retry", response_model=RestoreTaskOut, include_in_schema=False)
    def retry_restore_task_short_alias(self, task_id: str, payload: BackupRestoreRequest | None = Body(default=None)):
        return self.retry_restore_task(task_id, payload)

    @router.get("/restore-jobs", response_model=list[RestoreTaskOut], include_in_schema=False)
    def get_restore_jobs_alias(self, include_completed: bool = True):
        return self.get_restore_tasks(include_completed)

    @router.get("/restore-jobs/{task_id}", response_model=RestoreTaskOut, include_in_schema=False)
    def get_restore_job_alias(self, task_id: str):
        return self.get_restore_task(task_id)

    @router.post("/restore-jobs/{task_id}/retry", response_model=RestoreTaskOut, include_in_schema=False)
    def retry_restore_job_alias(self, task_id: str, payload: BackupRestoreRequest | None = Body(default=None)):
        return self.retry_restore_task(task_id, payload)

    @router.get("/{file_name}/restore", response_model=RestoreTaskOut, include_in_schema=False)
    def get_latest_restore_for_file(self, file_name: str):
        tasks = [task for task in RestoreTaskStore(self.folders).list() if task.backup_name == file_name]
        if not tasks:
            raise not_found()
        return tasks[0]

    @router.get("/{file_name}", response_model=FileTokenResponse)
    def get_one(self, file_name: str):
        """Returns a token to download a file"""
        file = self._backup_path(file_name)

        if not file.exists():
            raise not_found()

        return FileTokenResponse.respond(create_file_token(file))

    @router.delete("/{file_name}", status_code=status.HTTP_200_OK, response_model=SuccessResponse)
    def delete_one(self, file_name: str):
        file = self._backup_path(file_name)

        if not file.is_file():
            raise HTTPException(status.HTTP_400_BAD_REQUEST)
        try:
            file.unlink()
        except Exception as e:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR) from e

        return SuccessResponse.respond(f"{file_name} has been deleted.")

    @router.post("/upload", response_model=SuccessResponse)
    def upload_one(self, archive: UploadFile = File(...)):
        """Upload a .zip File to later be imported into Mealie"""
        if "." not in archive.filename:
            raise HTTPException(status.HTTP_400_BAD_REQUEST)

        if archive.filename.split(".")[-1] != "zip":
            raise HTTPException(status.HTTP_400_BAD_REQUEST)

        name = Path(archive.filename).stem

        app_dirs = get_app_dirs()
        dest = app_dirs.BACKUP_DIR.joinpath(f"{name}.zip")

        if dest.resolve().parent != app_dirs.BACKUP_DIR.resolve():
            raise HTTPException(status.HTTP_400_BAD_REQUEST)

        with dest.open("wb") as buffer:
            shutil.copyfileobj(archive.file, buffer)

        if not dest.is_file():
            raise HTTPException(status.HTTP_400_BAD_REQUEST)
        return SuccessResponse.respond("Upload successful")

    @router.post("/{file_name}/restore", response_model=RestoreTaskOut)
    def import_one(
        self,
        file_name: str,
        payload: BackupRestoreRequest | None = Body(default=None),
        overwrite_existing: bool | None = Query(default=None),
    ):
        """Restore a backup.

        The returned task is written to disk after every file, so a second admin, a retry,
        or a restarted service sees the same progress and the same retryable file list.
        Existing files are never replaced silently; they become retryable conflicts unless
        ``overwrite_existing`` is explicitly requested.
        """
        from mealie.services.backups_v2.backup_v2 import BackupSchemaMismatch, BackupV2

        backup = BackupV2()
        store = RestoreTaskStore(self.folders)
        file = self._backup_path(file_name)

        requested_overwrite = payload.overwrite_existing if payload else False
        if overwrite_existing is not None:
            requested_overwrite = overwrite_existing

        try:
            task = backup.restore(
                file,
                overwrite_existing=requested_overwrite,
                retry_files=self._retry_files(payload),
                store=store,
            )
            if task.error_kind == RestoreErrorKind.already_running:
                raise HTTPException(status.HTTP_409_CONFLICT, ErrorResponse.respond(task.message))
            return task
        except BackupSchemaMismatch as e:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                ErrorResponse.respond("database backup schema version does not match current database"),
            ) from e
        except RestoreAlreadyRunning as e:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                ErrorResponse.respond(str(e)),
            ) from e
