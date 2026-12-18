from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import atomic_lab.importing.lichess_staging as staging


RUN_ID = "12345678-1234-5678-9234-567812345678"


def _record(game_id: str = "game123", created_at: int = 1704110400000, pgn: str = '[Event "A"]\n\n1. e4 *\n') -> dict[str, object]:
    return {"id": game_id, "createdAt": created_at, "pgn": pgn}


def _writer(tmp_path: Path, **kwargs):
    return staging.LichessChunkWriter(tmp_path, RUN_ID, 1, **kwargs)


def test_deterministic_serialization_and_exact_pgn_roundtrip(tmp_path: Path) -> None:
    pgn = 'Unicode: ♞\n[Tag "quotes \\" and \\\\"]\n\n1. e4 e5 *\n'
    line = staging.serialize_staging_record(_record("abc123", 42, pgn))
    assert line == (
        json.dumps(
            _record("abc123", 42, pgn),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    assert staging.parse_staging_record_line(line).pgn == pgn
    assert staging.parse_staging_record_line(line).createdAt == 42


def test_game_id_contract_does_not_add_character_restrictions() -> None:
    record = _record("game\x01id")
    assert staging.parse_staging_record_line(
        staging.serialize_staging_record(record)
    ).id == "game\x01id"


def test_deep_json_failures_are_typed() -> None:
    depth = 30_000
    deep = b'{"id":"x","createdAt":0,"pgn":"x","unused":' + b"[" * depth + b"0" + b"]" * depth + b"}"
    with pytest.raises(staging.StagingRecordError):
        staging.parse_staging_record_line(deep)

    with pytest.raises(staging.StagingManifestError):
        staging._strict_object(b'{"x":' + b"[" * depth + b"0" + b"]" * depth + b"}", "manifest")


def test_16_mib_serialized_record_limit_is_preserved() -> None:
    candidate = "x" * staging.MAX_RECORD_BYTES
    with pytest.raises(staging.StagingLimitError):
        staging.serialize_staging_record(_record(pgn=candidate))

    overhead = len(staging.serialize_staging_record(_record(pgn="x"))) - 1
    exact_pgn = "x" * (staging.MAX_RECORD_BYTES - overhead)
    encoded = staging.serialize_staging_record(_record(pgn=exact_pgn))
    assert len(encoded) <= staging.MAX_RECORD_BYTES


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"id": "", "createdAt": 1, "pgn": "1. e4 *"},
        {"id": "a", "createdAt": True, "pgn": "1. e4 *"},
        {"id": "a", "createdAt": -1, "pgn": "1. e4 *"},
        {"id": "a", "createdAt": 1, "pgn": 123},
        {"id": "a", "createdAt": 1, "pgn": ""},
    ],
)
def test_invalid_records_are_typed(record: dict[str, object]) -> None:
    with pytest.raises(staging.StagingRecordError):
        staging.serialize_staging_record(record)


def test_uuid_path_validation_and_partial_creation(tmp_path: Path) -> None:
    for bad in ("", "nope", " 12345678-1234-5678-9234-567812345678"):
        with pytest.raises(staging.StagingPathError):
            staging.validate_run_uuid(bad)
    with pytest.raises(staging.StagingPathError):
        staging.validate_chunk_sequence(0)
    missing_root = tmp_path / "not-created" / "by-layout"
    staging.staging_layout(missing_root, RUN_ID, 1)
    assert not missing_root.exists()
    layout = staging.staging_layout(tmp_path, RUN_ID, 1)
    assert layout.partial_path.parent == tmp_path / RUN_ID
    assert not layout.run_dir.exists()

    writer = _writer(tmp_path)
    assert writer.layout.partial_path.is_file()
    writer.write_record(_record())
    writer.abort()
    assert writer.layout.partial_path.is_file()
    assert not writer.layout.payload_path.exists()


def test_linked_root_is_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory links unavailable")
    with pytest.raises(staging.StagingPathError):
        staging.staging_layout(linked, RUN_ID, 1)


def test_linked_run_directory_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "run-target"
    target.mkdir()
    linked_run = root / RUN_ID
    try:
        linked_run.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory links unavailable")
    with pytest.raises(staging.StagingPathError):
        staging.staging_layout(root, RUN_ID, 1)


def _create_junction(link: Path, target: Path) -> bool:
    if os.name != "nt":
        return False
    result = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows junction behavior")
def test_real_junction_at_root_and_run_directory_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    root_junction = tmp_path / "root-junction"
    if not _create_junction(root_junction, target):
        pytest.skip("cannot create Windows junction")
    try:
        with pytest.raises(staging.StagingPathError):
            staging.staging_layout(root_junction, RUN_ID, 1)
    finally:
        root_junction.rmdir()

    root = tmp_path / "root"
    root.mkdir()
    run_target = tmp_path / "run-target"
    run_target.mkdir()
    run_junction = root / RUN_ID
    if not _create_junction(run_junction, run_target):
        pytest.skip("cannot create Windows junction")
    try:
        with pytest.raises(staging.StagingPathError):
            staging.staging_layout(root, RUN_ID, 1)
    finally:
        run_junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="Win32 file attribute API")
def test_get_file_attributes_uses_typed_win32_signature_and_flags_reparse(
    tmp_path: Path, monkeypatch
) -> None:
    from ctypes import wintypes

    existing = tmp_path / "entry"
    existing.write_text("x")

    class FakeFunction:
        argtypes = None
        restype = None

        def __call__(self, path: str) -> int:
            return 0x400

    function = FakeFunction()
    kernel = SimpleNamespace(GetFileAttributesW=function)
    monkeypatch.setattr(staging.ctypes, "WinDLL", lambda *args, **kwargs: kernel)
    assert staging._is_reparse_or_link(existing)
    assert function.argtypes == [wintypes.LPCWSTR]
    assert function.restype is wintypes.DWORD


@pytest.mark.skipif(os.name != "nt", reason="Win32 file attribute API")
def test_get_file_attributes_sentinel_fails_closed(tmp_path: Path, monkeypatch) -> None:
    from ctypes import wintypes

    existing = tmp_path / "entry"
    existing.write_text("x")

    class FakeFunction:
        argtypes = None
        restype = None

        def __call__(self, path: str) -> int:
            return wintypes.DWORD(-1).value

    kernel = SimpleNamespace(GetFileAttributesW=FakeFunction())
    monkeypatch.setattr(staging.ctypes, "WinDLL", lambda *args, **kwargs: kernel)
    monkeypatch.setattr(staging.ctypes, "set_last_error", lambda error: None)
    last_error = [2]
    monkeypatch.setattr(staging.ctypes, "get_last_error", lambda: last_error[0])
    assert not staging._is_reparse_or_link(existing)
    last_error[0] = 5
    with pytest.raises(staging.StagingPathError, match="cannot inspect Windows"):
        staging._is_reparse_or_link(existing)


def test_record_and_byte_bounds(tmp_path: Path) -> None:
    writer = _writer(tmp_path, max_record_count=1, max_chunk_bytes=4096)
    writer.write_record(_record())
    with pytest.raises(staging.StagingLimitError):
        writer.write_record(_record("game456"))
    writer.abort()

    writer = _writer(tmp_path / "bytes", max_chunk_bytes=10)
    with pytest.raises(staging.StagingLimitError):
        writer.write_record(_record())
    writer.abort()


def test_checkpoint_metadata_and_seal(tmp_path: Path) -> None:
    assert staging.DEFAULT_MAX_RECORD_COUNT == 5_000
    writer = _writer(tmp_path)
    checkpoint = writer.flush_checkpoint()
    assert checkpoint.byte_offset == 0
    assert checkpoint.record_count == 0

    writer.write_record(_record("first"))
    checkpoint = writer.flush_checkpoint()
    assert checkpoint.byte_offset == writer.payload_bytes
    assert checkpoint.record_count == 1
    assert checkpoint.run_uuid == RUN_ID
    assert checkpoint.chunk_sequence == 1
    assert checkpoint.prefix_sha256 == writer._digest.hexdigest()
    assert checkpoint.to_payload() == staging.serialize_checkpoint(checkpoint)
    assert staging.parse_checkpoint(checkpoint.to_payload()) == checkpoint
    staging.verify_partial_checkpoint(writer.layout, checkpoint)

    metadata = writer.prepare_seal()
    assert writer.layout.seal_path.is_file()
    assert staging._read_seal(writer.layout) == metadata
    assert metadata.run_uuid == RUN_ID
    assert metadata.chunk_sequence == 1
    assert metadata.record_count == 1
    assert metadata.first_id == "first"
    assert metadata.last_id == "first"
    assert len(metadata.sha256) == 64


def test_publish_manifest_roundtrip_and_sequential_read(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("first", 1, "[Event \"First\"]\n\n1. e4 *\n"))
    writer.write_record(_record("second", 2, " exact PGN \n\n1. d4 d5 *\n"))
    metadata = writer.prepare_seal()
    manifest = staging.publish_chunk(writer.layout, metadata)

    verified = staging.verify_chunk(writer.layout)
    assert verified.record_count == 2
    assert manifest.payload_byte_length == writer.payload_bytes
    records = list(staging.iter_chunk_records(writer.layout))
    assert [record.id for record in records] == ["first", "second"]
    assert records[1].pgn == " exact PGN \n\n1. d4 d5 *\n"
    assert not writer.layout.partial_path.exists()


def test_checksum_and_manifest_identity_fail_closed(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    staging.publish_chunk(writer.layout, metadata)

    with writer.layout.payload_path.open("ab") as stream:
        stream.write(b"x")
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_chunk(writer.layout)

    writer.layout.payload_path.write_bytes(b"{}")
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_chunk(writer.layout)


def test_truncated_and_malformed_payloads_fail(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    staging.publish_chunk(writer.layout, metadata)
    writer.layout.payload_path.write_bytes(
        writer.layout.payload_path.read_bytes().rstrip(b"\n")
    )
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_chunk(writer.layout)

    writer.layout.payload_path.write_bytes(b"{bad json}\n")
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_chunk(writer.layout)


def test_missing_manifest_missing_payload_and_final_conflicts(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_chunk(writer.layout)
    staging.publish_chunk(writer.layout, metadata)
    writer.layout.payload_path.unlink()
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_chunk(writer.layout)

    writer2 = _writer(tmp_path / "conflict")
    writer2.write_record(_record("x"))
    metadata2 = writer2.prepare_seal()
    writer2.layout.payload_path.write_bytes(b"existing")
    with pytest.raises(staging.StagingPublishError):
        staging.publish_chunk(writer2.layout, metadata2)
    assert writer2.layout.partial_path.exists()


def test_crash_between_payload_and_manifest_publication_is_ambiguous(tmp_path: Path, monkeypatch) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_publish = staging._publish_no_replace
    calls = 0

    def fail_manifest(source: Path, destination: Path) -> None:
        nonlocal calls
        calls += 1
        if destination == writer.layout.manifest_path:
            raise staging.StagingPublishError("injected manifest rename failure")
        return real_publish(source, destination)

    monkeypatch.setattr(staging, "_publish_no_replace", fail_manifest)
    with pytest.raises(staging.StagingPublishError):
        staging.publish_chunk(writer.layout, metadata)
    assert writer.layout.payload_path.is_file()
    assert not writer.layout.manifest_path.exists()
    assert not writer.layout.partial_path.exists()
    assert writer.layout.seal_path.is_file()
    monkeypatch.setattr(staging, "_publish_no_replace", real_publish)
    recovered = staging.recover_chunk(writer.layout)
    assert recovered.record_count == 1
    assert writer.layout.manifest_path.is_file()
    assert not writer.layout.seal_path.exists()


def test_simulated_posix_link_success_unlink_failure_recovers_same_inode_publication(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_unlink = staging._unlink_source

    def fail_partial_unlink(path: Path) -> None:
        if path == writer.layout.partial_path:
            raise OSError("injected unlink failure")
        real_unlink(path)

    monkeypatch.setattr(staging, "_unlink_source", fail_partial_unlink)
    with pytest.raises(staging.StagingPublishError, match="both names retained"):
        staging._publish_posix_link(
            writer.layout.partial_path, writer.layout.payload_path
        )
    assert writer.layout.partial_path.exists()
    assert writer.layout.payload_path.exists()
    assert os.path.samefile(writer.layout.partial_path, writer.layout.payload_path)

    monkeypatch.setattr(staging, "_unlink_source", real_unlink)
    manifest = staging._validate_finalization_metadata(writer.layout, metadata)
    if os.name == "nt":
        # Explicit POSIX hard-link recovery seam; Windows does not infer this state.
        staging._reconcile_posix_duplicate_payload(writer.layout, manifest)
    recovered = staging.recover_chunk(writer.layout)
    assert recovered.record_count == 1
    assert not writer.layout.partial_path.exists()
    assert writer.layout.manifest_path.exists()


def test_simulated_posix_publication_reconciles_link_unlink_failure(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_unlink = staging._unlink_source
    fail_once = [True]

    def fail_first_unlink(path: Path) -> None:
        if path == writer.layout.partial_path and fail_once[0]:
            fail_once[0] = False
            raise OSError("injected first source unlink failure")
        real_unlink(path)

    monkeypatch.setattr(staging, "_is_windows", lambda: False)
    monkeypatch.setattr(staging, "_unlink_source", fail_first_unlink)
    published = staging.publish_chunk(writer.layout, metadata)

    assert published.record_count == 1
    assert fail_once == [False]
    assert not writer.layout.partial_path.exists()
    assert writer.layout.payload_path.exists()
    assert writer.layout.manifest_path.exists()
    assert not writer.layout.seal_path.exists()


def test_simulated_posix_duplicate_with_different_inodes_is_retained(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    writer.layout.payload_path.write_bytes(writer.layout.partial_path.read_bytes())
    manifest = staging._validate_finalization_metadata(writer.layout, metadata)

    with pytest.raises(staging.StagingPublishError, match="distinct files"):
        staging._reconcile_posix_duplicate_payload(writer.layout, manifest)
    assert writer.layout.partial_path.exists()
    assert writer.layout.payload_path.exists()
    assert not os.path.samefile(writer.layout.partial_path, writer.layout.payload_path)


def test_simulated_posix_corrupt_same_inode_payload_is_retained(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    os.link(writer.layout.partial_path, writer.layout.payload_path)
    with writer.layout.payload_path.open("ab") as stream:
        stream.write(b"corruption")
    manifest = staging._validate_finalization_metadata(writer.layout, metadata)

    with pytest.raises(staging.StagingPublishError, match="truncated|mismatch"):
        staging._reconcile_posix_duplicate_payload(writer.layout, manifest)
    assert writer.layout.partial_path.exists()
    assert writer.layout.payload_path.exists()
    assert os.path.samefile(writer.layout.partial_path, writer.layout.payload_path)


def test_simulated_posix_reconciliation_unlink_failure_preserves_both_names(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    os.link(writer.layout.partial_path, writer.layout.payload_path)
    manifest = staging._validate_finalization_metadata(writer.layout, metadata)

    def fail_unlink(path: Path) -> None:
        raise OSError("injected reconciliation unlink failure")

    monkeypatch.setattr(staging, "_unlink_source", fail_unlink)
    with pytest.raises(staging.StagingPublishError, match="both names retained"):
        staging._reconcile_posix_duplicate_payload(writer.layout, manifest)
    assert writer.layout.partial_path.exists()
    assert writer.layout.payload_path.exists()
    assert os.path.samefile(writer.layout.partial_path, writer.layout.payload_path)


def test_recovery_after_manifest_publish_retries_without_overwrite(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_verify = staging.verify_chunk

    def fail_post_publish_verification(layout: staging.StagingLayout):
        raise staging.StagingVerificationError("injected post-publication verification failure")

    monkeypatch.setattr(staging, "verify_chunk", fail_post_publish_verification)
    with pytest.raises(staging.StagingPublishError):
        staging.publish_chunk(writer.layout, metadata)
    assert writer.layout.payload_path.exists()
    assert writer.layout.manifest_path.exists()
    assert writer.layout.seal_path.exists()
    original_payload_identity = os.stat(writer.layout.payload_path).st_ino
    original_manifest = writer.layout.manifest_path.read_bytes()

    monkeypatch.setattr(staging, "verify_chunk", real_verify)
    recovered = staging.recover_chunk(writer.layout)
    assert recovered.record_count == 1
    assert os.stat(writer.layout.payload_path).st_ino == original_payload_identity
    assert writer.layout.manifest_path.read_bytes() == original_manifest
    assert not writer.layout.seal_path.exists()


def test_corrupt_and_wrong_identity_seals_are_retained(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    writer.prepare_seal()
    original_seal = writer.layout.seal_path.read_bytes()

    writer.layout.seal_path.write_bytes(b"{broken")
    with pytest.raises(staging.StagingPublishError):
        staging.recover_chunk(writer.layout)
    assert writer.layout.partial_path.exists()
    assert writer.layout.seal_path.exists()

    seal = json.loads(original_seal)
    seal["run_uuid"] = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    writer.layout.seal_path.write_text(
        json.dumps(seal, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    with pytest.raises(staging.StagingPublishError):
        staging.recover_chunk(writer.layout)
    assert writer.layout.partial_path.exists()
    assert writer.layout.seal_path.exists()


def test_seal_payload_digest_disagreement_does_not_publish(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    seal = json.loads(writer.layout.seal_path.read_bytes())
    seal["sha256"] = "0" * 64
    writer.layout.seal_path.write_text(
        json.dumps(seal, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    with pytest.raises(staging.StagingPublishError):
        staging.publish_chunk(writer.layout, metadata)
    assert writer.layout.partial_path.exists()
    assert writer.layout.seal_path.exists()
    assert not writer.layout.payload_path.exists()


def test_corrupt_final_manifest_is_not_overwritten_during_recovery(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    staging.publish_chunk(writer.layout, writer.prepare_seal())
    writer.layout.manifest_path.write_bytes(b"{broken")
    corrupt_manifest = writer.layout.manifest_path.read_bytes()

    with pytest.raises(staging.StagingPublishError):
        staging.recover_chunk(writer.layout)
    assert writer.layout.payload_path.exists()
    assert writer.layout.manifest_path.read_bytes() == corrupt_manifest
    assert not writer.layout.seal_path.exists()


def test_valid_looking_wrong_identity_manifest_is_retained(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    staging.publish_chunk(writer.layout, writer.prepare_seal())
    manifest = json.loads(writer.layout.manifest_path.read_bytes())
    manifest["run_uuid"] = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    wrong_identity = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    writer.layout.manifest_path.write_bytes(wrong_identity)

    with pytest.raises(staging.StagingPublishError):
        staging.recover_chunk(writer.layout)
    assert writer.layout.payload_path.exists()
    assert writer.layout.manifest_path.read_bytes() == wrong_identity
    assert not writer.layout.seal_path.exists()


def test_recovery_after_manifest_before_seal_cleanup_and_after_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_unlink = staging._unlink_seal

    def fail_cleanup(layout: staging.StagingLayout) -> None:
        raise OSError("injected post-manifest seal cleanup failure")

    monkeypatch.setattr(staging, "_unlink_seal", fail_cleanup)
    with pytest.raises(staging.StagingPublishError, match="seal remains"):
        staging.publish_chunk(writer.layout, metadata)
    assert writer.layout.payload_path.exists()
    assert writer.layout.manifest_path.exists()
    assert writer.layout.seal_path.exists()

    monkeypatch.setattr(staging, "_unlink_seal", real_unlink)
    recovered = staging.recover_chunk(writer.layout)
    assert recovered.record_count == 1
    assert not writer.layout.seal_path.exists()
    assert staging.recover_chunk(writer.layout).record_count == 1


def test_payload_publish_failure_leaves_partial_and_no_final(tmp_path: Path, monkeypatch) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_publish = staging._publish_no_replace

    def fail_payload(source: Path, destination: Path) -> None:
        raise staging.StagingPublishError("injected payload rename failure")

    monkeypatch.setattr(staging, "_publish_no_replace", fail_payload)
    with pytest.raises(staging.StagingPublishError):
        staging.publish_chunk(writer.layout, metadata)
    assert writer.layout.partial_path.is_file()
    assert not writer.layout.payload_path.exists()
    monkeypatch.setattr(staging, "_publish_no_replace", real_publish)
    assert staging.recover_chunk(writer.layout).record_count == 1


def test_manifest_preparation_fsync_failure_retains_temp_for_reconciliation(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    metadata = writer.prepare_seal()
    real_fsync = staging._fsync_file

    def fail_temp(path: Path) -> None:
        if path.name.endswith(".tmp"):
            raise staging.StagingSealError("injected manifest fsync failure")
        real_fsync(path)

    monkeypatch.setattr(staging, "_fsync_file", fail_temp)
    with pytest.raises(staging.StagingPublishError):
        staging.publish_chunk(writer.layout, metadata)
    assert writer.layout.payload_path.is_file()
    assert not writer.layout.partial_path.exists()
    assert not writer.layout.manifest_path.exists()
    temps = list(writer.layout.run_dir.glob(".*.tmp"))
    assert len(temps) == 1
    monkeypatch.setattr(staging, "_fsync_file", real_fsync)
    assert staging.recover_chunk(writer.layout).record_count == 1
    assert temps[0].exists()


def test_short_durable_checkpoint_prefix_fails(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    checkpoint = writer.flush_checkpoint()
    writer.layout.partial_path.write_bytes(writer.layout.partial_path.read_bytes()[:-1])
    with pytest.raises(staging.StagingVerificationError):
        staging.verify_partial_checkpoint(writer.layout, checkpoint)


def test_mismatched_checkpoint_count_fails(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("first"))
    writer.write_record(_record("second"))
    checkpoint = writer.flush_checkpoint()
    mismatched = replace(checkpoint, record_count=checkpoint.record_count - 1)
    with pytest.raises(staging.StagingVerificationError, match="record count mismatch"):
        staging.verify_partial_checkpoint(writer.layout, mismatched)
    assert writer.layout.partial_path.is_file()


def test_uncheckpointed_trailing_bytes_are_left_untouched(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("checkpointed"))
    checkpoint = writer.flush_checkpoint()
    partial_before = writer.layout.partial_path.read_bytes()
    trailing = staging.serialize_staging_record(_record("uncheckpointed"))
    with writer.layout.partial_path.open("ab", buffering=0) as stream:
        stream.write(trailing)
        stream.write(b"\n")
    partial_after = writer.layout.partial_path.read_bytes()

    assert staging.verify_partial_checkpoint(writer.layout, checkpoint) == checkpoint
    assert partial_after.startswith(partial_before)
    assert partial_after[len(partial_before):] == trailing + b"\n"


def test_partial_record_reader_yields_only_durable_prefix(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    first = _record("first", pgn='[Event "first"]\n\n1. e4 *\n')
    second = _record("second", pgn='[Event "second"]\n\n1. d4 *\n')
    writer.write_record(first)
    checkpoint = writer.flush_checkpoint()
    writer.write_record(second)
    writer.abort()
    before = writer.layout.partial_path.read_bytes()

    records = list(staging.iter_partial_staging_records(writer.layout, checkpoint))

    assert [(record.id, record.createdAt, record.pgn) for record in records] == [
        (first["id"], first["createdAt"], first["pgn"])
    ]
    assert writer.layout.partial_path.read_bytes() == before


def test_partial_record_reader_rejects_corrupt_prefix_without_mutation(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.abort()
    original = writer.layout.partial_path.read_bytes()
    corrupted = original.replace(b"durable", b"mutated", 1)
    writer.layout.partial_path.write_bytes(corrupted)

    with pytest.raises(staging.StagingVerificationError, match="SHA-256"):
        list(staging.iter_partial_staging_records(writer.layout, checkpoint))

    assert writer.layout.partial_path.read_bytes() == corrupted


def test_resume_verifies_then_truncates_only_trailing_bytes(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("checkpointed"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("not-durable"))
    writer.abort()
    assert writer.layout.partial_path.stat().st_size > checkpoint.byte_offset

    resumed = staging.LichessChunkWriter.resume(
        tmp_path, RUN_ID, 1, staging.parse_checkpoint(checkpoint.to_payload())
    )
    assert resumed.record_count == 1
    assert resumed.payload_bytes == checkpoint.byte_offset
    assert resumed.first_id == resumed.last_id == "checkpointed"
    assert resumed.layout.partial_path.stat().st_size == checkpoint.byte_offset
    resumed.write_record(_record("second"))
    resumed.prepare_seal()
    staging.publish_chunk(
        resumed.layout,
        staging._read_seal(resumed.layout),
    )
    assert [r.id for r in staging.iter_chunk_records(resumed.layout)] == [
        "checkpointed",
        "second",
    ]


def test_resume_rejects_bad_prefix_hash_without_truncating(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()
    before = writer.layout.partial_path.read_bytes()
    bad = replace(checkpoint, prefix_sha256="0" * 64)
    with pytest.raises(staging.StagingVerificationError, match="SHA-256"):
        staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, bad)
    assert writer.layout.partial_path.read_bytes() == before


def test_resume_rejects_same_size_prefix_mutation_without_truncating(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("game123"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()
    before = writer.layout.partial_path.read_bytes()
    mutated_prefix = before[:checkpoint.byte_offset].replace(b"game123", b"game124", 1)
    assert len(mutated_prefix) == checkpoint.byte_offset
    mutated = mutated_prefix + before[checkpoint.byte_offset:]
    writer.layout.partial_path.write_bytes(mutated)

    with pytest.raises(staging.StagingVerificationError, match="SHA-256"):
        staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, checkpoint)
    assert writer.layout.partial_path.read_bytes() == mutated


def test_resume_truncates_torn_post_checkpoint_bytes(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.abort()
    trailing = staging.serialize_staging_record(_record("trailing"))
    with writer.layout.partial_path.open("ab", buffering=0) as stream:
        stream.write(trailing[: len(trailing) // 2])
    assert writer.layout.partial_path.stat().st_size > checkpoint.byte_offset

    resumed = staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, checkpoint)
    assert resumed.record_count == 1
    assert resumed.payload_bytes == checkpoint.byte_offset
    assert resumed.layout.partial_path.stat().st_size == checkpoint.byte_offset
    resumed.abort()


def test_resume_rejects_too_short_file_and_wrong_identity_without_changes(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.abort()
    before = writer.layout.partial_path.read_bytes()

    wrong_identity = replace(
        checkpoint, run_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    )
    with pytest.raises(staging.StagingVerificationError, match="run identity"):
        staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, wrong_identity
        )
    assert writer.layout.partial_path.read_bytes() == before

    wrong_chunk = replace(checkpoint, chunk_sequence=2)
    with pytest.raises(staging.StagingVerificationError, match="chunk identity"):
        staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, wrong_chunk)
    assert writer.layout.partial_path.read_bytes() == before

    writer.layout.partial_path.write_bytes(before[:-1])
    too_short = writer.layout.partial_path.read_bytes()
    with pytest.raises(staging.StagingVerificationError, match="shorter"):
        staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, checkpoint)
    assert writer.layout.partial_path.read_bytes() == too_short


def test_resume_rejects_bad_boundary_without_mutation(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.abort()
    payload = writer.layout.partial_path.read_bytes()
    bad_boundary = replace(
        checkpoint,
        byte_offset=checkpoint.byte_offset - 1,
        prefix_sha256=hashlib.sha256(payload[:-1]).hexdigest(),
    )
    with pytest.raises(staging.StagingVerificationError, match="record boundary"):
        staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, bad_boundary)
    assert writer.layout.partial_path.read_bytes() == payload


def test_resume_rejects_checkpoint_count_before_truncation(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()
    before = writer.layout.partial_path.read_bytes()
    mismatch = replace(checkpoint, record_count=checkpoint.record_count + 1)

    with pytest.raises(staging.StagingVerificationError, match="record count mismatch"):
        staging.LichessChunkWriter.resume(tmp_path, RUN_ID, 1, mismatch)
    assert writer.layout.partial_path.read_bytes() == before


def test_resume_truncate_failure_returns_no_writer_and_preserves_bytes(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()
    before = writer.layout.partial_path.read_bytes()

    def fail_truncate(stream, offset: int) -> None:
        raise OSError("injected truncate failure")

    monkeypatch.setattr(staging, "_truncate_to_checkpoint", fail_truncate)
    resumed = None
    with pytest.raises(staging.StagingSealError):
        resumed = staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, checkpoint
        )
    assert resumed is None
    assert writer.layout.partial_path.read_bytes() == before


def test_resume_fsync_failure_after_truncation_returns_no_writer(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()

    def fail_fsync(stream, path: Path) -> None:
        raise OSError("injected fsync failure")

    monkeypatch.setattr(staging, "_fsync_open_file", fail_fsync)
    resumed = None
    with pytest.raises(staging.StagingSealError):
        resumed = staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, checkpoint
        )
    assert resumed is None
    assert writer.layout.partial_path.stat().st_size == checkpoint.byte_offset


def test_resume_mutation_between_validation_and_truncation_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()
    real_truncate = staging._truncate_to_checkpoint

    def mutate_then_truncate(stream, offset: int) -> None:
        stream.seek(0)
        prefix = stream.read(offset)
        mutated = prefix.replace(b"durable", b"mutated", 1)
        assert len(mutated) == len(prefix)
        stream.seek(0)
        stream.write(mutated)
        stream.flush()
        real_truncate(stream, offset)

    monkeypatch.setattr(staging, "_truncate_to_checkpoint", mutate_then_truncate)
    resumed = None
    with pytest.raises(
        staging.StagingVerificationError,
        match="changed after truncation|SHA-256 mismatch",
    ):
        resumed = staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, checkpoint
        )
    assert resumed is None
    assert writer.layout.partial_path.stat().st_size == checkpoint.byte_offset


def test_resume_post_truncation_digest_mismatch_returns_no_writer(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()
    real_measure = staging._measure_checkpoint_prefix
    calls = [0]

    def mismatched_post_digest(stream, checkpoint, *, require_exact_size=False):
        calls[0] += 1
        stats = real_measure(
            stream,
            checkpoint,
            require_exact_size=require_exact_size,
        )
        if calls[0] == 2:
            return replace(stats, digest=hashlib.sha256(b"post-truncation mismatch"))
        return stats

    monkeypatch.setattr(
        staging,
        "_measure_checkpoint_prefix",
        mismatched_post_digest,
    )
    resumed = None
    with pytest.raises(
        staging.StagingVerificationError,
        match="changed after truncation",
    ):
        resumed = staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, checkpoint
        )
    assert resumed is None
    assert calls[0] == 2
    assert writer.layout.partial_path.stat().st_size == checkpoint.byte_offset


def test_resume_lock_acquisition_failure_returns_no_writer(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.abort()

    def fail_lock(layout):
        raise staging.StagingLockError("injected exclusive lock failure")

    monkeypatch.setattr(staging, "_acquire_chunk_operation_lock", fail_lock)
    resumed = None
    with pytest.raises(staging.StagingLockError, match="lock failure"):
        resumed = staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, checkpoint
        )
    assert resumed is None


def test_two_processes_cannot_cooperatively_resume_same_chunk(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    checkpoint = writer.flush_checkpoint()
    writer.write_record(_record("tail"))
    writer.abort()

    script = (
        "import sys,time\n"
        "import atomic_lab.importing.lichess_staging as s\n"
        "root=sys.argv[1]\n"
        "w=s.LichessChunkWriter(root,'12345678-1234-5678-9234-567812345678',1)\n"
        "w.abort()\n"
        "raise SystemExit('partial already exists')\n"
    )
    # The child cannot be the same writer created above. Instead, resume the
    # existing checkpoint in one process and hold the resumed writer open.
    checkpoint_json = checkpoint.to_payload().decode("utf-8")
    script = (
        "import sys,time,json\n"
        "import atomic_lab.importing.lichess_staging as s\n"
        "root=sys.argv[1]\n"
        "payload=sys.argv[2].encode('utf-8')\n"
        "cp=s.parse_checkpoint(payload)\n"
        "w=s.LichessChunkWriter.resume("
        "root,'12345678-1234-5678-9234-567812345678',1,cp)\n"
        "print('ready',flush=True)\n"
        "time.sleep(1.5)\n"
        "w.abort()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(
        Path(__file__).resolve().parents[2] / "src"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path), checkpoint_json],
        cwd=str(Path(__file__).resolve().parents[2]),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"

    with pytest.raises(staging.StagingLockError, match="operation lock"):
        staging.LichessChunkWriter.resume(
            tmp_path, RUN_ID, 1, checkpoint
        )
    process.wait(timeout=5)
    assert process.returncode == 0

    resumed = staging.LichessChunkWriter.resume(
        tmp_path, RUN_ID, 1, checkpoint
    )
    assert resumed.record_count == checkpoint.record_count
    resumed.abort()


def test_cooperating_writer_operation_lock_is_not_reentrant_for_new_writer(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    writer.flush_checkpoint()
    with pytest.raises(staging.StagingLockError, match="already held"):
        _writer(tmp_path)
    writer.abort()


def test_wrong_thread_lock_release_preserves_handle_until_owner_releases(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    handle = writer._operation_lock
    assert handle is not None
    before_fd = handle.fd
    key = handle.key

    result = []

    def wrong_release() -> None:
        try:
            handle.release()
        except Exception as exc:
            result.append(exc)

    thread = threading.Thread(target=wrong_release)
    thread.start()
    thread.join()
    assert len(result) == 1
    assert isinstance(result[0], staging.StagingThreadAffinityError)
    assert handle.active
    assert handle.fd is before_fd
    assert key in staging._OPERATION_LOCKS
    assert writer._file is not None and not writer._file.closed

    handle.release()
    assert not handle.active
    assert key not in staging._OPERATION_LOCKS
    writer._operation_lock = None
    writer.abort()


def _subprocess_lock_result(root: Path, chunk_sequence: int = 1) -> str:
    script = (
        "import sys\n"
        "import atomic_lab.importing.lichess_staging as s\n"
        f"layout=s.staging_layout(sys.argv[1],'{RUN_ID}',int(sys.argv[2]))\n"
        "try:\n"
        " h=s._acquire_chunk_operation_lock(layout)\n"
        " h.release()\n"
        " print('acquired')\n"
        "except s.StagingLockError:\n"
        " print('blocked')\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    result = subprocess.run(
        [sys.executable, "-c", script, str(root), str(chunk_sequence)],
        cwd=str(Path(__file__).resolve().parents[2]),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.mark.parametrize(
    "release_order",
    [
        (0, 1, 2),
        (2, 0, 1),
        (1, 2, 0),
    ],
)
def test_reentrant_handles_keep_os_lock_until_last_release(
    tmp_path: Path,
    release_order: tuple[int, int, int],
) -> None:
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 1))
    layout = staging.staging_layout(tmp_path, RUN_ID, 1)
    handles = [
        staging._acquire_chunk_operation_lock(layout),
        staging._acquire_chunk_operation_lock(layout, reentrant=True),
        staging._acquire_chunk_operation_lock(layout, reentrant=True),
    ]
    assert _subprocess_lock_result(tmp_path) == "blocked"

    for index in release_order[:-1]:
        handles[index].release()
        assert not handles[index].active
        assert _subprocess_lock_result(tmp_path) == "blocked"
        remaining = [handle for handle in handles if handle.active]
        assert remaining
        assert remaining[0].fd == handles[0].fd

    handles[release_order[-1]].release()
    assert all(not handle.active for handle in handles)
    assert _subprocess_lock_result(tmp_path) == "acquired"


def test_releasing_original_handle_first_preserves_nested_lock(tmp_path: Path) -> None:
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 1))
    layout = staging.staging_layout(tmp_path, RUN_ID, 1)
    handle_a = staging._acquire_chunk_operation_lock(layout)
    handle_b = staging._acquire_chunk_operation_lock(layout, reentrant=True)
    fd = handle_a.fd

    handle_a.release()
    assert not handle_a.active
    assert handle_b.active
    assert handle_b.fd == fd
    os.fstat(fd)
    assert _subprocess_lock_result(tmp_path) == "blocked"

    handle_b.release()
    assert _subprocess_lock_result(tmp_path) == "acquired"


def test_releasing_nested_handle_first_preserves_original_lock(tmp_path: Path) -> None:
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 1))
    layout = staging.staging_layout(tmp_path, RUN_ID, 1)
    handle_a = staging._acquire_chunk_operation_lock(layout)
    handle_b = staging._acquire_chunk_operation_lock(layout, reentrant=True)

    handle_b.release()
    assert not handle_b.active
    assert handle_a.active
    os.fstat(handle_a.fd)
    assert _subprocess_lock_result(tmp_path) == "blocked"

    handle_a.release()
    assert _subprocess_lock_result(tmp_path) == "acquired"


def test_reentrant_handle_release_is_individually_idempotent(tmp_path: Path, monkeypatch) -> None:
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 1))
    layout = staging.staging_layout(tmp_path, RUN_ID, 1)
    handle_a = staging._acquire_chunk_operation_lock(layout)
    handle_b = staging._acquire_chunk_operation_lock(layout, reentrant=True)
    fd = handle_a.fd
    real_close = os.close
    closed_descriptors = []

    def count_close(descriptor: int) -> None:
        if descriptor == fd:
            closed_descriptors.append(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(staging.os, "close", count_close)
    handle_a.release()
    handle_a.release()
    assert handle_b.active
    assert closed_descriptors == []
    assert _subprocess_lock_result(tmp_path) == "blocked"

    handle_b.release()
    handle_b.release()
    assert closed_descriptors == [fd]
    assert _subprocess_lock_result(tmp_path) == "acquired"


def test_wrong_thread_release_does_not_change_reentrant_reference_count(
    tmp_path: Path,
) -> None:
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 1))
    layout = staging.staging_layout(tmp_path, RUN_ID, 1)
    handle_a = staging._acquire_chunk_operation_lock(layout)
    handle_b = staging._acquire_chunk_operation_lock(layout, reentrant=True)
    entry = handle_a.entry
    references_before = entry.references
    errors = []

    def wrong_release() -> None:
        try:
            handle_a.release()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=wrong_release)
    thread.start()
    thread.join()
    assert len(errors) == 1
    assert isinstance(errors[0], staging.StagingThreadAffinityError)
    assert handle_a.active and handle_b.active
    assert entry.references == references_before == 2
    assert staging._OPERATION_LOCKS[entry.key] is entry

    handle_a.release()
    assert handle_b.active
    handle_b.release()


def test_operation_locks_are_independent_per_chunk(tmp_path: Path) -> None:
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 1))
    staging._ensure_layout_dirs(staging.staging_layout(tmp_path, RUN_ID, 2))
    first = staging._acquire_chunk_operation_lock(
        staging.staging_layout(tmp_path, RUN_ID, 1)
    )
    second = staging._acquire_chunk_operation_lock(
        staging.staging_layout(tmp_path, RUN_ID, 2)
    )
    first.release()
    assert _subprocess_lock_result(tmp_path, 1) == "acquired"
    assert _subprocess_lock_result(tmp_path, 2) == "blocked"
    second.release()
    assert _subprocess_lock_result(tmp_path, 2) == "acquired"


def test_wrong_thread_writer_close_preserves_payload_and_lock(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    payload_before = writer.layout.partial_path.read_bytes()
    errors = []

    def wrong_close() -> None:
        try:
            writer.close()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=wrong_close)
    thread.start()
    thread.join()
    assert len(errors) == 1
    assert isinstance(errors[0], staging.StagingThreadAffinityError)
    assert writer._file is not None and not writer._file.closed
    assert writer._operation_lock is not None and writer._operation_lock.active
    assert writer.layout.partial_path.read_bytes() == payload_before

    writer.close()
    assert writer._file is not None and writer._file.closed
    assert writer._operation_lock is None
    assert writer.layout.partial_path.is_file()


def test_wrong_thread_abort_preserves_writer(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("durable"))
    payload_before = writer.layout.partial_path.read_bytes()
    errors = []

    def wrong_abort() -> None:
        try:
            writer.abort()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=wrong_abort)
    thread.start()
    thread.join()
    assert len(errors) == 1
    assert isinstance(errors[0], staging.StagingThreadAffinityError)
    assert writer._file is not None and not writer._file.closed
    assert writer._operation_lock is not None and writer._operation_lock.active
    assert writer.layout.partial_path.read_bytes() == payload_before

    writer.abort()
    assert writer._file is not None and writer._file.closed
    assert writer._operation_lock is None
    assert writer.layout.partial_path.is_file()


def test_wrong_thread_write_and_prepare_seal_are_affinity_bound(
    tmp_path: Path,
) -> None:
    writer = _writer(tmp_path)
    count_before = writer.record_count
    errors = []

    def wrong_operations() -> None:
        try:
            writer.write_record(_record("wrong-thread"))
        except Exception as exc:
            errors.append(exc)
        try:
            writer.prepare_seal()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=wrong_operations)
    thread.start()
    thread.join()
    assert len(errors) == 2
    assert all(isinstance(exc, staging.StagingThreadAffinityError) for exc in errors)
    assert writer.record_count == count_before
    assert not writer._poisoned
    assert writer._file is not None and not writer._file.closed
    assert writer._operation_lock is not None and writer._operation_lock.active
    writer.abort()


def test_writer_context_manager_normal_exit_releases_lock(tmp_path: Path) -> None:
    with _writer(tmp_path) as writer:
        writer.write_record(_record("context"))
        writer.flush_checkpoint()
        assert writer._operation_lock is not None

    assert writer._file is not None and writer._file.closed
    assert writer._operation_lock is None
    assert writer.layout.partial_path.is_file()

    reacquired_lock = staging._acquire_chunk_operation_lock(writer.layout)
    assert reacquired_lock.active
    reacquired_lock.release()


def test_writer_context_manager_exception_preserves_partial_and_releases_lock(
    tmp_path: Path,
) -> None:
    writer = None
    with pytest.raises(RuntimeError, match="expected"):
        with _writer(tmp_path) as writer:
            writer.write_record(_record("preserved"))
            writer.flush_checkpoint()
            raise RuntimeError("expected context failure")

    assert writer is not None
    assert writer._file is not None and writer._file.closed
    assert writer._operation_lock is None
    assert writer.layout.partial_path.is_file()
    assert writer.layout.partial_path.read_bytes()

    checkpoint = staging.DurableCheckpoint(
        run_uuid=RUN_ID,
        chunk_sequence=1,
        byte_offset=writer.payload_bytes,
        record_count=writer.record_count,
        prefix_sha256=staging.hashlib.sha256(
            writer.layout.partial_path.read_bytes()
        ).hexdigest(),
    )
    reacquired = staging.LichessChunkWriter.resume(
        tmp_path, RUN_ID, 1, checkpoint
    )
    assert reacquired._operation_lock is not None
    reacquired.abort()


def test_writer_close_and_abort_are_idempotent(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record("idempotent"))
    writer.close()
    writer.close()
    writer.abort()
    assert writer._operation_lock is None
    assert writer.layout.partial_path.is_file()


def test_failed_os_unlock_is_observable_and_cleans_registry(
    tmp_path: Path, monkeypatch
) -> None:
    writer = _writer(tmp_path)
    handle = writer._operation_lock
    assert handle is not None

    def fail_unlock(*args, **kwargs):
        raise OSError("injected unlock failure")

    if os.name == "nt":
        import msvcrt

        real_unlock = msvcrt.locking
        monkeypatch.setattr(msvcrt, "locking", fail_unlock)
    else:
        import fcntl

        real_unlock = fcntl.flock
        monkeypatch.setattr(fcntl, "flock", fail_unlock)

    with pytest.raises(
        staging.StagingLockError,
        match="OS unlock failed.*retryable",
    ):
        handle.release()

    assert handle.active
    assert handle.key in staging._OPERATION_LOCKS
    assert handle.fd is not None
    os.fstat(handle.fd)
    assert _subprocess_lock_result(tmp_path) == "blocked"

    if os.name == "nt":
        monkeypatch.setattr(msvcrt, "locking", real_unlock)
    else:
        monkeypatch.setattr(fcntl, "flock", real_unlock)

    handle.release()
    assert not handle.active
    assert handle.key not in staging._OPERATION_LOCKS
    assert _subprocess_lock_result(tmp_path) == "acquired"
    writer._operation_lock = None
    writer.abort()


def test_checkpoint_identity_is_bound_to_run_and_chunk(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    checkpoint = writer.flush_checkpoint()
    with pytest.raises(staging.StagingVerificationError, match="run identity"):
        staging.verify_partial_checkpoint(
            writer.layout,
            replace(checkpoint, run_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        )
    with pytest.raises(staging.StagingVerificationError, match="chunk identity"):
        staging.verify_partial_checkpoint(
            writer.layout, replace(checkpoint, chunk_sequence=2)
        )


def test_empty_chunk_cannot_be_sealed_or_published(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    with pytest.raises(staging.StagingSealError, match="empty"):
        writer.prepare_seal()
    assert not writer.layout.seal_path.exists()
    assert not writer.layout.payload_path.exists()
    empty_metadata = staging.ChunkFinalizationMetadata(
        run_uuid=RUN_ID,
        chunk_sequence=1,
        record_count=0,
        payload_byte_length=0,
        sha256=hashlib.sha256(b"").hexdigest(),
        first_id=None,
        last_id=None,
    )
    with pytest.raises(staging.StagingPublishError, match="empty"):
        staging.publish_chunk(writer.layout, empty_metadata)


def test_manifest_serialization_raises_manifest_error() -> None:
    manifest = staging.ChunkManifest(
        manifest_format_version=1,
        run_uuid=RUN_ID,
        chunk_sequence=1,
        record_count=1,
        payload_byte_length=1,
        sha256="0" * 64,
        first_id="x",
        last_id="x",
        payload_format_version=object(),  # type: ignore[arg-type]
    )
    with pytest.raises(staging.StagingManifestError):
        manifest.to_payload()


def test_writer_is_poisoned_after_partial_write_failure(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    delegate = writer._file

    class PartialFailure:
        closed = False

        def __init__(self) -> None:
            self.called = False

        def write(self, data: bytes) -> int:
            if not self.called:
                self.called = True
                return max(1, len(data) // 2)
            raise OSError("injected partial write failure")

        def close(self) -> None:
            self.closed = True
            delegate.close()

    writer._file = PartialFailure()
    with pytest.raises(staging.StagingSealError):
        writer.write_record(_record())
    with pytest.raises(staging.StagingSealError, match="poisoned"):
        writer.write_record(_record("again"))
    writer.abort()


def test_seal_temporary_is_retained_on_seal_sync_failure(tmp_path: Path, monkeypatch) -> None:
    writer = _writer(tmp_path)
    writer.write_record(_record())
    real_fsync = staging._fsync_file

    def fail_seal_temp(path: Path) -> None:
        if path.name.startswith(".chunk-000001.seal.") and path.name.endswith(".tmp"):
            raise staging.StagingSealError("injected seal sync failure")
        real_fsync(path)

    monkeypatch.setattr(staging, "_fsync_file", fail_seal_temp)
    with pytest.raises(staging.StagingSealError):
        writer.prepare_seal()
    assert writer.layout.partial_path.is_file()
    assert not writer.layout.seal_path.exists()
    assert list(writer.layout.run_dir.glob(".chunk-000001.seal.*.tmp"))


def test_cleanup_never_deletes_active_partial(tmp_path: Path) -> None:
    writer = _writer(tmp_path)
    partial = writer.layout.partial_path
    writer.write_record(_record())
    writer.close()
    assert partial.is_file()
    assert not writer.layout.payload_path.exists()


def _lock_layout(tmp_path: Path, chunk_sequence: int = 1):
    staging._ensure_layout_dirs(
        staging.staging_layout(tmp_path, RUN_ID, chunk_sequence)
    )
    return staging.staging_layout(tmp_path, RUN_ID, chunk_sequence)


def test_unlock_failure_keeps_ownership_and_allows_retry(
    tmp_path: Path, monkeypatch
) -> None:
    layout = _lock_layout(tmp_path)
    handle = staging._acquire_chunk_operation_lock(layout)
    entry = handle.entry
    fd = handle.fd
    assert fd is not None
    real_unlock = staging._unlock_chunk_lock_descriptor
    unlock_attempts = []

    def fail_once(descriptor: int) -> None:
        if not unlock_attempts:
            unlock_attempts.append(descriptor)
            raise OSError("injected unlock failure")
        real_unlock(descriptor)

    monkeypatch.setattr(staging, "_unlock_chunk_lock_descriptor", fail_once)
    with pytest.raises(staging.StagingLockError, match="retryable"):
        handle.release()

    assert handle.active
    assert entry.references == 1
    assert entry.registered
    assert staging._OPERATION_LOCKS[handle.key] is entry
    assert staging.pending_descriptor_cleanup() == ()
    os.fstat(fd)
    assert _subprocess_lock_result(tmp_path) == "blocked"

    handle.release()
    assert not handle.active
    assert handle.key not in staging._OPERATION_LOCKS
    assert entry.references == 0 and not entry.registered
    assert staging.pending_descriptor_cleanup() == ()
    assert _subprocess_lock_result(tmp_path) == "acquired"


def _run_isolated_ambiguous_close_case(tmp_path: Path, outcome: str, reentrant: bool) -> str:
    script = r'''
import os
import subprocess
import sys
import atomic_lab.importing.lichess_staging as s

root, run_id, outcome, reentrant_text = sys.argv[1:]
layout = s.staging_layout(root, run_id, 1)
s._ensure_layout_dirs(layout)
first = s._acquire_chunk_operation_lock(layout)
second = s._acquire_chunk_operation_lock(layout, reentrant=True) if reentrant_text == "yes" else None
fd = first.fd
assert fd is not None
real_close = os.close
attempts = []

def fail_close(descriptor):
    if descriptor == fd:
        attempts.append(descriptor)
        if len(attempts) == 1:
            if outcome == "after":
                real_close(descriptor)
            raise OSError("injected ambiguous close result")
    real_close(descriptor)

s.os.close = fail_close
if second is not None:
    first.release()
    assert not first.active and second.active
    assert first.entry.references == 1
    assert s.pending_descriptor_cleanup() == ()
handle = second if second is not None else first
handle.release()
handle.release()
assert not handle.active
assert attempts == [fd]
diagnostics = s.pending_descriptor_cleanup()
assert len(diagnostics) == 1
item = diagnostics[0]
assert item.state == "close_outcome_unknown"
assert item.retryable is False
assert item.fd is None and item.device is None and item.inode is None
assert s.retry_pending_descriptor_cleanup() == 0
with s._OPERATION_ACQUIRE_GUARD:
    assert s._retry_pending_descriptor_cleanup_locked() == 0
assert len(s.pending_descriptor_cleanup()) == 1

def unexpected_pre_acquisition_cleanup():
    raise AssertionError("acquisition must not act on ambiguous descriptors")

s._retry_pending_descriptor_cleanup_locked = unexpected_pre_acquisition_cleanup
replacement = s._acquire_chunk_operation_lock(layout)
s._retry_pending_descriptor_cleanup_locked = lambda: 0
replacement_fd = replacement.fd
assert replacement.active and replacement_fd is not None
assert os.fstat(replacement_fd).st_ino == os.stat(layout.lock_path if hasattr(layout, "lock_path") else layout.run_dir / ".chunk-000001.operation.lock").st_ino
reused = replacement_fd == fd
if outcome == "after":
    assert reused
os.fstat(replacement_fd)
assert s.retry_pending_descriptor_cleanup() == 0
assert os.fstat(replacement_fd).st_ino == os.stat(layout.run_dir / ".chunk-000001.operation.lock").st_ino

probe = """import sys
import atomic_lab.importing.lichess_staging as s
l = s.staging_layout(sys.argv[1], sys.argv[2], 1)
try:
    h = s._acquire_chunk_operation_lock(l)
    h.release()
    print("acquired")
except s.StagingLockError:
    print("blocked")
"""
env = os.environ.copy()
result = subprocess.run(
    [sys.executable, "-c", probe, root, run_id],
    capture_output=True, text=True, env=env, check=False,
)
assert result.returncode == 0, result.stderr
assert result.stdout.strip() == "blocked"

s.os.close = real_close
replacement.release()
if second is not None:
    assert first.entry.references == 0 and not first.entry.registered
assert attempts == [fd]
assert s.pending_descriptor_cleanup() == diagnostics
print(f"outcome={outcome};reentrant={reentrant_text};fd_reused={reused};close_attempts={len(attempts)}")
'''
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(tmp_path),
            RUN_ID,
            outcome,
            "yes" if reentrant else "no",
        ],
        cwd=str(Path(__file__).resolve().parents[2]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize("outcome", ["before", "after"])
@pytest.mark.parametrize("reentrant", [False, True])
def test_ambiguous_close_is_never_retried_and_new_holder_is_safe(
    tmp_path: Path,
    outcome: str,
    reentrant: bool,
) -> None:
    report = _run_isolated_ambiguous_close_case(tmp_path, outcome, reentrant)
    assert report.startswith(f"outcome={outcome};")
    assert f"reentrant={'yes' if reentrant else 'no'}" in report
    assert "close_attempts=1" in report
    if outcome == "after":
        assert "fd_reused=True" in report


def test_diagnostics_do_not_block_independent_chunk_acquisition(tmp_path: Path) -> None:
    script = r'''
import os, sys
import atomic_lab.importing.lichess_staging as s
root, run_id = sys.argv[1:]
l1=s.staging_layout(root, run_id, 1)
l2=s.staging_layout(root, run_id, 2)
s._ensure_layout_dirs(l1); s._ensure_layout_dirs(l2)
h=s._acquire_chunk_operation_lock(l1); fd=h.fd; real=os.close; calls=[]
def fail(n):
    if n == fd:
        real(n); calls.append(n); raise OSError("close happened then failed")
    real(n)
s.os.close=fail; h.release()
assert calls == [fd] and len(s.pending_descriptor_cleanup()) == 1
other=s._acquire_chunk_operation_lock(l2)
assert other.active and s.retry_pending_descriptor_cleanup() == 0
os.fstat(other.fd)
s.os.close=real; other.release()
print("independent-lock-ok")
'''
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), RUN_ID],
        cwd=str(Path(__file__).resolve().parents[2]),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "independent-lock-ok"
