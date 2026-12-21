import stat
import unicodedata
from pathlib import Path, PureWindowsPath


class UnsafeRepositoryPath(ValueError):
    pass


def repository_relative_path(value: str) -> str:
    """Accept one spelling of a relative path on both Windows and POSIX."""
    parts = value.split("/")
    if (
        not value
        or unicodedata.normalize("NFC", value) != value
        or any(c in '\\:<>|"*?' or ord(c) < 32 or ord(c) == 127 for c in value)
        or any(
            part in {"", ".", ".."} or part.casefold() == ".git"
            or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
            for part in parts
        )
    ):
        raise UnsafeRepositoryPath("Invalid repository-relative path")
    return value


def resolve_repository_path(root: Path, value: str, *, allow_directory: bool = False) -> Path:
    """Reject links, reparse points, special files, and containment escapes."""
    value = repository_relative_path(value)
    root = root.resolve(strict=True)
    candidate = root
    for component in value.split("/"):
        candidate = candidate / component
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafeRepositoryPath("Repository links are unsupported")
    canonical = candidate.resolve(strict=True)
    if not canonical.is_relative_to(root) or canonical.relative_to(root).as_posix() != value:
        raise UnsafeRepositoryPath("Path escapes the repository")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise UnsafeRepositoryPath("Hard-linked repository files are unsupported")
    if not stat.S_ISREG(info.st_mode) and not (allow_directory and stat.S_ISDIR(info.st_mode)):
        raise OSError("Unsupported repository file type")
    return candidate
