import hashlib
import json

import pytest

from scripts.image_artifact import verify


COMMIT = "a" * 40
IMAGE = "etrader-bridge-ci:latest"
IMAGE_ID = "sha256:" + "b" * 64


@pytest.fixture
def artifact(tmp_path):
    archive = tmp_path / "bridge-image.tar"
    archive.write_bytes(b"tested image bytes")
    manifest = {
        "version": 1,
        "commit": COMMIT,
        "image": IMAGE,
        "image_id": IMAGE_ID,
        "tar_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path


def test_accepts_matching_artifact(artifact):
    assert verify(artifact, COMMIT, IMAGE) == IMAGE_ID


def test_rejects_corrupt_archive(artifact):
    (artifact / "bridge-image.tar").write_bytes(b"different image")
    with pytest.raises(ValueError, match="checksum"):
        verify(artifact, COMMIT, IMAGE)


@pytest.mark.parametrize("commit,image", [("c" * 40, IMAGE), (COMMIT, "other:latest"), ("bad", IMAGE)])
def test_rejects_wrong_identity(artifact, commit, image):
    with pytest.raises(ValueError):
        verify(artifact, commit, image)


def test_rejects_symlink_archive(artifact, tmp_path):
    archive = artifact / "bridge-image.tar"
    archive.unlink()
    archive.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="symlinks"):
        verify(artifact, COMMIT, IMAGE)


def test_container_smoke_rejects_nonisolated_configuration(monkeypatch):
    from scripts.container_release_smoke import main
    monkeypatch.delenv('ENV', raising=False)
    with pytest.raises(RuntimeError, match='isolated CI test configuration'):
        main()
