# Repository automation

- `Bridge CI` runs tests, lint and a container build on pushes and pull requests.
- Pull request triage applies path labels and assigns eligible authors for
  same-repository PRs. Fork PRs are deliberately skipped because their workflow
  tokens are read-only. Maintainers can label them manually.
- Issue triage adds conservative keyword-based labels, attempts to assign an
  eligible author, and posts a checklist once. It is deterministic, not an AI
  analysis of the report. Never put secrets or account details in issues.
- Dependabot proposes grouped weekly updates for GitHub Actions and Python.
- A successful `Bridge CI` push to `dev` uploads the tested image for one day. The publish workflow downloads it from
  that exact run, checks its commit, checksum and image ID, and publishes a
  commit-SHA-tagged image to GHCR. This is not a signed provenance attestation. It does not deploy, connect a broker, or enable
  orders. Repository package permissions and GitHub Actions availability still
  need to be verified after merging these workflows.
- After a PR merges into `dev`, automation deletes its source branch only if it
  is local to the repository, unprotected, unchanged, and unused by open PRs.

Workflows take effect after they land on the relevant default branch. This
repository's existing deployments and credentials require separate migration.
