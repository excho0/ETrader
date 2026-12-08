# Python lockfile SBOM

Bridge CI exports a CycloneDX 1.5 artifact named `etrader-python-lock-sbom`
from the locked non-development Python dependency graph and retains it for 14
days. It is an inventory of the lockfile, not an attestation of a built image.
The export can include platform-conditional packages and omits operating-system
packages, the Python base image, and other container contents. The `uv` SBOM
export format is experimental; review output when upgrading `uv`.

CI also scans its locally built image with a pinned Syft version and publishes a
separate `etrader-image-sbom` SPDX artifact. It describes the image built in that
CI run. For successful pushes to `dev`, that same tested image is transferred
to the publish workflow and pushed to GHCR; the transfer uses an unsigned
manifest and SHA-256 checksum, not a provenance attestation. The SBOM is not
automatically tied to any image later deployed. Inspect its scope and associate
the deployment with a reviewed image digest. For a release,
separately scan for vulnerabilities and produce and verify release provenance.
Do not treat either inventory alone as proof of a vulnerability-free or
reproducible image. Track that work in
[issue #256](https://github.com/excho0/ETrader/issues/256).
