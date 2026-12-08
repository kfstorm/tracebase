"""Filesystem primitives for Collection Run staging and publication."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

FORMAT_VERSION = 1
_PATH_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_ARCHIVE_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
_FRACTIONAL_SECOND_PATTERN = re.compile(r"[.,]")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_SNAPSHOT_PATH_PARTS = 3


class ArchiveError(ValueError):
    """Raised when an archive operation cannot satisfy its contract."""


def uuid7() -> uuid.UUID:
    """Return a time-ordered UUIDv7 without requiring a newer uuid module."""

    timestamp_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    random_a = secrets.randbits(12)
    random_b = secrets.randbits(62)
    value = (
        (timestamp_ms << 80) | (7 << 76) | (random_a << 64) | (0b10 << 62) | random_b
    )
    return uuid.UUID(int=value)


def encode_path_id(source_id: str) -> str:
    """Encode a provider ID as unpadded, filesystem-safe Base64URL."""

    if not isinstance(source_id, str) or not source_id:
        raise ArchiveError("source ID must be a non-empty string")
    return (
        base64.urlsafe_b64encode(source_id.encode("utf-8")).decode("ascii").rstrip("=")
    )


def decode_path_id(path_id: str) -> str:
    """Decode a path ID and reject values outside the canonical encoding."""

    if (
        not isinstance(path_id, str)
        or not path_id
        or not _PATH_ID_PATTERN.fullmatch(path_id)
    ):
        raise ArchiveError("invalid path ID")
    padded = path_id + "=" * (-len(path_id) % 4)
    try:
        source_id = base64.urlsafe_b64decode(padded).decode("utf-8")
    except UnicodeDecodeError, ValueError:
        raise ArchiveError("invalid path ID") from None
    if encode_path_id(source_id) != path_id:
        raise ArchiveError("invalid path ID")
    return source_id


def _validate_archive_type(value: str, label: str) -> str:
    if not isinstance(value, str) or not _ARCHIVE_TYPE_PATTERN.fullmatch(value):
        raise ArchiveError(f"{label} must be a lowercase archive type identifier")
    return value


def _archive_relative_path(value: str | Path) -> PurePosixPath:
    if isinstance(value, Path):
        value = value.as_posix()
    if not isinstance(value, str) or not value or "\\" in value:
        raise ArchiveError("archive paths must be non-empty POSIX paths")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path == PurePosixPath("."):
        raise ArchiveError("archive paths must stay within their Snapshot")
    return path


def _normalize_evidence_files(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise ArchiveError("Snapshot evidence_files must be a list")
    normalized: list[dict[str, Any]] = []
    paths: set[str] = set()
    for evidence_file in value:
        if not isinstance(evidence_file, dict) or "path" not in evidence_file:
            raise ArchiveError("every evidence file must declare a path")
        path = _archive_relative_path(evidence_file["path"])
        if path == PurePosixPath("snapshot.json"):
            raise ArchiveError("snapshot.json is reserved for the Snapshot manifest")
        path_text = path.as_posix()
        if path_text in paths:
            raise ArchiveError("Snapshot evidence paths must be unique")
        paths.add(path_text)
        normalized_file = dict(evidence_file)
        normalized_file["path"] = path_text
        size = normalized_file.get("size")
        if size is not None and (
            isinstance(size, bool) or not isinstance(size, int) or size <= 0
        ):
            raise ArchiveError("evidence file size must be a positive integer")
        digest = normalized_file.get("sha256")
        if digest is not None and (
            not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(digest)
        ):
            raise ArchiveError(
                "evidence file sha256 must be a lowercase SHA-256 digest"
            )
        normalized.append(normalized_file)
    return normalized


def _normalize_metadata(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ArchiveError("Snapshot metadata must be an object")
    try:
        json.dumps(value, allow_nan=False, sort_keys=True)
    except TypeError, ValueError:
        raise ArchiveError("Snapshot metadata must be JSON-serializable") from None
    return value


def _ensure_inside(path: Path, root: Path) -> None:
    _ensure_no_symlink(path, root)
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except ValueError:
        raise ArchiveError("archive path escapes its parent") from None


def _ensure_no_symlink(path: Path, root: Path) -> None:
    if root.is_symlink():
        raise ArchiveError("archive path cannot use a symlink parent")
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ArchiveError("archive path escapes its parent") from None
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ArchiveError("archive path cannot use a symlink parent")


def _is_regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _fsync_directory(path: Path) -> None:
    """Persist a directory entry update, such as a create, rename, or unlink."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_bytes_durable(path: Path, content: bytes) -> None:
    """Write a complete file, then atomically replace the destination."""
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        _fsync_directory(path.parent)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_directories(path: Path) -> None:
    """Create missing directories and persist every new directory entry."""
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    if not current.is_dir():
        raise ArchiveError("archive path parent is not a directory")
    for directory in reversed(missing):
        directory.mkdir()
        _fsync_directory(directory.parent)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class CollectionRange:
    """A half-open range retaining the caller's original endpoint strings."""

    from_text: str
    to_text: str
    start: datetime
    end: datetime

    @classmethod
    def parse(cls, from_text: str, to_text: str) -> CollectionRange:
        start = cls._parse_endpoint(from_text)
        end = cls._parse_endpoint(to_text)
        if start >= end:
            raise ArchiveError("collection range requires from to be before to")
        return cls(from_text, to_text, start, end)

    @staticmethod
    def _parse_endpoint(value: str) -> datetime:
        if not isinstance(value, str) or not value:
            raise ArchiveError("collection range endpoints require an explicit offset")
        normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            raise ArchiveError(
                "collection range endpoints must be ISO 8601 timestamps"
            ) from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ArchiveError("collection range endpoints require an explicit offset")
        if _FRACTIONAL_SECOND_PATTERN.search(value):
            raise ArchiveError("collection range endpoints require whole seconds")
        return parsed

    def intersects(self, other: CollectionRange) -> bool:
        return self.start < other.end and other.start < self.end

    def as_manifest(self) -> dict[str, str]:
        return {"from": self.from_text, "to": self.to_text}


@dataclass(frozen=True)
class Snapshot:
    source_kind: str
    object_kind: str
    source_id: str
    observation_window: dict[str, str]
    evidence_files: tuple[dict[str, Any], ...] = ()
    selection_provenance: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class PublishedSnapshot:
    """A validated Snapshot read from a published Collection Run."""

    run: dict[str, Any]
    manifest: dict[str, Any]
    evidence: Mapping[str, bytes]
    root: Path


@dataclass(frozen=True)
class PublishedRun:
    """A validated published Collection Run."""

    manifest: dict[str, Any]
    snapshots: tuple[PublishedSnapshot, ...]


class _EvidenceStore(Mapping[str, bytes]):
    """Read validated evidence files on demand without retaining their bytes."""

    def __init__(self, root: Path, paths: tuple[str, ...]):
        self._root = root
        self._paths = paths

    def __getitem__(self, path: str) -> bytes:
        if path not in self._paths:
            raise KeyError(path)
        try:
            return self._root.joinpath(*PurePosixPath(path).parts).read_bytes()
        except OSError:
            raise ArchiveError("declared evidence file is unreadable") from None

    def __iter__(self) -> Iterator[str]:
        return iter(self._paths)

    def __len__(self) -> int:
        return len(self._paths)


def _read_published_object(path: Path, label: str) -> dict[str, Any]:
    if not _is_regular_file(path):
        raise ArchiveError(f"{label} is not a regular file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        raise ArchiveError(f"{label} is invalid") from None
    if not isinstance(value, dict):
        raise ArchiveError(f"{label} is invalid")
    return value


def _is_empty_directory_tree(path: Path) -> bool:
    try:
        children = tuple(path.iterdir())
    except OSError:
        return False
    return all(
        child.is_dir() and not child.is_symlink() and _is_empty_directory_tree(child)
        for child in children
    )


def _is_removed_run_directory(run_root: Path) -> bool:
    """Recognize empty run directories left by deleting an old run."""
    try:
        entries = tuple(run_root.iterdir())
    except OSError:
        return False
    if len(entries) != 1 or entries[0].name != "snapshots":
        return False
    snapshots_root = entries[0]
    return (
        snapshots_root.is_dir()
        and not snapshots_root.is_symlink()
        and _is_empty_directory_tree(snapshots_root)
    )


def _load_snapshotless_published_run(
    run_root: Path, entry_names: set[str]
) -> PublishedRun | None:
    if entry_names != {"run.json"}:
        return None
    run = _validate_published_run(run_root)
    if run["snapshots"]:
        raise ArchiveError("published run contains unregistered entries")
    return PublishedRun(run, ())


def _published_snapshot_path(entry: Any) -> PurePosixPath:
    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
        raise ArchiveError("run snapshot entry is invalid")
    path = _archive_relative_path(entry["path"])
    if len(path.parts) != _SNAPSHOT_PATH_PARTS or path.parts[0] != "snapshots":
        raise ArchiveError("run snapshot entry is invalid")
    return path


def _parse_published_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ArchiveError("run timestamps are invalid")
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise ArchiveError("run timestamps are invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ArchiveError("run timestamps are invalid")
    return parsed


def _parse_observation_window(value: Any) -> tuple[datetime, datetime]:
    if not isinstance(value, dict):
        raise ArchiveError("snapshot observation window is invalid")
    try:
        start = _parse_published_timestamp(value["from"])
        end = _parse_published_timestamp(value["to"])
    except ArchiveError, KeyError, TypeError:
        raise ArchiveError("snapshot observation window is invalid") from None
    if start >= end:
        raise ArchiveError("snapshot observation window is invalid")
    return start, end


def _validate_snapshot_filesystem(
    snapshot_root: Path,
    source_kind: str,
    object_kind: str,
    source_id: str,
    run_completed_at: datetime | None = None,
    *,
    verify_digests: bool = False,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Validate one complete Snapshot tree and return its evidence order."""
    if not snapshot_root.is_dir() or snapshot_root.is_symlink():
        raise ArchiveError("snapshot directory is not regular")
    manifest_path = snapshot_root / "snapshot.json"
    manifest = _read_published_object(manifest_path, "snapshot manifest")
    if manifest.get("format_version") != FORMAT_VERSION:
        raise ArchiveError("snapshot format version is invalid")
    if any(
        manifest.get(field) != expected
        for field, expected in (
            ("source_kind", source_kind),
            ("object_kind", object_kind),
            ("source_id", source_id),
        )
    ):
        raise ArchiveError("snapshot manifest identity is inconsistent")
    _observation_start, observation_end = _parse_observation_window(
        manifest.get("observation_window")
    )
    if run_completed_at is not None and observation_end > run_completed_at:
        raise ArchiveError("snapshot observation window exceeds run completion")

    declared = _normalize_evidence_files(manifest.get("evidence_files"))
    evidence_paths = tuple(evidence_file["path"] for evidence_file in declared)
    for evidence_file in declared:
        path = evidence_file["path"]
        evidence_path = snapshot_root.joinpath(*PurePosixPath(path).parts)
        _ensure_inside(evidence_path, snapshot_root)
        if not _is_regular_file(evidence_path):
            raise ArchiveError("declared evidence file is missing or not regular")
        try:
            size = evidence_path.stat().st_size
        except OSError:
            raise ArchiveError("declared evidence file is unreadable") from None
        if size <= 0:
            raise ArchiveError("declared evidence file is empty")
        declared_size = evidence_file.get("size")
        if declared_size is not None and declared_size != size:
            raise ArchiveError("declared evidence file size does not match")
        digest = evidence_file.get("sha256")
        if verify_digests and digest is not None:
            try:
                actual_digest = _sha256_file(evidence_path)
            except OSError:
                raise ArchiveError("declared evidence file is unreadable") from None
            if actual_digest != digest:
                raise ArchiveError("declared evidence file digest does not match")

    actual_paths: set[str] = set()
    for path in snapshot_root.rglob("*"):
        _ensure_inside(path, snapshot_root)
        if path == manifest_path:
            continue
        if path.is_dir():
            continue
        if not _is_regular_file(path):
            raise ArchiveError("snapshot contains a non-regular evidence entry")
        actual_paths.add(path.relative_to(snapshot_root).as_posix())
    if actual_paths != set(evidence_paths):
        raise ArchiveError("snapshot evidence files do not match its manifest")
    return manifest, evidence_paths


def _validate_published_run(run_root: Path) -> dict[str, Any]:
    run = _read_published_object(run_root / "run.json", "run manifest")
    if (
        run.get("format_version") != FORMAT_VERSION
        or run.get("run_id") != run_root.name
    ):
        raise ArchiveError("run manifest identity is invalid")
    source = run.get("source")
    if (
        not isinstance(source, dict)
        or not isinstance(source.get("kind"), str)
        or not source["kind"]
        or not isinstance(source.get("scope_id"), str)
        or not source["scope_id"]
    ):
        raise ArchiveError("run source identity is invalid")
    _validate_archive_type(source["kind"], "source kind")
    if not isinstance(run.get("coverage"), dict):
        raise ArchiveError("run coverage is invalid")
    if not isinstance(run.get("collector"), dict):
        raise ArchiveError("run collector is invalid")
    if (
        not isinstance(run["collector"].get("version"), str)
        or not run["collector"]["version"]
    ):
        raise ArchiveError("run collector is invalid")
    if not isinstance(run["collector"].get("effective_options"), dict):
        raise ArchiveError("run collector is invalid")
    try:
        CollectionRange.parse(
            run["collection_range"]["from"], run["collection_range"]["to"]
        )
        started, completed = _parse_published_run_timestamps(run)
    except ArchiveError, KeyError, TypeError:
        raise ArchiveError("run timestamps or collection range are invalid") from None
    if started > completed:
        raise ArchiveError("run timestamps are invalid")
    if not isinstance(run.get("snapshots"), list):
        raise ArchiveError("run snapshots are invalid")
    return run


def _parse_published_run_timestamps(run: dict[str, Any]) -> tuple[datetime, datetime]:
    try:
        started = _parse_published_timestamp(run["started_at"])
        completed = _parse_published_timestamp(run["completed_at"])
    except ArchiveError, KeyError, TypeError:
        raise ArchiveError("run timestamps are invalid") from None
    return started, completed


def _load_published_snapshot(
    run_root: Path,
    run: dict[str, Any],
    entry: Any,
    run_completed_at: datetime | None = None,
    *,
    verify_digests: bool = False,
) -> PublishedSnapshot:
    path = _published_snapshot_path(entry)
    try:
        source_kind = entry["source_kind"]
        object_kind = entry["object_kind"]
        source_id = entry["source_id"]
    except KeyError:
        raise ArchiveError("run snapshot entry is invalid") from None
    if not all(
        isinstance(value, str) and value
        for value in (source_kind, object_kind, source_id)
    ):
        raise ArchiveError("snapshot identity is invalid")
    _validate_archive_type(source_kind, "source kind")
    _validate_archive_type(object_kind, "object kind")
    if source_kind != run["source"]["kind"]:
        raise ArchiveError("snapshot source kind is inconsistent")
    expected = PurePosixPath("snapshots", object_kind, encode_path_id(source_id))
    if path != expected:
        raise ArchiveError("snapshot path identity is inconsistent")
    root = run_root.joinpath(*path.parts)
    _ensure_inside(root, run_root / "snapshots")
    if not root.is_dir() or root.is_symlink():
        raise ArchiveError("snapshot directory is not regular")
    manifest, evidence_paths = _validate_snapshot_filesystem(
        root,
        source_kind,
        object_kind,
        source_id,
        run_completed_at,
        verify_digests=verify_digests,
    )
    return PublishedSnapshot(run, manifest, _EvidenceStore(root, evidence_paths), root)


def _published_run_roots(root: str | Path) -> tuple[Path, ...]:
    archive = Path(root).absolute()
    if not archive.exists():
        raise ArchiveError("archive root does not exist")
    if not archive.is_dir() or archive.is_symlink():
        raise ArchiveError("archive root is not a regular directory")
    runs_root = archive / "runs"
    if runs_root.is_symlink():
        raise ArchiveError("published runs root is not a regular directory")
    if not runs_root.exists():
        return ()
    if not runs_root.is_dir():
        raise ArchiveError("published runs root is not a regular directory")
    roots: list[Path] = []
    for run_root in sorted(runs_root.iterdir(), key=lambda path: path.name):
        _ensure_inside(run_root, runs_root)
        if not run_root.is_dir() or run_root.is_symlink():
            raise ArchiveError("published run is not a regular directory")
        if _is_removed_run_directory(run_root):
            continue
        roots.append(run_root)
    return tuple(roots)


def _load_published_run_manifest(run_root: Path) -> PublishedRun:
    entry_names = {path.name for path in run_root.iterdir()}
    snapshotless_run = _load_snapshotless_published_run(run_root, entry_names)
    if snapshotless_run is not None:
        return snapshotless_run
    if entry_names != {"run.json", "snapshots"}:
        raise ArchiveError("published run contains unregistered entries")
    return PublishedRun(_validate_published_run(run_root), ())


def _load_published_run_snapshots(
    run_root: Path,
    published_run: PublishedRun,
    *,
    verify_digests: bool = False,
) -> PublishedRun:
    run = published_run.manifest
    entries = run["snapshots"]
    paths = [_published_snapshot_path(entry).as_posix() for entry in entries]
    if len(paths) != len(set(paths)):
        raise ArchiveError("run snapshot paths are not unique")
    snapshots_root = run_root / "snapshots"
    if not snapshots_root.is_dir() or snapshots_root.is_symlink():
        raise ArchiveError("run snapshot root is invalid")
    actual_paths = {
        path.parent.relative_to(run_root).as_posix()
        for path in snapshots_root.glob("*/*/snapshot.json")
        if _is_regular_file(path)
    }
    if actual_paths != set(paths):
        raise ArchiveError("run snapshots do not match its manifest")
    expected_by_kind: dict[str, set[str]] = {}
    for path in paths:
        relative = PurePosixPath(path)
        expected_by_kind.setdefault(relative.parts[1], set()).add(relative.parts[2])
    if {path.name for path in snapshots_root.iterdir()} != set(expected_by_kind):
        raise ArchiveError("snapshot object directories do not match its manifest")
    for kind_root in snapshots_root.iterdir():
        if not kind_root.is_dir() or kind_root.is_symlink():
            raise ArchiveError("snapshot object directory is invalid")
        if {path.name for path in kind_root.iterdir()} != expected_by_kind[
            kind_root.name
        ]:
            raise ArchiveError("snapshot directories do not match its manifest")
        if any(not path.is_dir() or path.is_symlink() for path in kind_root.iterdir()):
            raise ArchiveError("snapshot directory is not regular")
    _started_at, completed_at = _parse_published_run_timestamps(run)
    snapshots = tuple(
        _load_published_snapshot(
            run_root,
            run,
            entry,
            completed_at,
            verify_digests=verify_digests,
        )
        for entry in entries
    )
    return PublishedRun(run, snapshots)


def load_published_archive(
    root: str | Path, *, verify_digests: bool = False
) -> tuple[PublishedRun, ...]:
    """Load every published run using only the shared archive contract."""
    loaded: list[PublishedRun] = []
    for run_root in _published_run_roots(root):
        published_run = _load_published_run_manifest(run_root)
        if published_run.manifest["snapshots"]:
            loaded.append(
                _load_published_run_snapshots(
                    run_root, published_run, verify_digests=verify_digests
                )
            )
        else:
            loaded.append(published_run)
    return tuple(loaded)


def load_published_context_archive(
    root: str | Path,
    before: datetime,
    *,
    verify_digests: bool = False,
) -> tuple[PublishedRun, ...]:
    """Load Context-relevant snapshots while retaining run metadata."""
    loaded: list[PublishedRun] = []
    for run_root in _published_run_roots(root):
        published_run = _load_published_run_manifest(run_root)
        if not published_run.manifest["snapshots"]:
            loaded.append(published_run)
            continue
        _started_at, completed_at = _parse_published_run_timestamps(
            published_run.manifest
        )
        if completed_at <= before:
            loaded.append(published_run)
            continue
        loaded.append(
            _load_published_run_snapshots(
                run_root, published_run, verify_digests=verify_digests
            )
        )
    return tuple(loaded)


class Archive:
    """Own the archive root and the published-run overlap registry."""

    def __init__(self, root: str | Path):
        self.root = Path(root).absolute()

    def new_run_id(self) -> str:
        return str(uuid7())

    def create_staging(self, run_id: str) -> Path:
        staging_root = self.root / ".staging"
        if staging_root.is_symlink():
            raise ArchiveError(".staging cannot be a symlink")
        _ensure_directories(staging_root)
        staging = staging_root / run_id
        _ensure_inside(staging, staging_root)
        staging.mkdir()
        _fsync_directory(staging_root)
        return staging

    def has_overlap(
        self,
        source_kind: str,
        scope_id: str,
        collection_range: CollectionRange,
    ) -> bool:
        runs_root = self.root / "runs"
        if not runs_root.is_dir():
            return False
        for manifest_path in runs_root.glob("*/run.json"):
            manifest = self._read_manifest(manifest_path)
            source = manifest.get("source")
            range_data = manifest.get("collection_range")
            if not isinstance(source, dict) or not isinstance(range_data, dict):
                raise ArchiveError(
                    f"published run manifest structure is invalid: {manifest_path}"
                )
            kind = source.get("kind")
            manifest_scope_id = source.get("scope_id")
            if (
                not isinstance(kind, str)
                or not kind
                or not isinstance(manifest_scope_id, str)
                or not manifest_scope_id
            ):
                raise ArchiveError(
                    f"published run source identity is invalid: {manifest_path}"
                )
            try:
                published_range = CollectionRange.parse(
                    range_data["from"], range_data["to"]
                )
            except (ArchiveError, KeyError, TypeError) as error:
                raise ArchiveError(
                    f"published run collection range is invalid: {manifest_path}"
                ) from error
            if kind != source_kind or manifest_scope_id != scope_id:
                continue
            if collection_range.intersects(published_range):
                return True
        return False

    @staticmethod
    def _read_manifest(path: Path) -> dict[str, Any]:
        if not _is_regular_file(path):
            raise ArchiveError(f"published run manifest is not a regular file: {path}")
        try:
            with path.open(encoding="utf-8") as stream:
                value = json.load(stream)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ArchiveError(
                f"published run manifest is unreadable: {path}"
            ) from error
        if not isinstance(value, dict):
            raise ArchiveError(f"published run manifest is invalid: {path}")
        return value


class CollectionRun:
    """Build a complete run in staging, then publish it with one rename."""

    def __init__(
        self,
        archive: Archive,
        source_kind: str,
        scope_id: str,
        collection_range: CollectionRange,
        collector_version: str,
        effective_options: dict[str, Any],
        run_id: str | None = None,
    ):
        if not source_kind or not scope_id:
            raise ArchiveError("source kind and scope ID are required")
        _validate_archive_type(source_kind, "source kind")
        self.archive = archive
        self.run_id = run_id or archive.new_run_id()
        self.source_kind = source_kind
        self.scope_id = scope_id
        self.collection_range = collection_range
        self.collector_version = collector_version
        self.effective_options = effective_options
        self.started_at = _utc_now()
        if archive.has_overlap(source_kind, scope_id, collection_range):
            raise ArchiveError("collection range overlaps a published run")
        self.staging = archive.create_staging(self.run_id)
        (self.staging / "snapshots").mkdir()
        _fsync_directory(self.staging)
        self._snapshots: list[dict[str, Any]] = []
        self._evidence_facts: dict[tuple[str, str], tuple[int, str]] = {}

    @property
    def snapshot_count(self) -> int:
        """Return the number of snapshots currently staged for this run."""

        return len(self._snapshots)

    def has_staged_snapshot(self, object_kind: str, source_id: str) -> bool:
        """Return whether this run already staged a complete Artifact snapshot."""

        for entry in self._snapshots:
            if entry["object_kind"] != object_kind or entry["source_id"] != source_id:
                continue
            snapshot_root = self.staging / PurePosixPath(entry["path"])
            try:
                _validate_snapshot_filesystem(
                    snapshot_root,
                    entry["source_kind"],
                    entry["object_kind"],
                    entry["source_id"],
                )
                if not self._staged_evidence_matches(entry, snapshot_root):
                    return False
            except OSError, ArchiveError:
                return False
            return True
        return False

    def _staged_evidence_matches(
        self, entry: dict[str, Any], snapshot_root: Path
    ) -> bool:
        manifest = _read_published_object(
            snapshot_root / "snapshot.json", "snapshot manifest"
        )
        declared = _normalize_evidence_files(manifest.get("evidence_files"))
        for evidence_file in declared:
            fact = self._evidence_facts.get((entry["path"], evidence_file["path"]))
            if fact is None:
                return False
            evidence_path = snapshot_root.joinpath(
                *PurePosixPath(evidence_file["path"]).parts
            )
            if not _is_regular_file(evidence_path):
                return False
            expected_size, expected_digest = fact
            if evidence_path.stat().st_size != expected_size:
                return False
            if _sha256_file(evidence_path) != expected_digest:
                return False
        return True

    def discard_staged_snapshot(self, object_kind: str, source_id: str) -> None:
        """Remove an incomplete staged Artifact snapshot before retrying it."""

        for index, entry in enumerate(self._snapshots):
            if entry["object_kind"] != object_kind or entry["source_id"] != source_id:
                continue
            snapshot_root = self.staging / PurePosixPath(entry["path"])
            _ensure_inside(snapshot_root, self.staging / "snapshots")
            if snapshot_root.is_symlink():
                raise ArchiveError("Snapshot directory cannot be a symlink")
            if snapshot_root.exists():
                shutil.rmtree(snapshot_root)
                _fsync_directory(snapshot_root.parent)
            entry_path = entry["path"]
            self._evidence_facts = {
                key: value
                for key, value in self._evidence_facts.items()
                if key[0] != entry_path
            }
            self._snapshots.pop(index)
            return

    def write_snapshot(self, snapshot: Snapshot) -> Path:
        _validate_archive_type(snapshot.source_kind, "source kind")
        _validate_archive_type(snapshot.object_kind, "object kind")
        if snapshot.source_kind != self.source_kind:
            raise ArchiveError("Snapshot source kind must match its Collection Run")
        evidence_files = _normalize_evidence_files(snapshot.evidence_files)
        metadata = (
            _normalize_metadata(snapshot.metadata)
            if snapshot.metadata is not None
            else None
        )
        snapshots_root = self.staging / "snapshots"
        _ensure_inside(snapshots_root, self.staging)
        if not snapshots_root.is_dir():
            raise ArchiveError("Snapshot area is not a directory")
        object_root = snapshots_root / snapshot.object_kind
        _ensure_inside(object_root, snapshots_root)
        if object_root.exists():
            if not object_root.is_dir() or object_root.is_symlink():
                raise ArchiveError("Snapshot object area is not a directory")
        else:
            object_root.mkdir()
            _fsync_directory(snapshots_root)
        snapshot_root = object_root / encode_path_id(snapshot.source_id)
        snapshot_root.mkdir(exist_ok=False)
        _fsync_directory(object_root)
        manifest = {
            "format_version": FORMAT_VERSION,
            "source_kind": snapshot.source_kind,
            "object_kind": snapshot.object_kind,
            "source_id": snapshot.source_id,
            "observation_window": snapshot.observation_window,
            "evidence_files": evidence_files,
        }
        provenance = list(snapshot.selection_provenance)
        if provenance:
            manifest["selection_provenance"] = provenance
        if metadata is not None:
            manifest["metadata"] = metadata
        self._write_json(snapshot_root / "snapshot.json", manifest)
        relative_path = snapshot_root.relative_to(self.staging).as_posix()
        entry: dict[str, Any] = {
            "source_kind": snapshot.source_kind,
            "object_kind": snapshot.object_kind,
            "source_id": snapshot.source_id,
            "path": relative_path,
        }
        if provenance:
            entry["selection_provenance"] = provenance
        self._snapshots.append(entry)
        return snapshot_root

    def write_evidence(
        self, snapshot_root: Path, relative_path: str | Path, content: bytes
    ) -> Path:
        if not content:
            raise ArchiveError("evidence content must not be empty")
        destination = self._evidence_destination(snapshot_root, relative_path)
        _ensure_directories(destination.parent)
        _write_bytes_durable(destination, content)
        if destination.stat().st_size != len(content):
            raise ArchiveError("evidence file size changed during write")
        self._record_evidence_fact(
            snapshot_root,
            destination,
            len(content),
            hashlib.sha256(content).hexdigest(),
        )
        return destination

    def move_evidence(
        self, snapshot_root: Path, relative_path: str | Path, source: Path
    ) -> Path:
        _ensure_inside(source, self.staging)
        if not _is_regular_file(source):
            raise ArchiveError("evidence source is missing or not regular")
        source_size = source.stat().st_size
        if source_size <= 0:
            raise ArchiveError("evidence source must not be empty")
        destination = self._evidence_destination(snapshot_root, relative_path)
        _ensure_directories(destination.parent)
        _fsync_file(source)
        _fsync_directory(source.parent)
        source.replace(destination)
        _fsync_directory(destination.parent)
        try:
            size = destination.stat().st_size
            digest = _sha256_file(destination)
        except OSError:
            raise ArchiveError("moved evidence file is unreadable") from None
        if size != source_size:
            raise ArchiveError("moved evidence file size changed")
        if size <= 0:
            raise ArchiveError("moved evidence file must not be empty")
        self._record_evidence_fact(snapshot_root, destination, size, digest)
        return destination

    def _record_evidence_fact(
        self,
        snapshot_root: Path,
        destination: Path,
        size: int,
        digest: str,
    ) -> None:
        entry_path = snapshot_root.relative_to(self.staging).as_posix()
        if not any(entry["path"] == entry_path for entry in self._snapshots):
            raise ArchiveError("evidence destination is not a registered snapshot")
        relative = destination.relative_to(snapshot_root).as_posix()
        self._evidence_facts[(entry_path, relative)] = (size, digest)

    def _evidence_destination(
        self, snapshot_root: Path, relative_path: str | Path
    ) -> Path:
        _ensure_inside(snapshot_root, self.staging / "snapshots")
        relative = _archive_relative_path(relative_path)
        if relative == PurePosixPath("snapshot.json"):
            raise ArchiveError("snapshot.json is reserved for the Snapshot manifest")
        destination = snapshot_root.joinpath(*relative.parts)
        _ensure_inside(destination, snapshot_root)
        return destination

    def publish(self, coverage: dict[str, Any]) -> Path:
        if self.archive.has_overlap(
            self.source_kind, self.scope_id, self.collection_range
        ):
            raise ArchiveError("collection range overlaps a published run")
        completed_at = _utc_now()
        self._finalize_snapshots()
        self._validate_snapshots(completed_at)
        runs_root = self.archive.root / "runs"
        if runs_root.is_symlink():
            raise ArchiveError("published runs root cannot be a symlink")
        _ensure_directories(runs_root)
        published = runs_root / self.run_id
        if published.exists():
            raise ArchiveError("run ID already exists")
        manifest = {
            "format_version": FORMAT_VERSION,
            "run_id": self.run_id,
            "source": {"kind": self.source_kind, "scope_id": self.scope_id},
            "collection_range": self.collection_range.as_manifest(),
            "started_at": self.started_at,
            "completed_at": completed_at,
            "collector": {
                "version": self.collector_version,
                "effective_options": self.effective_options,
            },
            "coverage": coverage,
            "snapshots": self._snapshots,
        }
        self._write_json(self.staging / "run.json", manifest)
        self.staging.rename(published)
        _fsync_directory(runs_root)
        _fsync_directory(self.archive.root / ".staging")
        return published

    def _finalize_snapshots(self) -> None:
        """Add durable size and digest facts before a run becomes publishable."""
        snapshots_root = self.staging / "snapshots"
        _ensure_inside(snapshots_root, self.staging)
        if not snapshots_root.is_dir():
            raise ArchiveError("Snapshot area is not a directory")
        for entry in self._snapshots:
            snapshot_root = self.staging / PurePosixPath(entry["path"])
            _ensure_inside(snapshot_root, snapshots_root)
            manifest = _read_published_object(
                snapshot_root / "snapshot.json", "snapshot manifest"
            )
            declared = _normalize_evidence_files(manifest.get("evidence_files"))
            for evidence_file in declared:
                evidence_path = snapshot_root.joinpath(
                    *PurePosixPath(evidence_file["path"]).parts
                )
                _ensure_inside(evidence_path, snapshot_root)
                if not _is_regular_file(evidence_path):
                    raise ArchiveError(
                        "declared evidence file is missing or not regular"
                    )
                fact = self._evidence_facts.get((entry["path"], evidence_file["path"]))
                if fact is None:
                    raise ArchiveError(
                        "declared evidence file was not written through CollectionRun"
                    )
                expected_size, expected_digest = fact
                try:
                    size = evidence_path.stat().st_size
                    digest = _sha256_file(evidence_path)
                except OSError:
                    raise ArchiveError("declared evidence file is unreadable") from None
                if size != expected_size or digest != expected_digest:
                    raise ArchiveError(
                        "declared evidence file changed after it was written"
                    )
                evidence_file["size"] = size
                evidence_file["sha256"] = digest
            manifest["evidence_files"] = declared
            self._write_json(snapshot_root / "snapshot.json", manifest)

    def _validate_snapshots(self, completed_at: str) -> None:
        snapshots_root = self.staging / "snapshots"
        _ensure_inside(snapshots_root, self.staging)
        if not snapshots_root.is_dir():
            raise ArchiveError("Snapshot area is not a directory")
        completed = _parse_published_timestamp(completed_at)
        for entry in self._snapshots:
            snapshot_root = self.staging / PurePosixPath(entry["path"])
            _ensure_inside(snapshot_root, snapshots_root)
            if not snapshot_root.is_dir() or snapshot_root.is_symlink():
                raise ArchiveError("Snapshot directory is not a regular directory")
            _validate_snapshot_filesystem(
                snapshot_root,
                entry["source_kind"],
                entry["object_kind"],
                entry["source_id"],
                completed,
                verify_digests=True,
            )

    @staticmethod
    def _write_json(path: Path, value: dict[str, Any]) -> None:
        content = (
            json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _write_bytes_durable(path, content)
