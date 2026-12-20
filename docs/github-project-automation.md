# Roadmap project status automation

The project at `github.com/users/excho0/projects/4` already auto-adds open ETrader
issues and pull requests. This workflow keeps the Status field aligned with the
item's lifecycle:

- A ready pull request targeting `dev` is `In Progress`.
- A draft pull request is `Todo`; converting it to draft moves it back to `Todo`.
- Reopening an issue resets it to `Todo`.
- The existing project workflows continue to mark closed or merged items `Done`.

## Credential and access scope

GitHub's [Projects Actions guidance](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/automating-projects-using-actions)
recommends a personal access token for user-owned projects. Its Actions example
uses a classic personal access token with the `project` and `repo` scopes. The
`repo` scope can access private repositories available to the token owner, so
this credential has broader access than the project alone. Do not reuse the
general-purpose GitHub CLI token or add scopes beyond those documented by
GitHub.

Create a dedicated token with an expiration date and add it to the ETrader
repository as the Actions secret `PROJECTS_AUTOMATION_TOKEN`. Never commit the
token or put it in an application environment file. Rotate it by replacing the
repository secret. Without the secret, the workflow emits a warning and skips
the project update; other CI remains unaffected.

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
