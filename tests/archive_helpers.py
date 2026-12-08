from pathlib import Path

from tracebase.archive import Archive, CollectionRange, CollectionRun, Snapshot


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


def write_session_snapshot(
    run: CollectionRun, *, source_id: str = "session-1", evidence: bool = True
) -> Path:
    snapshot_root = run.write_snapshot(
        Snapshot(
            source_kind="opencode",
            object_kind="session",
            source_id=source_id,
            observation_window=run.collection_range.as_manifest(),
            evidence_files=({"path": "session.json"},),
        )
    )
    if evidence:
        run.write_evidence(snapshot_root, "session.json", b"session")
    return snapshot_root
