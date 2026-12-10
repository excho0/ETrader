# Python lockfile SBOM

Bridge CI exports a CycloneDX 1.5 artifact named `etrader-python-lock-sbom`
from the locked non-development Python dependency graph and retains it for 14
days. It is an inventory of the lockfile, not an attestation of a built image.
The export can include platform-conditional packages and omits operating-system
packages, the Python base image, and other container contents. The `uv` SBOM
export format is experimental; review output when upgrading `uv`.

CI also scans its locally built image with a pinned Syft version and uploads an
`etrader-image-sbom` SPDX artifact. For successful pushes to `dev`, a pinned reusable publish workflow runs inside the same Bridge CI run and
downloads both the tested image and that SBOM, verifies the image transfer, pushes the image to GHCR, then publishes
GitHub artifact attestations for the image provenance and SPDX SBOM. Both
attestations bind to the digest read back from GHCR after the push. The
attestation action is pinned to a verified release commit.

Verify the published image with GitHub CLI:

```sh
gh attestation verify oci://ghcr.io/excho0/etrader/ib-bridge@sha256:<digest> \
  -R excho0/ETrader
```

The Dockerfile pins the official Python 3.13 slim base by manifest digest.
Bridge CI currently builds and tests the final image on `linux/amd64`; no
multi-platform release is claimed. A deliberate base-image update means
reviewing the official Python image's supported tags and digest, updating the
pin, then passing the full build, scan and isolated smoke checks before
publication. Debian packages are upgraded from the current Debian repositories
at build time and the resulting image is scanned for fixed high and critical
vulnerabilities. This favors timely OS security fixes over bit-for-bit rebuilds;
APT repository state and package contents remain variable inputs and are not
snapshot-pinned.

The Python dependency SBOM is lock-derived; the image SBOM includes the built
container. Neither an SBOM nor a provenance attestation proves the image is
vulnerability-free, safe to deploy, or bit-for-bit reproducible. Consumers
must verify the attestation and review the exact image digest they deploy.
Track remaining base-image, OS-package and rebuild variability work in
[issue #256](https://github.com/excho0/ETrader/issues/256).
