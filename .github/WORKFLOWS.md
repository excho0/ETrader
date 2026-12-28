# Repository automation

- `Bridge CI` runs lint, Python and repository automation tests, dependency
  checks, and Compose validation on pushes to `dev` or `main`, and on pull
  requests. Container build, scan, smoke checks, and image SBOM run only when
  bridge runtime or build inputs change; an unavailable or capped GitHub file
  comparison runs them conservatively. Feature-branch pushes are checked by
  the PR event, avoiding a duplicate run for the same commit.
- Pull request triage applies path labels and attempts to assign eligible
  authors for same-repository and fork PRs. It uses `pull_request_target` only
  for trusted metadata operations from the base branch. The workflow must not
  check out, build, or execute pull-request code. Assignment failures for
  external authors are reported as warnings. Missing milestones follow the
  same title-first roadmap mapping as issue triage, and existing milestones are
  preserved. Stacked-PR guidance avoids reflecting untrusted branch names into
  comments.
- This public repository has an explicit GitHub Actions event policy for
  `.github/workflows/pr-triage.yml`, allowing only `pull_request_target`.
  `.github/workflows/project-status.yml` has a separate policy allowing only
  its declared `pull_request_target` and `issues` events. GitHub's default
  policy blocks `pull_request_target` in affected public repositories unless
  an applicable policy explicitly allows it. Keep each exception scoped to
  the exact workflow path and required events. The policy is repository
  configuration, not versioned YAML, so verify it in GitHub's Actions policy
  settings or REST API after repository migration or policy changes. Both
  workflows inspect event metadata only and must never check out, build, or
  execute pull-request code.
- Issue triage runs when an issue is opened or reopened. It adds conservative
  keyword-based labels and milestones, and attempts to assign an eligible
  author. It does not post checklist comments. It is deterministic, not an AI
  analysis of the report. The title guides the primary milestone, while the
  body can add area labels; an existing milestone is preserved. Reopening can
  restore missing labels, milestone, or assignee. Financial security types do
  not by themselves imply application security. Review the classification
  manually when it is ambiguous. Never put secrets or account details in
  issues.
- Dependabot proposes grouped weekly updates for GitHub Actions and Python.
- On a successful `Bridge CI` push to `dev`, the publisher transfers the same
  image that CI built and smoke-tested and publishes a commit-SHA tag to GHCR.
  The handoff must be verified against a real dev push; if verification fails,
  disable publication and investigate #305. It does not prove image provenance
  or production readiness, deploy the image, or connect a broker.
- `Delete merged dev branches` is a manual, read-only report. Automatic
  deletion is disabled because GitHub cannot atomically check whether a PR
  uses a branch and delete its ref. The report can identify branches for
  review, but its results can become stale immediately. Repository-wide
  `delete_branch_on_merge` must remain off. See #377.
- For manual cleanup, coordinate with contributors, inspect open PR heads and
  bases and branch protection immediately before deleting, and record the
  branch name and SHA so it can be restored if needed. Do not delete branches
  in use by stacked PRs. A SHA lease alone cannot prevent the PR-usage race.

Workflows take effect after they land on the relevant default branch. This
repository's existing deployments and credentials require separate migration.
