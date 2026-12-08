"""Transfer the exact tested Docker image between trusted CI workflows."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path


HEX = re.compile(r"[0-9a-f]{64}\Z")
COMMIT = re.compile(r"[0-9a-f]{40}\Z")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def verify(directory: Path, commit: str, image: str) -> str:
    if not COMMIT.fullmatch(commit):
        raise ValueError("invalid expected commit")
    manifest_path = directory / "manifest.json"
    archive = directory / "bridge-image.tar"
    if manifest_path.is_symlink() or archive.is_symlink():
        raise ValueError("artifact must not contain symlinks")
    if manifest_path.stat().st_size > 4096:
        raise ValueError("manifest is too large")
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict) or set(manifest) != {
        "commit", "image", "image_id", "tar_sha256", "version"
    }:
        raise ValueError("invalid manifest")
    if manifest["version"] != 1 or manifest["commit"] != commit or manifest["image"] != image:
        raise ValueError("artifact identity mismatch")
    image_id, checksum = manifest["image_id"], manifest["tar_sha256"]
    if not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id):
        raise ValueError("invalid image ID")
    if not isinstance(checksum, str) or not HEX.fullmatch(checksum) or digest(archive) != checksum:
        raise ValueError("artifact checksum mismatch")
    return image_id


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("create", "verify"))
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    if args.operation == "verify":
        print(verify(args.directory, args.commit, args.image))
        return
    if not COMMIT.fullmatch(args.commit):
        raise ValueError("invalid commit")
    args.directory.mkdir(parents=True, exist_ok=False)
    image_id = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", args.image], text=True
    ).strip()
    if not IMAGE_ID.fullmatch(image_id):
        raise ValueError("invalid image ID")
    archive = args.directory / "bridge-image.tar"
    subprocess.run(["docker", "image", "save", "--output", str(archive), args.image], check=True)
    manifest = {"version": 1, "commit": args.commit, "image": args.image,
                "image_id": image_id, "tar_sha256": digest(archive)}
    (args.directory / "manifest.json").write_text(json.dumps(manifest) + "\n")


if __name__ == "__main__":
    main()
