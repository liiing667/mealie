import json
import shutil
import tempfile
import zipfile
from pathlib import Path


class BackupError(Exception):
    """Base class for backup/restore errors that admins should be able to distinguish."""

    error_kind = "unknown"


class BackupArchiveError(BackupError):
    """The backup file itself could not be unpacked."""

    error_kind = "corrupt_backup"


class BackupValidationError(BackupError):
    """The backup is readable but is missing a required component."""

    def __init__(self, message: str, *, error_kind: str) -> None:
        super().__init__(message)
        self.error_kind = error_kind


class BackupContents:
    _tables: dict | None = None

    def __init__(self, file: Path) -> None:
        self.base = self._find_base(file)
        self.data_directory = self._find_data_dir_from_base(self.base)
        self.tables = self._find_database_from_base(self.base)

    @classmethod
    def _find_base(cls, file: Path) -> Path:
        # Safari mangles our ZIP structure and adds a "__MACOSX" directory at the root along with
        # an arbitrarily-named directory containing the actual contents. So, if we find a dunder directory
        # at the root (i.e. __MACOSX) we traverse down the first non-dunder directory and assume this is the base.
        # This works because our backups never contain a directory that starts with "__".
        dirs = [d for d in file.iterdir() if d.is_dir()]
        dunder_dirs = [d for d in dirs if d.name.startswith("__")]
        normal_dirs = [d for d in dirs if not d.name.startswith("__")]

        if not dunder_dirs:
            return file

        # If the backup somehow adds a __MACOSX directory alongside the data directory, rather than in the
        # parent directory, we don't want to traverse down. We check for our database.json file, and if it exists,
        # we're already at the correct base.
        if cls._find_database_from_base(file).exists():
            return file

        # This ZIP file was mangled, so we return the first non-dunder directory (if it exists).
        return normal_dirs[0] if normal_dirs else file

    @classmethod
    def _find_data_dir_from_base(cls, base: Path) -> Path:
        return base / "data"

    @classmethod
    def _find_database_from_base(cls, base: Path) -> Path:
        return base / "database.json"

    def validate(self) -> bool:
        try:
            self.validate_or_raise()
            return True
        except Exception:
            return False

    def validate_or_raise(self) -> None:
        """Validate the backup, raising an error that explains exactly what is missing."""
        if not self.base.is_dir():
            raise BackupValidationError("backup contents are not a directory", error_kind="invalid_backup")

        if not self.data_directory.is_dir():
            raise BackupValidationError(
                "backup does not contain the expected data directory", error_kind="missing_data_directory"
            )

        if not self.tables.is_file():
            raise BackupValidationError(
                "backup does not contain the required database.json", error_kind="missing_database"
            )

        try:
            tables = self.read_tables()
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise BackupValidationError(
                f"backup database.json is not valid JSON: {e}", error_kind="corrupt_database"
            ) from e
        if not isinstance(tables, dict):
            raise BackupValidationError(
                "backup database.json does not contain a table mapping", error_kind="corrupt_database"
            )

    def schema_version(self) -> str:
        tables = self.read_tables()

        alembic_version = tables.get("alembic_version", [])

        if not alembic_version:
            return ""

        return alembic_version[0].get("version_num", "")

    def read_tables(self) -> dict:
        if self._tables is None:
            with open(self.tables) as f:
                self._tables = json.load(f)

        return self._tables


class BackupFile:
    temp_dir: Path | None = None

    def __init__(self, file: Path) -> None:
        self.zip = file

    def __enter__(self) -> BackupContents:
        self.temp_dir = Path(tempfile.mkdtemp())
        try:
            self._safe_extract()
        except BackupError:
            self._cleanup()
            raise
        except PermissionError:
            self._cleanup()
            raise
        except Exception as e:
            self._cleanup()
            raise BackupArchiveError(f"could not read backup archive: {e}") from e
        return BackupContents(self.temp_dir)

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._cleanup()

    def _cleanup(self) -> None:
        if self.temp_dir and self.temp_dir.is_dir():
            shutil.rmtree(self.temp_dir)

        self.temp_dir = None

    def _safe_extract(self) -> None:
        """Extract the archive without allowing entries to escape the temporary directory."""
        try:
            archive = zipfile.ZipFile(self.zip)
        except zipfile.BadZipFile as e:
            raise BackupArchiveError(f"backup is not a valid ZIP archive: {e}") from e

        with archive:
            for info in archive.infolist():
                name = info.filename
                if not name:
                    continue

                parts = Path(name).parts
                if name.startswith(("/", "\\")) or ".." in parts:
                    raise BackupArchiveError(f"backup contains an unsafe path: {name}")

                target = self.temp_dir.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
