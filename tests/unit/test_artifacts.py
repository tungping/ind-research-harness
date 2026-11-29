"""Unit tests for content-addressed ArtifactStore."""

import hashlib
from pathlib import Path

import pytest

from irh.infrastructure.artifacts.store import ArtifactStore


def test_artifact_store_and_retrieve(temp_dir: Path) -> None:
    store = ArtifactStore(temp_dir)
    data = b"ComputeCo-A reports Q2 server accelerator demand up 120% YoY."
    expected_hash = hashlib.sha256(data).hexdigest()

    rec = store.store(data, media_type="text/plain", synthetic=True)
    assert rec.sha256 == expected_hash
    assert rec.byte_size == len(data)
    assert rec.synthetic is True
    assert store.exists(expected_hash) is True

    # Retrieve and verify content
    retrieved = store.retrieve(expected_hash)
    assert retrieved == data


def test_artifact_store_deduplication(temp_dir: Path) -> None:
    store = ArtifactStore(temp_dir)
    data = b"Identical source announcement bytes."
    rec1 = store.store(data)
    rec2 = store.store(data)
    assert rec1.sha256 == rec2.sha256


def test_artifact_store_detects_tampered_bytes(temp_dir: Path) -> None:
    store = ArtifactStore(temp_dir)
    data = b"Original uncorrupted bytes."
    rec = store.store(data)

    target_file = store.artifacts_base / rec.sha256[:2] / rec.sha256
    # Tamper with file
    target_file.write_bytes(b"Tampered corrupted bytes!")

    with pytest.raises(ValueError, match="corrupted"):
        store.retrieve(rec.sha256)


def test_artifact_retrieve_missing_raises(temp_dir: Path) -> None:
    store = ArtifactStore(temp_dir)
    fake_hash = "a" * 64
    with pytest.raises(FileNotFoundError):
        store.retrieve(fake_hash)
