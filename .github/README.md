# Repository automation

- `Bridge CI` runs tests, lint and a container build on pushes and pull requests.
- Pull request triage applies path labels and assigns eligible authors for
  same-repository PRs. Fork PRs are deliberately skipped because their workflow
  tokens are read-only. Maintainers can label them manually.
- Issue triage adds conservative keyword-based labels, attempts to assign an
  eligible author, and posts a checklist once. It is deterministic, not an AI
  analysis of the report. The title guides the primary milestone, while the
  body can add area labels; an existing milestone is preserved. Financial
  security types do not by themselves imply application security. Review the
  classification manually when it is ambiguous. Never put secrets or account
  details in issues.
- Dependabot proposes grouped weekly updates for GitHub Actions and Python.
- On a successful `Bridge CI` push to `dev`, the publisher transfers the same
  image that CI built and smoke-tested and publishes a commit-SHA tag to GHCR.
  The handoff must be verified against a real dev push; if verification fails,
  disable publication and investigate #305. It does not prove image provenance
  or production readiness, deploy the image, or connect a broker.
- Automatic branch cleanup is currently disabled. Its SHA-lease improvement
  does not resolve a concurrent newly opened PR; see #157 and #377 before
  re-enabling it. Do not assume merged branches are deleted automatically.

Workflows take effect after they land on the relevant default branch. This
repository's existing deployments and credentials require separate migration.
