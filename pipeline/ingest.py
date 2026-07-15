"""Safe, lossless ingestion into a Draw2Part part workspace.

This module deliberately has no dependency on :mod:`pipeline.config`.  Server
routes can pass ``settings.parts_dir`` (or any other path) explicitly, which
keeps upload handling usable during application start-up and in tests.
"""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO

SUPPORTED_EXTENSIONS = frozenset(
    {".pdf", ".png", ".jpg", ".jpeg", ".dwg", ".dxf", ".edrw", ".eprt", ".easm"}
)
EDRAWINGS_EXTENSIONS = frozenset({".edrw", ".eprt", ".easm"})

_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_UNSAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")


class IngestError(RuntimeError):
    """Base class for user-visible ingestion errors."""


class UnsupportedInputError(IngestError):
    """Raised when an upload has a format the pipeline cannot ingest."""


class UnsafePathError(IngestError):
    """Raised when a resolved path would escape the configured parts root."""


class UploadTooLargeError(IngestError):
    """Raised when a configured upload size limit is exceeded."""


@dataclass(frozen=True, slots=True)
class PartWorkspace:
    """The three persistent directories owned by one part."""

    part_id: str
    root: Path
    input_dir: Path
    renders_dir: Path
    output_dir: Path

    def as_dict(self) -> dict[str, str]:
        return {key: str(value) for key, value in asdict(self).items()}


@dataclass(frozen=True, slots=True)
class IngestedFile:
    """Metadata proving what was written to disk."""

    original_name: str
    stored_name: str
    path: Path
    extension: str
    size_bytes: int
    sha256: str
    reused_existing: bool = False

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["path"] = str(self.path)
        return result


@dataclass(frozen=True, slots=True)
class IngestResult:
    workspace: PartWorkspace
    files: tuple[IngestedFile, ...]

    @property
    def part_id(self) -> str:
        return self.workspace.part_id

    def as_dict(self) -> dict[str, Any]:
        return {
            "part_id": self.part_id,
            "workspace": self.workspace.as_dict(),
            "files": [item.as_dict() for item in self.files],
        }


def _ascii_readable(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    return normalized.encode("ascii", "ignore").decode("ascii")


def sanitize_part_id(value: str, *, max_length: int = 80) -> str:
    """Return a readable, Windows-safe directory identifier.

    The returned identifier contains no separators, traversal components, NTFS
    device names, control characters, or trailing spaces/dots.  A short digest
    keeps otherwise-empty non-ASCII names stable instead of silently mapping all
    of them to the same generic folder.
    """

    raw = unicodedata.normalize("NFKC", str(value or "")).strip()
    readable = _ascii_readable(raw)
    readable = readable.replace("/", "_").replace("\\", "_")
    readable = _UNSAFE_CHARS_RE.sub("_", readable)
    readable = re.sub(r"_+", "_", readable).strip(" ._-")
    readable = re.sub(r"\.{2,}", ".", readable)
    if not readable:
        digest = sha256(raw.encode("utf-8")).hexdigest()[:10]
        readable = f"part-{digest}"
    if readable.upper() in _WINDOWS_RESERVED_NAMES:
        readable = f"{readable}_part"
    readable = readable[:max_length].rstrip(" .")
    if not readable or not _SAFE_ID_RE.fullmatch(readable):
        raise UnsafePathError("Could not derive a safe part identifier")
    return readable


def validate_part_id(value: str) -> str:
    """Validate an already-canonical part identifier without rewriting it."""

    if value in {".", ".."} or sanitize_part_id(value) != value:
        raise UnsafePathError(f"Unsafe part identifier: {value!r}")
    return value


def derive_part_id(filename: str) -> str:
    """Derive the default part identifier from an uploaded filename."""

    basename = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = Path(basename).stem
    return sanitize_part_id(stem)


def _assert_within(path: Path, root: Path) -> Path:
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise UnsafePathError(
            f"Resolved path {resolved_path} is outside parts root {resolved_root}"
        ) from exc
    return resolved_path


def create_part_workspace(
    part_name: str,
    parts_dir: str | os.PathLike[str],
    *,
    ensure_unique: bool = False,
) -> PartWorkspace:
    """Create ``input``, ``renders`` and ``output`` immediately for an upload.

    ``ensure_unique=False`` intentionally makes repeated uploads idempotently
    target the same named part.  Upload routes can opt into suffixing when a new
    part is desired.
    """

    parts_root = Path(parts_dir).expanduser().resolve()
    parts_root.mkdir(parents=True, exist_ok=True)
    part_id = sanitize_part_id(part_name)
    candidate = parts_root / part_id
    if ensure_unique:
        index = 2
        while candidate.exists():
            suffix = f"-{index}"
            part_id = f"{sanitize_part_id(part_name)[: 80 - len(suffix)]}{suffix}"
            candidate = parts_root / part_id
            index += 1

    root = _assert_within(candidate, parts_root)
    input_dir = _assert_within(root / "input", parts_root)
    renders_dir = _assert_within(root / "renders", parts_root)
    output_dir = _assert_within(root / "output", parts_root)
    for directory in (root, input_dir, renders_dir, output_dir):
        directory.mkdir(parents=True, exist_ok=True)
        _assert_within(directory, parts_root)
    return PartWorkspace(part_id, root, input_dir, renders_dir, output_dir)


# Backward-friendly name for route authors.
create_part_folders = create_part_workspace


def sanitize_upload_filename(filename: str) -> str:
    """Remove path components and unsafe characters while preserving extension."""

    original = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    suffix = Path(original).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        accepted = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise UnsupportedInputError(
            f"Unsupported input format {suffix or '(none)'}. Accepted: {accepted}"
        )
    stem = sanitize_part_id(Path(original).stem, max_length=70)
    if suffix == ".jpeg":
        # Preserve the actual uploaded bytes and extension; normalization happens
        # later in render.py.  This branch is kept explicit for readability.
        suffix = ".jpeg"
    return f"{stem}{suffix}"


def _iter_chunks(source: bytes | bytearray | memoryview | BinaryIO) -> Iterator[bytes]:
    if isinstance(source, (bytes, bytearray, memoryview)):
        yield bytes(source)
        return
    read = getattr(source, "read", None)
    if not callable(read):
        raise TypeError("Upload content must be bytes or a binary file-like object")
    while True:
        chunk = read(1024 * 1024)
        if not chunk:
            break
        if isinstance(chunk, str):
            raise TypeError("Upload file-like object must be opened in binary mode")
        yield bytes(chunk)


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _collision_target(target: Path, digest: str, size: int) -> tuple[Path, bool]:
    if not target.exists():
        return target, False
    if target.is_file() and target.stat().st_size == size and _file_sha256(target) == digest:
        return target, True
    index = 2
    while True:
        candidate = target.with_name(f"{target.stem}_{index}{target.suffix}")
        if not candidate.exists():
            return candidate, False
        if candidate.is_file() and candidate.stat().st_size == size:
            if _file_sha256(candidate) == digest:
                return candidate, True
        index += 1


def save_upload(
    workspace: PartWorkspace,
    filename: str,
    content: bytes | bytearray | memoryview | BinaryIO,
    *,
    max_bytes: int | None = None,
) -> IngestedFile:
    """Atomically save upload bytes verbatim and return their content hash.

    Existing different content is never overwritten.  Identical retransmissions
    are detected by hash and reused, making client retries safe.
    """

    safe_name = sanitize_upload_filename(filename)
    input_dir = workspace.input_dir.resolve()
    _assert_within(input_dir, workspace.root)
    digest = sha256()
    size = 0
    temp_path: Path | None = None
    try:
        fd, raw_temp = tempfile.mkstemp(prefix=".upload-", dir=input_dir)
        temp_path = Path(raw_temp)
        with os.fdopen(fd, "wb") as target_stream:
            for chunk in _iter_chunks(content):
                size += len(chunk)
                if max_bytes is not None and size > max_bytes:
                    raise UploadTooLargeError(
                        f"Upload exceeds configured limit of {max_bytes} bytes"
                    )
                digest.update(chunk)
                target_stream.write(chunk)
            target_stream.flush()
            os.fsync(target_stream.fileno())

        hex_digest = digest.hexdigest()
        final_path, reused = _collision_target(input_dir / safe_name, hex_digest, size)
        _assert_within(final_path, workspace.root)
        if reused:
            temp_path.unlink(missing_ok=True)
        else:
            os.replace(temp_path, final_path)
        temp_path = None
        return IngestedFile(
            original_name=str(filename),
            stored_name=final_path.name,
            path=final_path,
            extension=final_path.suffix.lower(),
            size_bytes=size,
            sha256=hex_digest,
            reused_existing=reused,
        )
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def ingest_bytes(
    filename: str,
    content: bytes | bytearray | memoryview,
    parts_dir: str | os.PathLike[str],
    *,
    part_name: str | None = None,
    ensure_unique_part: bool = False,
    max_bytes: int | None = None,
) -> IngestResult:
    workspace = create_part_workspace(
        part_name or derive_part_id(filename), parts_dir, ensure_unique=ensure_unique_part
    )
    item = save_upload(workspace, filename, content, max_bytes=max_bytes)
    return IngestResult(workspace, (item,))


def ingest_path(
    source_path: str | os.PathLike[str],
    parts_dir: str | os.PathLike[str],
    *,
    part_name: str | None = None,
    ensure_unique_part: bool = False,
    max_bytes: int | None = None,
) -> IngestResult:
    source = Path(source_path)
    if not source.is_file():
        raise IngestError(f"Upload source does not exist or is not a file: {source}")
    workspace = create_part_workspace(
        part_name or derive_part_id(source.name),
        parts_dir,
        ensure_unique=ensure_unique_part,
    )
    with source.open("rb") as stream:
        item = save_upload(workspace, source.name, stream, max_bytes=max_bytes)
    return IngestResult(workspace, (item,))


def ingest_uploads(
    uploads: Iterable[tuple[str, bytes | bytearray | memoryview | BinaryIO]],
    parts_dir: str | os.PathLike[str],
    *,
    part_name: str | None = None,
    ensure_unique_part: bool = False,
    max_bytes: int | None = None,
) -> IngestResult:
    """Save a folder/multi-view upload into one part workspace."""

    iterator = iter(uploads)
    try:
        first_name, first_content = next(iterator)
    except StopIteration as exc:
        raise IngestError("At least one upload is required") from exc
    workspace = create_part_workspace(
        part_name or derive_part_id(first_name),
        parts_dir,
        ensure_unique=ensure_unique_part,
    )
    saved = [save_upload(workspace, first_name, first_content, max_bytes=max_bytes)]
    for filename, content in iterator:
        saved.append(save_upload(workspace, filename, content, max_bytes=max_bytes))
    return IngestResult(workspace, tuple(saved))


async def ingest_async_upload(
    upload: Any,
    workspace: PartWorkspace,
    *,
    filename: str | None = None,
    max_bytes: int | None = None,
) -> IngestedFile:
    """Adapter for FastAPI/Starlette ``UploadFile`` without importing either."""

    read = getattr(upload, "read", None)
    if not callable(read):
        raise TypeError("upload must expose an async read() method")
    buffer = BytesIO()
    size = 0
    while True:
        chunk = await read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            raise UploadTooLargeError(f"Upload exceeds configured limit of {max_bytes} bytes")
        buffer.write(chunk)
    buffer.seek(0)
    return save_upload(
        workspace,
        filename or getattr(upload, "filename", "upload"),
        buffer,
        max_bytes=max_bytes,
    )


def is_edrawings_file(path: str | os.PathLike[str]) -> bool:
    return Path(path).suffix.lower() in EDRAWINGS_EXTENSIONS


__all__ = [
    "EDRAWINGS_EXTENSIONS",
    "SUPPORTED_EXTENSIONS",
    "IngestError",
    "IngestResult",
    "IngestedFile",
    "PartWorkspace",
    "UnsafePathError",
    "UnsupportedInputError",
    "UploadTooLargeError",
    "create_part_folders",
    "create_part_workspace",
    "derive_part_id",
    "ingest_async_upload",
    "ingest_bytes",
    "ingest_path",
    "ingest_uploads",
    "is_edrawings_file",
    "sanitize_part_id",
    "sanitize_upload_filename",
    "save_upload",
    "validate_part_id",
]
