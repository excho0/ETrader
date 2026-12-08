# Python lockfile SBOM

Bridge CI exports a CycloneDX 1.5 artifact named `etrader-python-lock-sbom`
from the locked non-development Python dependency graph and retains it for 14
days. It is an inventory of the lockfile, not an attestation of a built image.
The export can include platform-conditional packages and omits operating-system
packages, the Python base image, and other container contents. The `uv` SBOM
export format is experimental; review output when upgrading `uv`.

For a release, separately scan and inventory the actual built image and produce
and verify release provenance. Do not treat this artifact alone as proof of a
vulnerability-free or reproducible image. Track that work in
[issue #256](https://github.com/excho0/ETrader/issues/256).
