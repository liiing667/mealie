__all__ = [
    "AlchemyExporter",
    "BackupFile",
    "BackupSchemaMismatch",
    "BackupV2",
    "RestoreAlreadyRunning",
    "RestoreTaskNotFound",
    "RestoreTaskStore",
]


def __getattr__(name: str):
    # Lazy imports keep the pure file/archive helpers importable without loading the
    # Alembic/SQLAlchemy stack or app settings.
    if name == "AlchemyExporter":
        from .alchemy_exporter import AlchemyExporter

        return AlchemyExporter
    if name == "BackupFile":
        from .backup_file import BackupFile

        return BackupFile
    if name in {"BackupSchemaMismatch", "BackupV2"}:
        from .backup_v2 import BackupSchemaMismatch, BackupV2

        return {"BackupSchemaMismatch": BackupSchemaMismatch, "BackupV2": BackupV2}[name]
    if name in {"RestoreAlreadyRunning", "RestoreTaskNotFound", "RestoreTaskStore"}:
        from .restore_tasks import RestoreAlreadyRunning, RestoreTaskNotFound, RestoreTaskStore

        return {
            "RestoreAlreadyRunning": RestoreAlreadyRunning,
            "RestoreTaskNotFound": RestoreTaskNotFound,
            "RestoreTaskStore": RestoreTaskStore,
        }[name]
    raise AttributeError(name)
