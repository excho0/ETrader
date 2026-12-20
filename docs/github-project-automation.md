# Roadmap project status automation

The project at `github.com/users/excho0/projects/4` already auto-adds open ETrader
issues and pull requests. This workflow keeps the Status field aligned with the
item's lifecycle:

- Every open pull request targeting `dev`, including drafts, is `In Progress`.
- Reopening an open pull request keeps it `In Progress`.
- Reopening an issue resets it to `Todo`.
- The existing project workflows continue to mark closed or merged items `Done`.

## Credential and access scope

GitHub's [Projects Actions guidance](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/automating-projects-using-actions)
recommends a personal access token for user-owned projects and a GitHub App for
organization-owned projects. GitHub documents that fine-grained PATs do not
support projects owned by a user account in its [PAT limitations](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).
The documented user-project Actions example uses a classic PAT with `project`
and `repo` scopes. The `repo` scope can access private repositories available
to the token owner, so it is broader than this workflow's single repository.

The ETrader repository currently has no Actions secrets. Consequently,
`PROJECTS_AUTOMATION_TOKEN` is absent, and the workflow emits a warning and
skips the Projects API call. A successful workflow status does not prove that
the project item was updated. No general-purpose GitHub CLI token or other
credential should be copied into this secret. The owner must choose and
authorize a supported credential path before live project synchronization can
be enabled. Until then, update project statuses manually. Never commit a token
or put it in an application environment file.

## Fork safety

The workflow uses `pull_request_target` so it can update a user-owned project
for fork PRs. It grants no permissions to `GITHUB_TOKEN`, checks only the event
metadata, and does not check out, import, or execute code from the PR branch.
The project automation token is passed only to the `github-script` step that
makes the Projects GraphQL calls.

## Verification

The workflow tests exercise adding an item, status transitions, a missing-token
skip, and the minimal-permissions/no-checkout boundary. Live project updates
require the repository secret and are verified separately in issue #37.
