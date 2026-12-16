# Roadmap project status automation

The project at `github.com/users/excho0/projects/4` already auto-adds open ETrader
issues and pull requests. This workflow keeps the Status field aligned with the
item's lifecycle:

- A ready pull request targeting `dev` is `In Progress`.
- A draft pull request is `Todo`; converting it to draft moves it back to `Todo`.
- Reopening an issue resets it to `Todo`.
- The existing project workflows continue to mark closed or merged items `Done`.

## Project-only credential

GitHub's [Projects Actions guidance](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/automating-projects-using-actions)
recommends a personal access token for user-owned projects. The corresponding
[REST user-project endpoint](https://docs.github.com/en/rest/projects/projects#get-a-project-for-a-user)
does not accept fine-grained personal access tokens or GitHub App access tokens.
This workflow therefore accepts a classic personal access token with **only**
the `project` scope. This scope can manage the user's Projects; it does not
grant repository access. Do not add `repo` or other scopes.

Create a token with an expiration date and add it to the ETrader repository as
the Actions secret `PROJECTS_AUTOMATION_TOKEN`. Never commit the token or put it
in an application environment file. Rotate it by replacing the repository
secret. Without the secret, the workflow emits a warning and skips the project
update; other CI remains unaffected.

## Fork safety

The workflow uses `pull_request_target` so it can update a user-owned project
for fork PRs. It grants no permissions to `GITHUB_TOKEN`, checks only the event
metadata, and does not check out, import, or execute code from the PR branch.
The project-only token is passed to the single `github-script` step that makes
the Projects GraphQL calls.

## Verification

The workflow tests exercise adding an item, status transitions, a missing-token
skip, and the minimal-permissions/no-checkout boundary. Live project updates
require the repository secret and are verified separately in issue #37.
