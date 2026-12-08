"""Exercise workflow scripts with a fake GitHub API, without side effects."""

import json
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_external_actions_are_pinned_to_full_commit_shas() -> None:
    for path in (ROOT / '.github' / 'workflows').glob('*.yml'):
        workflow = yaml.safe_load(path.read_text())
        for job in workflow.get('jobs', {}).values():
            for step in job.get('steps', []):
                action = step.get('uses')
                if action and not action.startswith('./'):
                    assert re.fullmatch(r'[^@]+@[0-9a-f]{40}', action), f'{path.name}: {action}'


def run_script(workflow: str, harness: str) -> None:
    path = ROOT / ".github" / "workflows" / f"{workflow}.yml"
    data = yaml.safe_load(path.read_text())
    job = next(iter(data["jobs"].values()))
    script = next(step["with"]["script"] for step in job["steps"] if "script" in step.get("with", {}))
    js = "const script = " + json.dumps(script) + ";\n" + harness
    subprocess.run(["node", "-e", js], check=True, capture_output=True, text=True)


def test_delete_workflow_preserves_active_or_changed_branches() -> None:
    run_script("delete-merged-dev-branch", r"""
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      (async () => {
        const deleted = []; let prs = []; let sha = 'abc'; let protectedBranch = false;
        const github = {paginate: async () => prs, rest: {
          pulls: {list: () => {}},
          repos: {getBranch: async () => ({data: {protected: protectedBranch, commit: {sha}}})},
          git: {deleteRef: async x => deleted.push(x.ref)}
        }};
        const context = {repo: {owner: 'owner', repo: 'repo'}, payload: {pull_request: {head: {ref: 'codex/test', sha: 'abc'}}}};
        const core = {info: () => {}};
        await run(github, context, core);
        if (deleted.length !== 1) throw Error('eligible branch not deleted');
        prs = [{base: {ref: 'codex/test'}, head: {ref: 'other'}}];
        await run(github, context, core);
        prs = []; sha = 'changed'; await run(github, context, core);
        sha = 'abc'; protectedBranch = true; await run(github, context, core);
        if (deleted.length !== 1) throw Error('protected, changed or in-use branch deleted');
      })().catch(e => { console.error(e); process.exit(1); });
    """)


def test_issue_triage_is_idempotent_and_selects_milestone() -> None:
    run_script("issue-triage", r"""
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      (async () => {
        let labels = [], assignees = [], milestones = [], comments = [];
        const listMilestones = () => {}, listComments = () => {};
        const github = {paginate: async f => f === listMilestones ? [{number: 2, title: '01 - Secure foundation'}] : comments,
          rest: {issues: {listMilestones, listComments,
            addLabels: async x => labels = x.labels, update: async x => milestones.push(x.milestone),
            checkUserCanBeAssigned: async () => {}, addAssignees: async x => assignees = x.assignees,
            createComment: async x => comments.push({body: x.body})}}};
        const context = {repo: {owner: 'owner', repo: 'repo'}, payload: {issue: {
          number: 1, title: 'Risk and auth token', body: '', assignees: [], milestone: null, user: {login: 'owner'}}}};
        const core = {info: () => {}};
        await run(github, context, core); await run(github, context, core);
        if (!labels.includes('area:risk') || !labels.includes('area:security') || milestones[0] !== 2 ||
            assignees[0] !== 'owner' || comments.length !== 1) throw Error('triage failed');
        context.payload.issue.title = 'בעיית סיכון ואבטחה בחוזים';
        comments = [];
        await run(github, context, core);
        if (!labels.includes('area:risk') || !labels.includes('area:security') || !labels.includes('area:contracts'))
          throw Error('Hebrew triage failed');
        if (!comments[0]?.body.includes('רשימת בדיקה ראשונית')) throw Error('Hebrew checklist missing');
      })().catch(e => { console.error(e); process.exit(1); });
    """)
