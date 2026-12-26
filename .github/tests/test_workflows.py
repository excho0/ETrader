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


def test_bridge_ci_avoids_duplicate_push_runs_for_pull_request_branches() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    triggers = workflow.get('on', workflow.get(True))
    assert triggers['push']['branches'] == ['dev', 'main']
    assert 'pull_request' in triggers


def test_repository_automation_uses_bridge_pytest_configuration() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    step = next(item for item in workflow['jobs']['test']['steps']
                if item.get('name') == 'Test repository automation')
    assert step['run'] == 'uv run python -m pytest -q -c pyproject.toml ../../.github/tests'


def test_image_checks_change_only_for_runtime_or_build_inputs() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    job = workflow['jobs']['test']
    step = next(item for item in job['steps'] if item.get('id') == 'image_inputs')
    script = "const script = " + json.dumps(step['with']['script']) + r""";
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      async function check(files, expected, {fail = false, base = 'base'} = {}) {
        const outputs = {};
        const github = {rest: {repos: {
          compareCommits: async () => {
            if (fail) throw Error('comparison unavailable');
            return {data: {files: files.map(filename => ({filename}))}};
          }
        }}};
        const context = {repo: {owner: 'owner', repo: 'repo'},
          sha: 'head', payload: {before: base}};
        const core = {setOutput: (key, value) => outputs[key] = value, info: () => {}, warning: () => {}};
        await run(github, context, core);
        if (outputs.changed !== expected) throw Error(`expected ${expected}, got ${outputs.changed}`);
      }
      (async () => {
        await check(['ROADMAP.md', 'apps/ib-bridge/tests/test_example.py'], 'false');
        await check(['apps/ib-bridge/app/services/trading.py'], 'true');
        await check(['apps/ib-bridge/uv.lock'], 'true');
        await check(['.github/workflows/bridge-ci.yml'], 'true');
        await check([], 'true', {fail: true});
        await check([], 'true', {base: '0'.repeat(40)});
        await check(Array.from({length: 300}, (_, i) => `docs/${i}.md`), 'true');
        const prContext = {repo: {owner: 'owner', repo: 'repo'}, sha: 'merge',
          payload: {pull_request: {base: {sha: 'pr-base'}, head: {sha: 'pr-head'}}}};
        let compared;
        const prGithub = {rest: {repos: {compareCommits: async value => {
          compared = value;
          return {data: {files: [{filename: 'README.md'}]}};
        }}}};
        const prOutputs = {};
        await run(prGithub, prContext, {setOutput: (key, value) => prOutputs[key] = value,
          info: () => {}, warning: () => {}});
        if (compared.base !== 'pr-base' || compared.head !== 'pr-head' || prOutputs.changed !== 'false')
          throw Error('pull request must compare its exact base and head commits');
      })().catch(e => { console.error(e); process.exit(1); });
    """
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


def test_only_image_steps_are_gated_and_publish_uses_tested_decision() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    test_job = workflow['jobs']['test']
    image_condition = "steps.image_inputs.outputs.changed == 'true'"
    image_steps = {
        'Build container', 'Scan container for high and critical vulnerabilities',
        'Test isolated non-root container', 'Generate image SBOM', 'Upload image SBOM',
        'Smoke test isolated container', 'Package the tested image for publication',
        'Upload tested image',
    }
    for step in test_job['steps']:
        if step.get('name') in image_steps:
            assert image_condition in step['if']
    assert test_job['outputs']['image_inputs_changed'] == '${{ steps.image_inputs.outputs.changed }}'
    publish = workflow['jobs']['publish']
    expected = "needs.test.outputs.image_inputs_changed == 'true'"
    for step in publish['steps']:
        if step.get('name') in {
            'Download tested image from this CI run', 'Download SBOM for the tested image',
            'Verify and publish tested image', 'Attest published image provenance',
            'Attest published image SBOM',
        }:
            assert step['if'] == expected


def test_production_container_smoke_selects_explicit_broker_backend() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    step = next(step for step in workflow['jobs']['test']['steps']
                if step.get('name') == 'Test isolated non-root container')
    assert '-e ENV=prod' in step['run']
    assert '-e IB_BROKER_BACKEND=tws' in step['run']


def test_published_image_and_sbom_are_attested_by_registry_digest() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    steps = workflow['jobs']['publish']['steps']
    download = next(step for step in steps if step.get('name') == 'Download SBOM for the tested image')
    assert download['if'] == "needs.test.outputs.image_inputs_changed == 'true'"
    assert download['with']['name'] == 'etrader-image-sbom'
    assert download['with']['run-id'] == '${{ github.run_id }}'
    publish = next(step for step in steps if step.get('id') == 'publish_image')
    assert 'docker push "$image:$COMMIT_SHA" > "$push_log" 2>&1' in publish['run']
    assert "sed -nE 's/.*digest: (sha256:[a-f0-9]{64})" in publish['run']
    assert 'docker buildx imagetools inspect' not in publish['run']
    assert '[[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]' in publish['run']
    attestations = [step for step in steps if step.get('name', '').startswith('Attest published image')]
    assert [step['name'] for step in attestations] == [
        'Attest published image provenance', 'Attest published image SBOM',
    ]
    for step in attestations:
        assert step['with']['subject-name'] == '${{ steps.publish_image.outputs.image }}'
        assert step['with']['subject-digest'] == '${{ steps.publish_image.outputs.digest }}'
        assert step['with']['push-to-registry'] is True
    assert 'sbom-path' not in attestations[0]['with']
    assert attestations[1]['with']['sbom-path'] == '${{ runner.temp }}/etrader-image-sbom/etrader-image.spdx.json'
    ci = yaml.safe_load((ROOT / '.github' / 'workflows' / 'bridge-ci.yml').read_text())
    assert any(step.get('with', {}).get('name') == 'etrader-image-sbom'
               for step in ci['jobs']['test']['steps'])
    assert ci['permissions']['actions'] == 'read'
    publish_job = ci['jobs']['publish']
    assert publish_job['needs'] == 'test'
    assert "github.event_name == 'push' && github.ref == 'refs/heads/dev'" in publish_job['if']
    assert publish_job['runs-on'] == 'ubuntu-latest'
    assert any(step.get('name') == 'Attest published image provenance' for step in publish_job['steps'])
    assert publish_job['permissions']['id-token'] == 'write'
    assert publish_job['permissions']['attestations'] == 'write'


def test_pr_template_explains_default_and_stacked_targets() -> None:
    template = (ROOT / '.github' / 'pull_request_template.md').read_text()
    assert 'Target `dev` for a normal PR' in template
    assert 'link the parent PR' in template


def test_pr_triage_guides_non_default_base_once() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'pr-triage.yml').read_text())
    triggers = workflow.get('on', workflow.get(True))
    assert triggers['pull_request_target']['types'] == ['opened', 'reopened', 'synchronize']
    assert workflow['permissions'] == {
        'contents': 'read', 'pull-requests': 'write', 'issues': 'write',
    }
    job = workflow['jobs']['triage']
    assert all('run' not in item and 'actions/checkout' not in item.get('uses', '')
               for item in job['steps'])
    step = next(item for item in job['steps'] if item.get('name') == 'Explain non-default PR targets')
    script = step['with']['script']
    js = "const script = " + json.dumps(script) + r""";
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', 'require', script);
      (async () => {
        const comments = [];
        const github = {
          paginate: async () => comments,
          rest: {
            repos: {get: async () => ({data: {default_branch: 'dev'}})},
            issues: {
              listComments: async () => ({data: comments}),
              createComment: async value => comments.push({body: value.body})
            }
          }
        };
        const hostileBranch = 'codex/parent` @everyone';
        const context = {repo: {owner: 'owner', repo: 'repo'}, issue: {number: 8},
          payload: {pull_request: {base: {ref: hostileBranch}}}};
        const core = {info: () => {}};
        await run(github, context, core, require);
        if (comments.length !== 1 || comments[0].body.includes(hostileBranch) ||
            !comments[0].body.includes('repository default branch') || !comments[0].body.includes('parent PR'))
          throw Error('missing stacked PR guidance');
        await run(github, context, core, require);
        if (comments.length !== 1) throw Error('duplicate guidance comment');
        context.payload.pull_request.base.ref = 'dev';
        await run(github, context, core, require);
        if (comments.length !== 1) throw Error('default-branch PR received warning');
      })().catch(e => { console.error(e); process.exit(1); });
    """
    subprocess.run(['node', '-e', js], check=True, capture_output=True, text=True)


def test_pr_triage_assigns_title_first_milestone_and_preserves_existing() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'pr-triage.yml').read_text())
    step = next(item for item in workflow['jobs']['triage']['steps']
                if item.get('name') == 'Assign roadmap milestone when missing')
    script = "const script = " + json.dumps(step['with']['script']) + r""";
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      (async () => {
        const milestones = [
          {number: 1, title: '01 - Secure foundation'},
          {number: 2, title: '02 - Verified execution risk'},
          {number: 3, title: '03 - Broker contract coverage'},
          {number: 4, title: '04 - Live readiness'}
        ];
        let assigned = null, calls = 0;
        const listMilestones = () => {};
        const github = {paginate: async fn => fn === listMilestones ? milestones : [],
          rest: {issues: {listMilestones, update: async value => { assigned = value.milestone; calls++; }}}};
        const pull = {title: 'Add futures support', body: 'Also protect tokens', labels: [], milestone: null};
        const context = {repo: {owner: 'owner', repo: 'repo'}, issue: {number: 10}, payload: {pull_request: pull}};
        await run(github, context, {info: () => {}});
        if (assigned !== 3 || calls !== 1) throw Error('title must select contract milestone');
        pull.title = 'Protect authentication tokens'; pull.body = 'Affected security types include stocks';
        pull.milestone = null;
        await run(github, context, {info: () => {}});
        if (assigned !== 1 || calls !== 2) throw Error('security terms must select secure foundation');
        pull.title = 'Represent security types in portfolio risk'; pull.body = '';
        pull.milestone = null;
        await run(github, context, {info: () => {}});
        if (assigned !== 2 || calls !== 3) throw Error('financial security type must not select security milestone');
        pull.title = 'Unclassified cleanup'; pull.labels = [{name: 'area:operations'}];
        pull.milestone = null;
        await run(github, context, {info: () => {}});
        if (assigned !== 4 || calls !== 4) throw Error('area label fallback must select operations milestone');
        pull.milestone = {number: 99};
        await run(github, context, {info: () => {}});
        if (calls !== 4) throw Error('existing milestone was overwritten');
      })().catch(e => { console.error(e); process.exit(1); });
    """
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


def test_project_status_workflow_has_no_repository_permissions_or_fork_checkout() -> None:
    workflow = yaml.safe_load((ROOT / '.github' / 'workflows' / 'project-status.yml').read_text())
    triggers = workflow.get('on', workflow.get(True))
    assert triggers['pull_request_target']['branches'] == ['dev']
    assert set(triggers['pull_request_target']['types']) == {
        'opened', 'reopened', 'ready_for_review', 'converted_to_draft',
    }
    assert triggers['issues']['types'] == ['reopened']
    assert workflow['permissions'] == {}
    steps = workflow['jobs']['status']['steps']
    assert all('run' not in step and not str(step.get('uses', '')).startswith('actions/checkout') for step in steps)
    assert all('contents:' not in path.read_text() for path in
               [ROOT / '.github' / 'workflows' / 'project-status.yml'])
    action = next(step for step in steps if step.get('uses', '').startswith('actions/github-script@'))
    assert action['with']['github-token'] == '${{ secrets.PROJECTS_AUTOMATION_TOKEN || github.token }}'
    assert 'PROJECTS_AUTOMATION_TOKEN' in action['env']


def test_project_status_script_adds_and_transitions_only_project_items() -> None:
    path = ROOT / '.github' / 'workflows' / 'project-status.yml'
    workflow = yaml.safe_load(path.read_text())
    step = workflow['jobs']['status']['steps'][0]
    script = step['with']['script']
    js = "const script = " + json.dumps(script) + r""";
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      async function execute({eventName, content, expected, duplicateAdd = false, existingItem = false}) {
        const project = {
          id: 'PROJECT',
          fields: {nodes: [{__typename: 'ProjectV2SingleSelectField', id: 'STATUS', name: 'Status',
            options: [{id: 'TODO', name: 'Todo'}, {id: 'IN_PROGRESS', name: 'In Progress'}]}]},
          items: {nodes: existingItem ? [{id: 'EXISTING', content: {id: content.pull_request?.node_id ||
            content.issue?.node_id, number: content.pull_request?.number ?? content.issue?.number,
            repository: {nameWithOwner: 'excho0/ETrader'}}}] : []}
        };
        const calls = [];
        const github = {graphql: async (query, vars) => {
          calls.push({query, vars});
          if (query.includes('addProjectV2ItemById')) {
            if (duplicateAdd) {
              project.items.nodes = [{id: 'ITEM', content: {id: vars.contentId,
                number: content.pull_request?.number ?? content.issue?.number,
                repository: {nameWithOwner: 'excho0/ETrader'}}}];
              throw Error('item was added by the built-in workflow');
            }
            return {addProjectV2ItemById: {item: {id: 'ITEM'}}};
          }
          if (query.includes('updateProjectV2ItemFieldValue'))
            return {updateProjectV2ItemFieldValue: {projectV2Item: {id: 'ITEM'}}};
          return {user: {projectV2: project}};
        }};
        const failures = [], warnings = [], infos = [];
        const context = {repo: {owner: 'excho0', repo: 'ETrader'}, eventName, payload: content};
        process.env.PROJECTS_AUTOMATION_TOKEN = 'test-project-only-token';
        await run(github, context, {setFailed: value => failures.push(value),
          warning: value => warnings.push(value), info: value => infos.push(value)});
        if (failures.length || warnings.length || infos.length !== 1) throw Error('project update did not finish cleanly');
        const add = calls.find(call => call.query.includes('addProjectV2ItemById'));
        const update = calls.find(call => call.query.includes('updateProjectV2ItemFieldValue'));
        if (existingItem ? Boolean(add) : (!add ||
            add.vars.contentId !== content.pull_request?.node_id && add.vars.contentId !== content.issue?.node_id))
          throw Error('event item was not added by its exact node ID');
        if (!update || update.vars.projectId !== 'PROJECT' || update.vars.fieldId !== 'STATUS' ||
            update.vars.optionId !== expected)
          throw Error(`unexpected status update: ${JSON.stringify(update?.vars)}`);
        const expectedCalls = existingItem ? 2 : (duplicateAdd ? 4 : 3);
        if (calls.length !== expectedCalls) throw Error('unexpected Projects API call');
      }
      async function main() {
        const originalSetTimeout = global.setTimeout;
        global.setTimeout = callback => { callback(); return 0; };
        await execute({eventName: 'pull_request_target', expected: 'IN_PROGRESS', content: {pull_request: {
          node_id: 'PR_NODE', number: 874, draft: false}}});
        await execute({eventName: 'pull_request_target', expected: 'IN_PROGRESS', content: {pull_request: {
          node_id: 'DRAFT_NODE', number: 875, draft: true}}});
        await execute({eventName: 'issues', expected: 'TODO', content: {issue: {
          node_id: 'ISSUE_NODE', number: 8}}});
        await execute({eventName: 'issues', expected: 'TODO', existingItem: true, content: {issue: {
          node_id: 'EXISTING_NODE', number: 9}}});
        await execute({eventName: 'pull_request_target', expected: 'IN_PROGRESS', duplicateAdd: true,
          content: {pull_request: {node_id: 'RACE_NODE', number: 876, draft: false}}});
        global.setTimeout = originalSetTimeout;
        const calls = [];
        const github = {graphql: async (...args) => calls.push(args)};
        const warnings = [];
        let summaryText = '', summaryWrites = 0;
        const summary = {
          addHeading: value => { summaryText += value + '\n'; return summary; },
          addRaw: value => { summaryText += value + '\n'; return summary; },
          write: async () => { summaryWrites += 1; },
        };
        delete process.env.PROJECTS_AUTOMATION_TOKEN;
        await run(github, {repo: {owner: 'excho0', repo: 'ETrader'}, eventName: 'issues',
          payload: {issue: {node_id: 'ISSUE_NODE', number: 8}}},
          {setFailed: value => {throw Error(value);}, warning: value => warnings.push(value), info: () => {}, summary});
        if (calls.length || warnings.length !== 1 || summaryWrites !== 1 ||
            !summaryText.includes('Project status sync skipped') ||
            !summaryText.includes('No Project item was read or changed'))
          throw Error('missing project token must visibly skip without API calls');
      }
      main().catch(error => { console.error(error); process.exit(1); });
    """
    subprocess.run(['node', '-e', js], check=True)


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
        let appearingPr = false; let listCalls = 0;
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
        const github = {paginate: async () => {
          listCalls++;
          if (appearingPr && listCalls === 2) return [{base: {ref: 'other'}, head: {ref: 'codex/test', repo: {full_name: 'owner/repo'}}}];
          return prs;
        }, rest: {
          pulls: {list: () => {}},
          repos: {getBranch: async () => ({data: {protected: protectedBranch, commit: {sha}}})},
            git: {deleteRef: async () => {throw Error('unconditional deletion used')}}
        }};
        const context = {repo: {owner: 'owner', repo: 'repo'}, payload: {pull_request: {head: {ref: 'codex/test', sha: 'abc'}}}};
        const core = {info: () => {}};
        await run(github, context, core, fakeRequire);
        if (deleted.length !== 1) throw Error('eligible branch not deleted');
        appearingPr = true; listCalls = 0; await run(github, context, core, fakeRequire);
        if (deleted.length !== 1) throw Error('branch deleted after a PR began using it during inspection');
        appearingPr = false; listCalls = 0;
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


def test_issue_triage_is_idempotent_and_does_not_post_comments() -> None:
    run_script("issue-triage", r"""
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      (async () => {
        let labels = [], assignees = [], milestones = [], commentCalls = 0;
        const listMilestones = () => {};
        const github = {paginate: async f => f === listMilestones ? [{number: 2, title: '01 - Secure foundation'}] : [],
          rest: {issues: {listMilestones,
            addLabels: async x => labels = x.labels, update: async x => milestones.push(x.milestone),
            checkUserCanBeAssigned: async () => {}, addAssignees: async x => assignees = x.assignees,
            createComment: async () => commentCalls++}}};
        const context = {repo: {owner: 'owner', repo: 'repo'}, payload: {issue: {
          number: 1, title: 'Risk and auth token', body: '', assignees: [], milestone: null, user: {login: 'owner'}}}};
        const core = {info: () => {}};
        await run(github, context, core); await run(github, context, core);
        if (!labels.includes('area:risk') || !labels.includes('area:security') || milestones[0] !== 2 ||
            assignees[0] !== 'owner' || commentCalls !== 0) throw Error('triage failed');
        context.payload.issue.title = 'בעיית סיכון ואבטחה בחוזים';
        await run(github, context, core);
        if (!labels.includes('area:risk') || !labels.includes('area:security') || !labels.includes('area:contracts'))
          throw Error('Hebrew triage failed');
        if (commentCalls !== 0) throw Error('issue triage posted a comment');
      })().catch(e => { console.error(e); process.exit(1); });
    """)


def test_triage_distinguishes_security_types_and_prioritizes_issue_title() -> None:
    run_script("issue-triage", r"""
      const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
      const run = new AsyncFunction('github', 'context', 'core', script);
      (async () => {
        let labels = [], assigned = null;
        const listMilestones = () => {};
        const github = {paginate: async f => f === listMilestones ? [
          {number: 1, title: '01 - Secure foundation'}, {number: 2, title: '02 - Verified execution risk'},
          {number: 3, title: '03 - Broker contract coverage'}, {number: 4, title: '04 - Live readiness'}] : [],
          rest: {issues: {listMilestones, addLabels: async x => labels = x.labels,
            update: async x => assigned = x.milestone, checkUserCanBeAssigned: async () => {},
            addAssignees: async () => {}}}};
        const issue = {number: 1, title: '', body: '', assignees: [], milestone: null, user: {login:'owner'}};
        const context = {repo:{owner:'owner',repo:'repo'},payload:{issue}};
        const core = {info:()=>{}};
        issue.title = 'Represent other contract types in portfolio risk';
        issue.body = 'Preserve the broker security type and order identifiers.';
        await run(github, context, core);
        if (labels.includes('area:security') || assigned !== 2) throw Error('risk issue misclassified');
        issue.title = 'Correlate broker historical-data errors with request IDs'; issue.body = '';
        await run(github, context, core);
        if (!labels.includes('area:contracts') || assigned !== 3) throw Error('history issue misclassified');
        issue.title = 'Add broker stock symbol and name search'; issue.body = 'Return derivative security types.';
        await run(github, context, core);
        if (labels.includes('area:security') || assigned !== 3) throw Error('search issue misclassified');
        issue.title = 'Protect authentication tokens'; issue.body = 'Affected security types include stocks.';
        await run(github, context, core);
        if (!labels.includes('area:security') || assigned !== 1) throw Error('security issue misclassified');
        issue.title = 'Reject future-dated execution observations'; issue.body = 'A future timestamp affects daily risk.';
        await run(github, context, core);
        if (labels.includes('area:contracts') || assigned !== 2) throw Error('future timestamp misclassified');
        issue.title = 'תיקון סיכון לחישוב עתידי'; issue.body = '';
        await run(github, context, core);
        if (labels.includes('area:contracts') || assigned !== 2) throw Error('Hebrew future misclassified');
        issue.title = 'Support futures'; issue.body = '';
        await run(github, context, core);
        if (!labels.includes('area:contracts') || assigned !== 3) throw Error('futures not classified');
        issue.title = 'תמיכה בחוזים עתידיים'; issue.body = '';
        await run(github, context, core);
        if (!labels.includes('area:contracts') || assigned !== 3) throw Error('Hebrew futures not classified');
        issue.milestone = {number: 4}; assigned = null;
        await run(github, context, core);
        if (assigned !== null) throw Error('existing milestone was overwritten');
      })().catch(e => { console.error(e); process.exit(1); });
    """)
