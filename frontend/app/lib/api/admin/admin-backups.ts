import { BaseAPI } from "../base/base-clients";
import type { AllBackups } from "~/lib/api/types/admin";
import type { ErrorResponse, FileTokenResponse, SuccessResponse } from "~/lib/api/types/response";

const prefix = "/api";

export type RestoreTaskStatus = "pending" | "in-progress" | "success" | "partial" | "failure" | "interrupted";

export interface RestoreFileResult {
  path: string;
  status: string;
  retryable: boolean;
  message: string;
  exception: string;
  success: boolean;
  size?: number | null;
  targetExisted: boolean;
}

export interface RestoreTaskResponse {
  id: string;
  backupName: string;
  status: RestoreTaskStatus;
  errorKind?: string | null;
  message: string;
  exception: string;
  error: boolean;
  success: boolean;
  totalFiles: number;
  completedFiles: number;
  failedFiles: number;
  skippedFiles: number;
  progress: number;
  finished: boolean;
  files: RestoreFileResult[];
  retryableFiles: string[];
  directoriesCreated: string[];
  overwriteExisting: boolean;
  rollbackPerformed: boolean;
  databaseRestored: boolean;
  attempts: number;
}

const routes = {
  base: `${prefix}/admin/backups`,
  item: (name: string) => `${prefix}/admin/backups/${name}`,
  restore: (name: string) => `${prefix}/admin/backups/${name}/restore`,
  restoreTasks: `${prefix}/admin/backups/restore-tasks`,
  restoreTask: (taskId: string) => `${prefix}/admin/backups/restore-tasks/${taskId}`,
  retryRestore: (taskId: string) => `${prefix}/admin/backups/restore-tasks/${taskId}/retry`,
};

export class AdminBackupsApi extends BaseAPI {
  async getAll() {
    return await this.requests.get<AllBackups>(routes.base);
  }

  async create() {
    return await this.requests.post<SuccessResponse | ErrorResponse>(routes.base, {});
  }

  async get(fileName: string) {
    return await this.requests.get<FileTokenResponse>(routes.item(fileName));
  }

  async delete(fileName: string) {
    return await this.requests.delete<SuccessResponse | ErrorResponse>(routes.item(fileName));
  }

  async restore(fileName: string, options: { overwriteExisting?: boolean } = {}) {
    return await this.requests.post<RestoreTaskResponse | ErrorResponse>(routes.restore(fileName), options);
  }

  async getRestoreTasks() {
    return await this.requests.get<RestoreTaskResponse[]>(routes.restoreTasks);
  }

  async getRestoreTask(taskId: string) {
    return await this.requests.get<RestoreTaskResponse>(routes.restoreTask(taskId));
  }

  async retryRestore(taskId: string, options: { overwriteExisting?: boolean; retryFiles?: string[] } = {}) {
    return await this.requests.post<RestoreTaskResponse | ErrorResponse>(routes.retryRestore(taskId), options);
  }
}
