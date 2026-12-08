import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from tracebase import archive as archive_module
from tracebase.archive import (
    Archive,
    ArchiveError,
    CollectionRange,
    CollectionRun,
    Snapshot,
    load_published_archive,
)


def build_run(
    archive: Archive,
    from_text: str = "2026-01-01T00:00:00+00:00",
    to_text: str = "2026-01-01T01:00:00+00:00",
) -> CollectionRun:
    return CollectionRun(
        archive,
        "opencode",
        "instance-1",
        CollectionRange.parse(from_text, to_text),
        collector_version="test",
        effective_options={},
    )


def write_snapshot(run: CollectionRun) -> Path:
    snapshot_root = run.write_snapshot(
        Snapshot(
            source_kind="opencode",
            object_kind="session",
            source_id="session-1",
            observation_window=run.collection_range.as_manifest(),
            evidence_files=({"path": "session.json"},),
        )
    )
    run.write_evidence(snapshot_root, "session.json", b"session")
    return snapshot_root


def test_publish_records_size_and_digest(tmp_path: Path) -> None:
    archive = Archive(tmp_path)
    run = build_run(archive)
    snapshot_root = write_snapshot(run)
    relative = snapshot_root.relative_to(run.staging)

    published = run.publish({})

    manifest = json.loads((published / relative / "snapshot.json").read_text())
    assert manifest["evidence_files"] == [
        {
            "path": "session.json",
            "size": len(b"session"),
            "sha256": hashlib.sha256(b"session").hexdigest(),
        }
    ]
    loaded = load_published_archive(tmp_path, verify_digests=True)
    assert loaded[0].snapshots[0].evidence["session.json"] == b"session"


def test_overlap_check_rejects_corrupt_run_manifest(tmp_path: Path) -> None:
    run_root = tmp_path / "runs/corrupt"
    run_root.mkdir(parents=True)
    (run_root / "run.json").write_text("{", encoding="utf-8")

    with pytest.raises(ArchiveError, match="unreadable"):
        Archive(tmp_path).has_overlap(
            "opencode",
            "instance-1",
            CollectionRange.parse(
                "2026-01-01T00:00:00+00:00", "2026-01-01T01:00:00+00:00"
            ),
        )


def test_write_evidence_rejects_empty_content(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    snapshot_root = run.write_snapshot(
        Snapshot(
            source_kind="opencode",
            object_kind="session",
            source_id="session-1",
            observation_window=run.collection_range.as_manifest(),
            evidence_files=({"path": "session.json"},),
        )
    )

    with pytest.raises(ArchiveError, match="empty"):
        run.write_evidence(snapshot_root, "session.json", b"")


def test_publish_rejects_evidence_truncated_after_write(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    snapshot_root = write_snapshot(run)
    (snapshot_root / "session.json").write_bytes(b"ses")

    with pytest.raises(ArchiveError, match="changed after it was written"):
        run.publish({})

    assert run.staging.exists()
    assert not (tmp_path / "runs").exists()


def test_publish_rejects_declared_evidence_never_written(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    run.write_snapshot(
        Snapshot(
            source_kind="opencode",
            object_kind="session",
            source_id="session-1",
            observation_window=run.collection_range.as_manifest(),
            evidence_files=({"path": "session.json"},),
        )
    )

    with pytest.raises(ArchiveError, match=r"missing|not written through"):
        run.publish({})

    assert run.staging.exists()
    assert not (tmp_path / "runs").exists()


def test_load_checks_size_and_optional_digest(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    snapshot_root = write_snapshot(run)
    published = run.publish({})
    del snapshot_root

    evidence_path = next(published.glob("snapshots/session/*/session.json"))
    evidence_path.write_bytes(b"SESSion")

    assert load_published_archive(tmp_path)
    with pytest.raises(ArchiveError, match="digest"):
        load_published_archive(tmp_path, verify_digests=True)


def test_failed_evidence_write_leaves_no_publishable_run(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    snapshot_root = run.write_snapshot(
        Snapshot(
            source_kind="opencode",
            object_kind="session",
            source_id="session-1",
            observation_window=run.collection_range.as_manifest(),
            evidence_files=({"path": "session.json"},),
        )
    )

    with (
        patch.object(
            archive_module, "_write_bytes_durable", side_effect=OSError("simulated")
        ),
        pytest.raises(OSError, match="simulated"),
    ):
        run.write_evidence(snapshot_root, "session.json", b"session")

    with pytest.raises(ArchiveError, match=r"missing|not written through"):
        run.publish({})
    assert run.staging.exists()
    assert not (tmp_path / "runs").exists()


def test_interrupted_replace_removes_temporary_file(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    snapshot_root = run.write_snapshot(
        Snapshot(
            source_kind="opencode",
            object_kind="session",
            source_id="session-1",
            observation_window=run.collection_range.as_manifest(),
            evidence_files=({"path": "session.json"},),
        )
    )

    # The ChatGPT wrapper converts SIGTERM into KeyboardInterrupt, so this is
    # the same unwind path as a signal during the atomic replace.
    with (
        patch.object(archive_module.os, "replace", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        run.write_evidence(snapshot_root, "session.json", b"session")

    assert not (snapshot_root / "session.json").exists()
    assert list(snapshot_root.glob(".session.json.*.tmp")) == []
    assert run.staging.exists()


def test_publish_write_failure_keeps_staging(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    write_snapshot(run)
    original = archive_module.CollectionRun._write_json

    def fail_run_manifest(path: Path, value: dict[str, object]) -> None:
        if path.name == "run.json":
            raise OSError("simulated run manifest failure")
        original(path, value)

    with (
        patch.object(
            archive_module.CollectionRun,
            "_write_json",
            staticmethod(fail_run_manifest),
        ),
        pytest.raises(OSError, match="simulated run manifest failure"),
    ):
        run.publish({})

    assert run.staging.exists()
    assert not list((tmp_path / "runs").iterdir())


def test_restart_ignores_incomplete_staging(tmp_path: Path) -> None:
    archive = Archive(tmp_path)
    stale = build_run(archive)
    write_snapshot(stale)

    current = build_run(
        archive,
        from_text="2026-01-02T00:00:00+00:00",
        to_text="2026-01-02T01:00:00+00:00",
    )
    write_snapshot(current)
    published = current.publish({})

    assert stale.staging.exists()
    loaded = load_published_archive(tmp_path)
    assert len(loaded) == 1
    assert loaded[0].manifest["run_id"] == published.name


def test_fsync_is_used_for_files_and_directories(tmp_path: Path) -> None:
    run = build_run(Archive(tmp_path))
    write_snapshot(run)
    real_fsync = os.fsync

    with patch.object(archive_module.os, "fsync", wraps=real_fsync) as fsync:
        run.publish({})

    assert fsync.call_count >= 3
