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
      const run = new AsyncFunction('github', 'context', 'core', 'require', script);
      (async () => {
        const deleted = []; let prs = []; let sha = 'abc'; let protectedBranch = false; let race = false;
        process.env.GH_TOKEN = 'test-token';
        const fakeRequire = name => {
          if (name === 'fs') return {mkdtempSync: () => '/tmp/fake', rmSync: () => {}};
          if (name === 'os') return {tmpdir: () => '/tmp'};
          if (name === 'path') return {join: (...args) => args.join('/')};
          if (name === 'child_process') return {execFileSync: (file, args, options) => {
            if (args.includes('push')) {
              if (!args.includes('--force-with-lease=refs/heads/codex/test:abc')) throw Error('missing lease');
              if (args.join(' ').includes('test-token')) throw Error('token in arguments');
              if (!options.env.GIT_CONFIG_VALUE_0) throw Error('missing authentication');
              if (race) { sha = 'advanced'; throw Error('stale lease'); }
              deleted.push(args.at(-1));
            }
          }};
          throw Error('unexpected module');
        };
        const github = {paginate: async () => prs, rest: {
          pulls: {list: () => {}},
          repos: {getBranch: async () => ({data: {protected: protectedBranch, commit: {sha}}})},
            git: {deleteRef: async () => {throw Error('unconditional deletion used')}}
        }};
        const context = {repo: {owner: 'owner', repo: 'repo'}, payload: {pull_request: {head: {ref: 'codex/test', sha: 'abc'}}}};
        const core = {info: () => {}};
        await run(github, context, core, fakeRequire);
        if (deleted.length !== 1) throw Error('eligible branch not deleted');
        prs = [{base: {ref: 'codex/test'}, head: {ref: 'other'}}];
        await run(github, context, core, fakeRequire);
        prs = []; sha = 'changed'; await run(github, context, core, fakeRequire);
        sha = 'abc'; protectedBranch = true; await run(github, context, core, fakeRequire);
        protectedBranch = false; race = true; await run(github, context, core, fakeRequire);
        if (deleted.length !== 1) throw Error('protected, changed or in-use branch deleted');
      })().catch(e => { console.error(e); process.exit(1); });
    """)


def test_git_lease_rejects_deletion_if_branch_advances(tmp_path: Path) -> None:
    remote, work, cleanup = tmp_path / 'remote.git', tmp_path / 'work', tmp_path / 'cleanup.git'
    def git(*args: str, check: bool = True):
        return subprocess.run(['git', *args], check=check, capture_output=True, text=True)
    git('init', '--bare', '--initial-branch=dev', str(remote))
    git('clone', str(remote), str(work))
    git('-C', str(work), 'config', 'user.name', 'Test')
    git('-C', str(work), 'config', 'user.email', 'test@example.invalid')
    git('-C', str(work), 'checkout', '-b', 'feature')
    git('-C', str(work), 'commit', '--allow-empty', '-m', 'first')
    git('-C', str(work), 'push', 'origin', 'feature')
    old = git('-C', str(work), 'rev-parse', 'HEAD').stdout.strip()
    git('-C', str(work), 'commit', '--allow-empty', '-m', 'new work')
    git('-C', str(work), 'push', 'origin', 'feature')
    new = git('-C', str(work), 'rev-parse', 'HEAD').stdout.strip()
    git('init', '--bare', str(cleanup))
    ref = 'refs/heads/feature'
    rejected = git('-C', str(cleanup), 'push', f'--force-with-lease={ref}:{old}', str(remote), f':{ref}', check=False)
    assert rejected.returncode != 0
    assert git('--git-dir', str(remote), 'rev-parse', ref).stdout.strip() == new
    git('-C', str(cleanup), 'push', f'--force-with-lease={ref}:{new}', str(remote), f':{ref}')
    assert git('--git-dir', str(remote), 'show-ref', '--verify', '--quiet', ref, check=False).returncode != 0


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
