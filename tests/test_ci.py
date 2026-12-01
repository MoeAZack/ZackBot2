"""T04d: faster CI. The parallel slices must be an exact partition of verify.FULL_PLAN, the merge must reject every
deviation, required checks must never be skipped, "verify full" is never reused, and docs-only reuse (push fast, and the
heavy steps of the always-running PR "verify fast", CI-QUOTA-01) must be fail-closed."""
import hashlib, io, json, os, re, subprocess, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import verify as V                                                         # noqa: E402
import verify_ci as C                                                      # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = open(os.path.join(ROOT, '.github', 'workflows', 'verify.yml'), encoding='utf-8').read()
WP = open(os.path.join(ROOT, '.github', 'workflows', 'verify-push.yml'), encoding='utf-8').read()
WQ = open(os.path.join(ROOT, '.github', 'workflows', 'verify-fast.yml'), encoding='utf-8').read()
WC = open(os.path.join(ROOT, '.github', 'workflows', 'prune-actions-cache.yml'), encoding='utf-8').read()
WORKFLOWS = {'verify.yml': WF, 'verify-fast.yml': WQ, 'verify-push.yml': WP}


def _on(wf):
    return wf.split('\non:\n')[1].split('\npermissions:')[0]


def _jobs(wf):
    return re.findall(r'^    name: (.+)$', wf, re.M)
A, B = 'a' * 40, 'b' * 40


# ---------------------------------------------------------------- one canonical plan
def test_the_slices_are_an_exact_partition_of_the_canonical_full_plan():
    assert C.partition_problems() == []
    flat = [s for steps in C.PARTS.values() for s in steps]
    assert sorted(flat) == sorted(C.plan_names()) and len(flat) == len(set(flat))
    src = open(os.path.join(ROOT, 'verify.py'), encoding='utf-8').read()
    main = src[src.index('def main():'):]
    assert 'run_full_plan(rep)' in main and 'replay_step(' not in main and 'ui_step(' not in main   # sequential = the plan


def test_a_new_full_gate_missing_from_the_slices_fails_the_merge(monkeypatch, tmp_path):
    monkeypatch.setattr(V, 'FULL_PLAN', V.FULL_PLAN + (('new safety gate', lambda rep: rep.step('new safety gate', True)),))
    assert any('new safety gate' in p for p in C.partition_problems())
    rc, s = _merge(monkeypatch, tmp_path)
    assert rc == 1 and 'slice plan covers verify.py full exactly' in s['failed_steps'] and 'new safety gate' in s['failed_steps']
    assert C.main(['part', 'tests', '--out', str(tmp_path / 'p')]) == 1        # a slice refuses to run on a broken plan


def test_sequential_full_runs_the_plan_in_order(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(V, 'pytest_step', lambda rep, name, args, t: ran.append(name) or rep.step(name, True))
    monkeypatch.setattr(V, 'replay_step', lambda rep, name, args: ran.append(name) or rep.step(name, True))
    monkeypatch.setattr(V, 'ui_step', lambda rep: ran.append(V.UI_STEP) or rep.step(V.UI_STEP, True))
    V.run_full_plan(V.Report('full', str(tmp_path)))
    assert ran == C.plan_names()


def test_each_slice_runs_only_its_own_steps_in_plan_order(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(V, 'pytest_step', lambda rep, name, args, t: calls.append(name) or rep.step(name, True))
    monkeypatch.setattr(V, 'replay_step', lambda rep, name, args: calls.append((name, rep.out)) or rep.step(name, True))
    monkeypatch.setattr(V, 'ui_step', lambda rep: calls.append((V.UI_STEP, rep.out)) or rep.step(V.UI_STEP, True))
    for part, steps in C.PARTS.items():
        calls.clear()
        assert C.main(['part', part, '--out', str(tmp_path / part)]) == 0
        assert [c if isinstance(c, str) else c[0] for c in calls] == steps, part
        s = json.load(open(tmp_path / part / f'latest_full-{part}.json'))
        assert [x['name'] for x in s['steps']] == steps and s['passed'] and s['level'] == f'full-{part}'
    calls.clear(); C.main(['part', 'replay1-ui', '--out', str(tmp_path / 'r')])
    assert calls[0][1] == calls[1][1], 'replay 1 and the UI harness share one output folder (the harness needs its seeds)'


# ---------------------------------------------------------------- merge = the required "verify full" check
def _slice(d, part, commit=A, steps=None, passed=True, level=None):
    st = steps if steps is not None else [dict(name=s, status='passed', seconds=1.0) for s in C.PARTS[part]]
    os.makedirs(d / f'verify-full-{part}-{commit}', exist_ok=True)
    json.dump(dict(level=level or f'full-{part}', git=dict(commit=commit), steps=st, passed=passed,
                   tests={'tests (all)': dict(passed=9)} if part == 'tests' else {}),
              open(d / f'verify-full-{part}-{commit}' / f'latest_full-{part}.json', 'w'))


def _merge(monkeypatch, tmp_path, override=None, drop=None, extra_dir=None):
    monkeypatch.setattr(V, 'git_info', lambda: dict(commit=A))
    monkeypatch.setattr(V, 'dependency_versions', lambda: {})
    built = []
    monkeypatch.setattr(V, 'installer_mode', lambda rep, mode, t: built.append(mode) or rep.step(f'installer {mode}', True, skip=True,
                                                                                                    why='unit test: no real build'))
    parts = tmp_path / 'parts'; parts.mkdir(exist_ok=True)
    for part in C.PARTS:
        if part == drop: continue
        (override or {}).get(part, lambda d, p: _slice(d, p))(parts, part)
    if extra_dir: extra_dir(parts)
    out = tmp_path / 'out'
    rc = C.main(['merge', '--parts', str(parts), '--out', str(out)])
    assert built == ['buildcheck'], 'the merge asks for buildcheck exactly once (mocked: never a real build in unit tests)'
    return rc, json.load(open(out / 'latest_full.json'))


def test_merge_passes_only_with_every_slice_exact(monkeypatch, tmp_path):
    rc, s = _merge(monkeypatch, tmp_path)
    names = [x['name'] for x in s['steps']]
    assert rc == 0 and s['passed'] and s['level'] == 'full'
    plan_pos = [names.index(n) for n in C.plan_names()]
    assert plan_pos == sorted(plan_pos), 'gates listed in plan order'
    assert s['tests']['tests (all)']['passed'] == 9 and 'installer buildcheck' in names


@pytest.mark.parametrize('case', ['missing', 'failed', 'other_commit', 'duplicate_summary', 'missing_step', 'extra_failed_step',
                                  'duplicate_step', 'passed_false', 'passed_missing', 'wrong_level', 'reordered', 'malformed'])
def test_merge_rejects_every_deviation(monkeypatch, tmp_path, case):
    ok = [dict(name=s, status='passed') for s in C.PARTS['replay1-ui']]
    o = {
        'failed': {'replay1-ui': lambda d, p: _slice(d, p, steps=[ok[0], dict(ok[1], status='FAILED')], passed=False)},
        'other_commit': {'replay1-ui': lambda d, p: _slice(d, p, commit=B)},
        'missing_step': {'replay1-ui': lambda d, p: _slice(d, p, steps=ok[:1])},
        'extra_failed_step': {'replay1-ui': lambda d, p: _slice(d, p, steps=ok + [dict(name='surprise gate', status='FAILED')])},
        'duplicate_step': {'replay1-ui': lambda d, p: _slice(d, p, steps=ok + [ok[1]])},
        'passed_false': {'replay1-ui': lambda d, p: _slice(d, p, passed=False)},
        'passed_missing': {'replay1-ui': lambda d, p: _slice(d, p, passed=None)},
        'wrong_level': {'replay1-ui': lambda d, p: _slice(d, p, level='full-tests')},
        'reordered': {'replay1-ui': lambda d, p: _slice(d, p, steps=ok[::-1])},
        'malformed': {'replay1-ui': lambda d, p: _slice(d, p, steps=['x', 'y'])},
    }.get(case)
    kw = dict(override=o)
    if case == 'missing': kw = dict(drop='replay1-ui')
    if case == 'duplicate_summary':
        kw = dict(extra_dir=lambda d: (os.makedirs(d / 'dup', exist_ok=True),
                                       json.dump(dict(level='full-replay1-ui', git=dict(commit=A), steps=ok, passed=True),
                                                 open(d / 'dup' / 'latest_full-replay1-ui.json', 'w'))))
    rc, s = _merge(monkeypatch, tmp_path, **kw)
    assert rc == 1 and set(C.PARTS['replay1-ui']) <= set(s['failed_steps']), (case, s['failed_steps'])
    assert not set(C.PARTS['tests']) & set(s['failed_steps'])               # the good slices stay good


def test_merge_rejects_an_unexpected_slice(monkeypatch, tmp_path):
    rc, s = _merge(monkeypatch, tmp_path, extra_dir=lambda d: _slice(d, 'tests') or os.replace(
        d / f'verify-full-tests-{A}' / 'latest_full-tests.json', d / f'verify-full-tests-{A}' / 'latest_full-bonus.json') or _slice(d, 'tests'))
    assert rc == 1 and 'no unexpected slice summaries' in s['failed_steps']


# ---------------------------------------------------------------- required checks: never skipped, never reused
REQUIRED = ('verify fast', 'verify full')
_NAME_EXPR = re.compile(r"\$\{\{ github\.event\.label\.name == '([^']+)' && '([^']+)' \|\| '([^']+)' \}\}$")


def _job_blocks(wf):
    """[(job id, job body)] by plain line parsing (no backtracking regex: CodeQL py/redos, Codex round 4 P2)."""
    out = []
    for line in wf.split('\njobs:\n')[1].splitlines():
        if line.startswith('  ') and not line.startswith('   ') and line.rstrip().endswith(':'):
            out.append([line.strip()[:-1], ''])
        elif out and (line.startswith('    ') or not line.strip()):
            out[-1][1] += line + '\n'
    return [tuple(x) for x in out]


def _resolve(expr, label):
    """The job name / job `if` exactly as used in these workflows, for a given event label (anything else -> error)."""
    m = _NAME_EXPR.fullmatch(expr)
    if m: return m.group(2) if label == m.group(1) else m.group(3)
    m = re.fullmatch(r"github\.event\.label\.name == '([^']+)'", expr)
    if m: return label == m.group(1)
    if expr == 'always()': return True
    if '${{' not in expr.replace('${{ matrix.part }}', ''): return expr   # a matrix name is static per event (never required)
    raise AssertionError(f'unmodelled expression {expr!r}')


def _triggered(wf, event, action):
    on = _on(wf)
    if event == 'push': return on.lstrip().startswith('push:')
    if not on.lstrip().startswith('pull_request:'): return False
    m = re.search(r'types: \[([^\]]+)\]', on)
    types = [t.strip() for t in m.group(1).split(',')] if m else ['opened', 'synchronize', 'reopened']   # GitHub default
    return action in types


def _published(event, action=None, label=None):
    """Every check name each workflow publishes for one event: [(file, name, 'run'|'skipped')]."""
    out = []
    for f, wf in WORKFLOWS.items():
        if not _triggered(wf, event, action): continue
        for _, block in _job_blocks(wf):
            name = _resolve(re.search(r'^    name: (.+)$', block, re.M).group(1), label)
            cond = re.search(r'^    if: (.+)$', block, re.M)
            out.append((f, name, 'run' if cond is None or _resolve(cond.group(1), label) else 'skipped'))
    return out


def test_each_required_name_has_exactly_one_producer():
    """verify fast: only verify-fast.yml (PR). verify full: only verify.yml (full-ready label). push fast: only
    verify-push.yml."""
    owners = {n: sorted({f for ev in (('pull_request', a, l) for a in ('opened', 'synchronize', 'reopened', 'labeled')
                                       for l in (None, 'full-ready', 'bug')) for f, nm, _ in _published(*ev) if nm == n}
                        | {f for f, nm, _ in _published('push') if nm == n}) for n in ('verify fast', 'verify full', 'push fast')}
    assert owners == {'verify fast': ['verify-fast.yml'], 'verify full': ['verify.yml'], 'push fast': ['verify-push.yml']}
    assert _jobs(WQ) == ['verify fast'] and _jobs(WP) == ['push fast']


def test_triggers_one_fast_run_per_feature_commit_and_no_full_on_pr():
    """Owner speed decision + Codex rounds 2/4: an ordinary PR event (opened/synchronize/reopened) gets ONE "verify fast"
    and NO "verify full" in any state; push verification is master-only; the full gate is the labelled event only."""
    assert _on(WQ).strip() == 'pull_request:\n    branches: [master]'
    assert _on(WP).strip() == 'push:\n    branches: [master]'
    assert _on(WF).strip() == 'pull_request:\n    types: [labeled]\n    branches: [master]'
    for action in ('opened', 'synchronize', 'reopened'):
        got = _published('pull_request', action)
        assert got == [('verify-fast.yml', 'verify fast', 'run')], (action, got)
    assert _published('push') == [('verify-push.yml', 'push fast', 'run')]
    for f, wf in WORKFLOWS.items():
        assert 'workflow_dispatch' not in _on(wf) and 'schedule' not in _on(wf) and 'pull_request_target' not in _on(wf), f


def test_only_the_full_ready_label_publishes_verify_full():
    """Codex round 4: the full-ready label runs the slices and the real aggregator as "verify full"; any other label
    runs no slice and names the aggregator "full gate not requested" - never "verify full", neither run nor skipped -
    and does not start "verify fast" again."""
    got = _published('pull_request', 'labeled', 'full-ready')
    assert sorted(got) == sorted([('verify.yml', 'full slice ${{ matrix.part }}', 'run'), ('verify.yml', 'verify full', 'run')])
    for label in ('bug', 'Full-Ready', 'full-ready ', 'verify full', 'full', ''):
        got = _published('pull_request', 'labeled', label)
        assert ('verify.yml', 'full gate not requested', 'run') in got, label
        assert all(nm not in REQUIRED for _, nm, _ in got), (label, got)
        assert ('verify.yml', 'full slice ${{ matrix.part }}', 'skipped') in got
    assert _published('pull_request', 'unlabeled', 'full-ready') == []          # removing the label publishes nothing


def test_the_not_requested_aggregator_does_no_work():
    full = WF.split('\n  full:\n')[1]
    steps = full.split('    steps:\n')[1].split('\n      - ')
    assert "if: github.event.label.name != 'full-ready'" in steps[0] and 'run: echo' in steps[0]
    for st in steps[1:]:                                                    # everything else needs the label
        assert re.search(r"if: (always\(\) && )?github\.event\.label\.name == 'full-ready'", st), st


def test_full_gate_binds_to_the_exact_pr_head():
    """The event's PR head SHA (not the refs/pull/N/merge commit) is format-checked first, checked out explicitly,
    re-proved after checkout, used for the slice artifacts, and re-checked by the merge."""
    assert 'ZB_HEAD_SHA: ${{ github.event.pull_request.head.sha }}' in WF
    assert 'github.sha' not in WF and '${{ inputs.' not in WF
    for job in ('\n  full-part:\n', '\n  full:\n'):
        body = WF.split(job)[1].split('\n  full:\n')[0]
        steps = [st for st in body.split('    steps:\n')[1].split('\n      - ') if "!= 'full-ready'" not in st]
        assert 'Exact-head guard' in steps[0], 'the guard must be the FIRST working step of every full job'
        assert '[ "$ZB_LABEL" = "full-ready" ]' in steps[0] and '^[0-9a-f]{40}$' in steps[0]
        assert steps[1].startswith('uses: actions/checkout@') and 'ref: ${{ github.event.pull_request.head.sha }}' in steps[1]
        assert 'python verify_ci.py guard --expected "$ZB_HEAD_SHA"' in steps[2]
    assert 'name: verify-full-${{ matrix.part }}-${{ github.event.pull_request.head.sha }}' in WF
    assert 'pattern: verify-full-*-${{ github.event.pull_request.head.sha }}' in WF
    assert '--expected-sha "$ZB_HEAD_SHA"' in WF.split('\n  full:\n')[1]
    assert 'group: verify-full-${{ github.event.pull_request.number }}-${{ github.event.label.name }}' in WF  # other labels never cancel a full


def test_a_new_commit_invalidates_the_full_result():
    """A new head gets no "verify full": synchronize does not start verify.yml, so the old run's result stays on the old
    SHA and protection blocks until Codex removes and re-adds full-ready; a mismatched checkout is refused."""
    assert all(nm != 'verify full' for _, nm, _ in _published('pull_request', 'synchronize'))
    old, new = 'a' * 40, 'b' * 40
    assert C.head_problem(old, new) and 'stale' in C.head_problem(old, new)
    assert C.head_problem(new, new) is None


def test_guard_command(monkeypatch):
    """The guard compares the CHECKED-OUT commit (git rev-parse), never GITHUB_SHA (the PR merge ref on PR events)."""
    monkeypatch.setattr(V, 'git_info', lambda: dict(commit=A))
    monkeypatch.setenv('GITHUB_SHA', B)
    assert C.main(['guard', '--expected', A]) == 0
    assert C.main(['guard', '--expected', B]) == 1
    for bad in ('', 'abc', A[:12], A.upper(), A + 'f'):
        assert C.main(['guard', '--expected', bad]) == 1, bad


def test_merge_refuses_a_head_other_than_the_approved_one(monkeypatch, tmp_path):
    monkeypatch.setattr(V, 'git_info', lambda: dict(commit=A))
    monkeypatch.setattr(V, 'dependency_versions', lambda: {})
    monkeypatch.setattr(V, 'installer_mode', lambda rep, mode, t: rep.step(f'installer {mode}', True, skip=True))
    parts = tmp_path / 'parts'; parts.mkdir()
    for part in C.PARTS: _slice(parts, part)
    assert C.main(['merge', '--parts', str(parts), '--out', str(tmp_path / 'ok'), '--expected-sha', A]) == 0
    assert C.main(['merge', '--parts', str(parts), '--out', str(tmp_path / 'no'), '--expected-sha', B]) == 1
    s = json.load(open(tmp_path / 'no' / 'latest_full.json'))
    assert 'exact approved head' in s['failed_steps'] and s['approved_head_sha'] == B


def test_required_jobs_are_never_conditionally_skipped():
    part = WF.split('\n  full-part:\n')[1].split('\n  full:\n')[0]
    full = WF.split('\n  full:\n')[1]
    fast = WQ.split('\n  fast:\n')[1]
    assert '\n    if:' not in fast                                         # no job-level condition at all
    assert re.findall(r'\n    if: (.+)\n', part) == ["github.event.label.name == 'full-ready'"]   # non-required slices only
    assert re.search(r'\n    if: always\(\)\n', full) and 'needs: full-part' in full   # a failed/cancelled slice FAILS it
    assert full.count('\n    if:') == 1
    assert 'verify full' not in re.search(r'^    name: (.+)$', part, re.M).group(1)   # a skippable job never carries the name
    code = '\n'.join(l for l in WF.splitlines() if not l.lstrip().startswith('#'))
    assert 'reuse' not in code and 'verify_ci.py reused' not in code and 'verify_ci.py plan' not in code   # full: never
    code = '\n'.join(l for l in WQ.splitlines() if not l.lstrip().startswith('#'))
    assert 'verify_ci.py reused' not in code and 'verify_ci.py plan ' not in code      # PR fast never uses the push rule
    assert 'python verify.py fast --out verify_out' in fast and 'python verify_ci.py merge --parts parts --out verify_out' in full
    assert 'part: [tests, replay2, replay1-ui]' in part and set(C.PARTS) == {'tests', 'replay2', 'replay1-ui'} and 'fail-fast: false' in part
    assert 'permissions:\n  contents: read\n\n' in WF and 'permissions:\n  contents: read\n  actions: read\n\n' in WQ
    assert 'write' not in WF and 'write' not in WQ


def test_push_workflow_permissions_and_wiring():
    assert 'permissions:\n  contents: read\n  actions: read\n' in WP and 'write' not in WP
    assert "if: steps.plan.outputs.reuse == 'true'" in WP and "if: steps.plan.outputs.reuse != 'true'" in WP
    assert 'python verify.py fast --out verify_out' in WP and 'fetch-depth: 0' in WP
    assert C.PUSH_WORKFLOW == '.github/workflows/verify-push.yml'


def test_cache_pruner_is_isolated_from_test_jobs():
    assert 'workflow_run:\n    workflows: [verify-push]\n    types: [completed]\n    branches: [master]' in WC
    assert 'permissions: {}' in WC
    assert re.search(r'^    permissions:\n      actions: write$', WC, re.M)
    assert 'actions/checkout' not in WC and 'setup-python' not in WC and 'pip install' not in WC
    assert 'actions/caches/$cache_id' in WC and "date -u -d '2 days ago'" in WC


# ---------------------------------------------------------------- push-only docs reuse (fail-closed)
def test_docs_only_means_documents_under_docs():
    assert C.docs_only(['docs/PROJECT_STATUS.md', 'docs/reviews/T05_review_request.md'])
    for bad in ([], ['README.md'], ['docs/a.md', 'engine.py'], ['docsx/a.md'], ['docs/../engine.py'], ['docs/x.py'],
                ['docs/ci.yml'], ['docs/data.json'], ['docs/run.ps1'], ['.github/workflows/verify.yml']):
        assert not C.docs_only(bad), bad


def _repo(tmp_path):
    g = lambda *a: subprocess.run(['git', '-C', str(tmp_path)] + list(a), capture_output=True, text=True, check=True).stdout.strip()
    g('init', '-q'); g('config', 'user.email', 't@t'); g('config', 'user.name', 't')
    (tmp_path / 'engine.py').write_text('x=1\n'); os.makedirs(tmp_path / 'docs'); (tmp_path / 'docs' / 's.md').write_text('a\n')
    g('add', '-A'); g('commit', '-qm', 'base'); base = g('rev-parse', 'HEAD')
    (tmp_path / 'docs' / 's.md').write_text('b\n'); g('commit', '-qam', 'docs'); docs = g('rev-parse', 'HEAD')
    (tmp_path / 'engine.py').write_text('x=2\n'); g('commit', '-qam', 'code'); code = g('rev-parse', 'HEAD')
    g('checkout', '-q', '-b', 'side', base); (tmp_path / 'docs' / 's.md').write_text('c\n'); g('commit', '-qam', 'side docs')
    side = g('rev-parse', 'HEAD'); g('checkout', '-q', '-')
    return base, docs, code, side


def test_reuse_decision_is_push_only_and_fail_closed(monkeypatch, tmp_path):
    base, docs, code, side = _repo(tmp_path)
    real_run = V.run
    monkeypatch.setattr(V, 'run', lambda cmd, timeout, env=None, cwd=None: real_run(cmd, timeout, env=env, cwd=str(tmp_path)))
    ok = lambda sha: dict(run_id=1, url='u')
    assert C.decide('push', base, docs, lookup=ok)['reuse'] is True
    for ev in ('pull_request', 'workflow_dispatch', '', 'pull_request_target'):
        assert not C.decide(ev, base, docs, lookup=ok)['reuse'], ev                 # required checks: never reused
    assert not C.decide('push', docs, code, lookup=ok)['reuse']                     # code changed
    assert not C.decide('push', base, code, lookup=ok)['reuse']                     # docs + code since before
    assert not C.decide('push', C.ZERO, docs, lookup=ok)['reuse']                   # new branch
    assert not C.decide('push', '', docs, lookup=ok)['reuse']
    assert not C.decide('push', code, docs, lookup=ok)['reuse']                     # not an ancestor
    assert not C.decide('push', side, docs, lookup=ok)['reuse']                     # docs-only diff, but not an ancestor
    assert not C.decide('push', 'c' * 40, docs, lookup=ok)['reuse']                 # unknown commit
    assert not C.decide('push', base, docs, lookup=lambda s: None)['reuse']         # no successful push run there
    seen = []
    C.decide('push', base, docs, lookup=lambda s: seen.append(s))
    assert seen == [base]


class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def _opener(runs, boom=False):
    def op(req, timeout):
        if boom: raise OSError('network down')
        assert req.headers['Authorization'] == 'Bearer tok' and 'event=push' in req.full_url and f'head_sha={A}' in req.full_url
        return _Resp(json.dumps(dict(workflow_runs=runs)).encode())
    return op


def test_prior_push_success_requires_the_same_push_workflow_on_that_commit():
    good = dict(id=7, html_url='h', head_sha=A, event='push', status='completed', conclusion='success', path=C.PUSH_WORKFLOW)
    call = lambda runs, **k: C.prior_push_success(A, repo='o/r', token='tok', opener=_opener(runs, **k))
    assert call([good])['run_id'] == 7 and call([good])['event'] == 'push'
    for bad in (dict(good, conclusion='failure'), dict(good, status='in_progress'), dict(good, head_sha=B),
                dict(good, event='pull_request'), dict(good, event='workflow_dispatch'), dict(good, path='.github/workflows/verify.yml')):
        assert call([bad]) is None, bad
    assert call([good], boom=True) is None
    assert C.prior_push_success(A, repo='o/r', token=None, opener=_opener([good])) is None
    assert C.prior_push_success('nope', repo='o/r', token='tok', opener=_opener([good])) is None


def test_reused_rechecks_and_labels_every_skipped_step(monkeypatch, tmp_path):
    monkeypatch.setattr(V, 'git_info', lambda: dict(commit=B))
    monkeypatch.setattr(V, 'dependency_versions', lambda: {})
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    yes = dict(reuse=True, why='docs', reused_from=A, prior=dict(run_id=5, url='https://run/5'), files=['docs/s.md'])
    monkeypatch.setattr(C, 'decide', lambda *a, **k: yes)
    assert C.main(['reused', '--before', A, '--head', B, '--out', str(tmp_path / 'y')]) == 0
    s = json.load(open(tmp_path / 'y' / 'latest_push-fast.json'))
    skipped = {x['name']: x for x in s['steps'] if x['status'] == 'skipped'}
    assert set(skipped) == {'tests (fast set: -m "not slow")', 'installer preflight'}
    assert all(x['detail'].startswith('REUSED') and A[:12] in x['detail'] and 'push run 5' in x['detail'] for x in skipped.values())
    assert any(x['name'].startswith('static:') and x['status'] == 'passed' for x in s['steps'])
    monkeypatch.setattr(C, 'decide', lambda *a, **k: dict(reuse=False, why='code or config changed'))
    assert C.main(['reused', '--before', A, '--head', B, '--out', str(tmp_path / 'n')]) == 1


def test_plan_writes_the_decision(monkeypatch, tmp_path):
    out = tmp_path / 'gh_out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(out)); monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    monkeypatch.setattr(C, 'decide', lambda *a, **k: dict(reuse=True, why='x'))
    assert C.main(['plan', '--before', A, '--head', B]) == 0
    assert out.read_text().splitlines() == ['reuse=true']


# ---------------------------------------------------------------- CI-QUOTA-01: PR "verify fast" docs-only reuse (fail-closed)
def _wq_steps():
    return WQ.split('\n  fast:\n')[1].split('    steps:\n')[1].split('\n      - ')


def test_pr_fast_job_always_runs_and_reuse_is_step_level_only():
    """The required job keeps its name and has no job-level `if`; exactly one of the two gate steps runs (complementary
    conditions on the same plan output); the plan runs after the base fetch and before both; summary upload is kept."""
    assert _jobs(WQ) == ['verify fast'] and '\n    if:' not in WQ.split('\n  fast:\n')[1]
    st = _wq_steps()
    idx = lambda pred: [i for i, x in enumerate(st) if pred(x)]
    plan, = idx(lambda x: x.startswith('id: plan'))
    reused, = idx(lambda x: 'verify_ci.py pr-reused' in x)
    full, = idx(lambda x: 'python verify.py fast --out verify_out' in x)
    fetch, = idx(lambda x: 'git fetch --no-tags --depth=1 origin "$ZB_GOLDEN_BASE"' in x)
    assert fetch < plan < reused < full
    assert 'run: python verify_ci.py pr-plan --base "$ZB_GOLDEN_BASE" --head "$GITHUB_SHA"' in st[plan] and '\n        if:' not in st[plan]
    assert "if: steps.plan.outputs.reuse == 'true'" in st[reused] and '--base "$ZB_GOLDEN_BASE" --head "$GITHUB_SHA" --out verify_out' in st[reused]
    assert "if: steps.plan.outputs.reuse != 'true'" in st[full] and st[full].startswith('name: verify fast\n')
    assert sum('steps.plan.outputs.reuse' in x for x in st) == 2
    assert 'if: always()' in st[-1] and 'upload-artifact' in st[-1]
    assert 'ZB_GOLDEN_BASE: ${{ github.event.pull_request.base.sha }}' in WQ and 'fetch-depth' not in WQ   # shallow kept


def _pr_repo(tmp_path):
    """A master commit B and GitHub-style merge commits (first parent = B) for each PR shape: {case: (base, merge)}."""
    d = str(tmp_path)
    def g(*a, inp=None):
        return subprocess.run(['git', '-C', d] + list(a), capture_output=True, text=True, check=True, input=inp,
                              encoding='utf-8').stdout.strip()
    g('init', '-q', '-b', 'master'); g('config', 'user.email', 't@t'); g('config', 'user.name', 't')
    g('config', 'core.autocrlf', 'false')   # Windows-safe: no symlink rights, no POSIX exec bits, no reserved filename chars
    def w(rel, txt, mode=None):
        p = os.path.join(d, *rel.split('/')); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, 'w', encoding='utf-8', newline='\n').write(txt)
    w('engine.py', 'x=1\n'); w('README.md', 'r\n'); w('docs/s.md', 'a\n'); w('docs/t.md', 't\n')
    g('add', '-A'); g('commit', '-qm', 'base'); base = g('rev-parse', 'HEAD')
    out = {}
    def pr(case, edit, staged=lambda: None):
        g('checkout', '-q', '-b', case, base); edit(); g('add', '-A'); staged()
        g('commit', '-qm', case, '--allow-empty')
        g('checkout', '-q', '--detach', base)
        g('merge', '-q', '--no-ff', '--no-edit', case)                     # what refs/pull/N/merge is: base first
        out[case] = (base, g('rev-parse', 'HEAD'))
        g('checkout', '-q', 'master')
    def entry(mode, rel, data=None):
        """Special git modes are built in the INDEX (never checked out), so the fixture runs the same on Windows."""
        sha = base if data is None else g('hash-object', '-w', '--stdin', inp=data)
        g('update-index', '--add', '--cacheinfo', f'{mode},{sha},{rel}')
    pr('docs', lambda: w('docs/s.md', 'b\n'))
    pr('docs_new', lambda: w('docs/ci/notes.md', 'n\n'))
    pr('docs_delete', lambda: os.remove(os.path.join(d, 'docs', 't.md')))
    pr('docs_unicode', lambda: w('docs/\u00fcber notes \u00e9t\u00e9.md', 'u\n'))
    pr('code', lambda: (w('docs/s.md', 'b\n'), w('engine.py', 'x=2\n')))
    pr('py_under_docs', lambda: w('docs/helper.py', 'import os\n'))
    pr('py_renamed_into_docs', lambda: g('mv', 'engine.py', 'docs/engine.md'))
    pr('renamed_out_of_docs', lambda: g('mv', 'docs/s.md', 'notes.md'))
    pr('readme', lambda: w('README.md', 'changed\n'))
    pr('symlink', lambda: None, staged=lambda: entry('120000', 'docs/link.md', '../engine.py'))
    pr('executable', lambda: None, staged=lambda: entry('100755', 'docs/run.md', '#!/bin/sh\n'))
    pr('gitlink', lambda: None, staged=lambda: entry('160000', 'docs/sub'))
    pr('empty', lambda: None)
    g('checkout', '-q', '-b', 'linear', base); w('docs/s.md', 'z\n'); g('commit', '-qam', 'linear')
    out['not_a_merge'] = (base, g('rev-parse', 'HEAD')); g('checkout', '-q', 'master')
    # master moved (docs/t.md) after the PR branched (docs/s.md): the PR head is the SECOND parent and also differs from
    # the merge only in docs - claiming it as the base must still be refused (only the first parent is the base)
    g('checkout', '-q', '-b', 'pr2', base); w('docs/s.md', 'p\n'); g('commit', '-qam', 'pr2'); pr2 = g('rev-parse', 'HEAD')
    g('checkout', '-q', 'master'); w('docs/t.md', 'm\n'); g('commit', '-qam', 'master docs'); m2 = g('rev-parse', 'HEAD')
    g('checkout', '-q', '--detach', m2); g('merge', '-q', '--no-ff', '--no-edit', 'pr2')
    out['two_sided'] = (m2, g('rev-parse', 'HEAD')); out['two_sided_pr_head'] = (pr2, out['two_sided'][1])
    g('checkout', '-q', 'master')
    return out


@pytest.fixture
def pr_repo(monkeypatch, tmp_path):
    real_run = V.run
    monkeypatch.setattr(V, 'run', lambda cmd, timeout, env=None, cwd=None: real_run(cmd, timeout, env=env, cwd=str(tmp_path)))
    return _pr_repo(tmp_path)


def _pr(cases, case, lookup=lambda sha: dict(run_id=1, url='u'), event='pull_request', base=None, head=None, checked_out=None):
    b, h = cases[case]
    b = b if base is None else base
    h = h if head is None else head
    return C.decide_pr(event, b, h, lookup=lookup, checked_out=h if checked_out is None else checked_out)


def test_pr_reuse_only_for_plain_documents_under_docs(pr_repo):
    for case in ('docs', 'docs_new', 'docs_delete', 'docs_unicode'):
        d = _pr(pr_repo, case)
        assert d['reuse'] is True and d['reused_from'] == pr_repo[case][0] and d['prior']['run_id'] == 1, (case, d)
    for case, why in (('code', 'code or config'), ('py_under_docs', 'code or config'), ('py_renamed_into_docs', 'code or config'),
                      ('renamed_out_of_docs', 'code or config'), ('readme', 'code or config'), ('empty', 'empty change'),
                      ('symlink', 'symlink'), ('executable', 'executable'), ('gitlink', 'submodule'),
                      ('not_a_merge', 'not a merge commit')):
        d = _pr(pr_repo, case)
        assert d['reuse'] is False and why in d['why'], (case, d)


def test_pr_reuse_requires_the_exact_base_the_checkout_and_a_passing_push_run(pr_repo):
    base, merge = pr_repo['docs']
    other_merge = pr_repo['docs_new'][1]
    side = pr_repo['not_a_merge'][1]
    seen = []
    assert _pr(pr_repo, 'docs', lookup=lambda s: seen.append(s))['reuse'] is False and seen == [base]   # no push run on base
    assert 'no successful push run' in _pr(pr_repo, 'docs', lookup=lambda s: None)['why']
    for ev in ('push', 'pull_request_target', 'workflow_dispatch', ''):
        assert _pr(pr_repo, 'docs', event=ev)['reuse'] is False, ev
    assert _pr(pr_repo, 'docs', base=side)['reuse'] is False                        # first parent is not the claimed base
    assert _pr(pr_repo, 'docs', checked_out=other_merge)['reuse'] is False          # tested tree is another commit
    for bad in ('', C.ZERO, 'c' * 40, base[:12], base.upper()):
        assert _pr(pr_repo, 'docs', base=bad)['reuse'] is False, bad
        assert _pr(pr_repo, 'docs', head=bad, checked_out=bad)['reuse'] is False, bad
    assert _pr(pr_repo, 'two_sided')['reuse'] is True                              # real base (first parent): fine
    d = _pr(pr_repo, 'two_sided_pr_head')                                           # second parent claimed as base
    assert d['reuse'] is False and 'not a merge commit on top of base' in d['why']
    # second parent (the PR head) as "base": the merge commit's first parent is master, so it is refused
    assert C.decide_pr('pull_request', C.commit_parents(merge)[1], merge, lookup=lambda s: dict(run_id=1),
                       checked_out=merge)['reuse'] is False


def test_pr_reuse_git_errors_are_no(pr_repo, monkeypatch):
    base, merge = pr_repo['docs']
    monkeypatch.setattr(V, 'run', lambda cmd, timeout, env=None, cwd=None: (128, 'fatal: bad object', 0.0))
    d = C.decide_pr('pull_request', base, merge, lookup=lambda s: dict(run_id=1), checked_out=merge)
    assert d['reuse'] is False
    assert C.commit_parents(merge) is None and C.tree_diff(base, merge) is None
    monkeypatch.setattr(V, 'run', lambda cmd, timeout, env=None, cwd=None: (0, ':100644 100644 abc def M\0', 0.0))
    assert C.tree_diff(base, merge) is None                                         # truncated -z output


def test_pr_reuse_api_error_runs_the_full_gate(pr_repo):
    """A failing runs API (network, auth, rate limit) answers None, so the full gate runs."""
    base, merge = pr_repo['docs']
    look = lambda sha: C.prior_push_success(sha, repo='o/r', token='tok', opener=_opener([], boom=True))
    assert C.decide_pr('pull_request', base, merge, lookup=look, checked_out=merge)['reuse'] is False


def test_pr_plan_writes_the_decision_and_fails_closed(monkeypatch, tmp_path):
    out = tmp_path / 'gh_out'
    monkeypatch.setenv('GITHUB_OUTPUT', str(out)); monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    monkeypatch.setattr(C, 'decide_pr', lambda *a, **k: dict(reuse=True, why='x'))
    assert C.main(['pr-plan', '--base', A, '--head', B]) == 0
    def boom(*a, **k): raise RuntimeError('unexpected')
    monkeypatch.setattr(C, 'decide_pr', boom)
    assert C.main(['pr-plan', '--base', A, '--head', B]) == 0
    assert out.read_text(encoding='utf-8').splitlines() == ['reuse=true', 'reuse=false']


def test_pr_reused_rechecks_and_labels_every_skipped_step(monkeypatch, tmp_path):
    monkeypatch.setattr(V, 'git_info', lambda: dict(commit=B))
    monkeypatch.setattr(V, 'dependency_versions', lambda: {})
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    yes = dict(reuse=True, why='docs', reused_from=A, prior=dict(run_id=5, url='https://run/5'), files=['docs/s.md'])
    got, ran = [], []
    def fake_pytest(rep, name, args, timeout):
        ran.append((name, tuple(args))); rep.step(name, True)
    monkeypatch.setattr(V, 'pytest_step', fake_pytest)
    monkeypatch.setattr(C, 'decide_pr', lambda *a, **k: got.append(a) or yes)
    assert C.main(['pr-reused', '--base', A, '--head', B, '--out', str(tmp_path / 'y')]) == 0
    assert ran == [('tests (PR-base dependent, always run)', C.PR_BASE_TESTS)]          # base-dependent tests really run
    assert got == [('pull_request', A, B)]
    s = json.load(open(tmp_path / 'y' / 'latest_fast.json', encoding='utf-8'))
    assert s['level'] == 'fast' and s['reuse']['reused_from'] == A
    skipped = {x['name']: x for x in s['steps'] if x['status'] == 'skipped'}
    assert set(skipped) == {'tests (fast set: -m "not slow")', 'installer preflight'}
    assert all(x['detail'].startswith('REUSED') and A[:12] in x['detail'] and 'push run 5' in x['detail'] for x in skipped.values())
    assert any(x['name'].startswith('static:') and x['status'] == 'passed' for x in s['steps'])
    monkeypatch.setattr(C, 'decide_pr', lambda *a, **k: dict(reuse=False, why='code or config changed'))
    assert C.main(['pr-reused', '--base', A, '--head', B, '--out', str(tmp_path / 'n')]) == 1
    def fail_pytest(rep, name, args, timeout): rep.step(name, False, why='1 failed')
    monkeypatch.setattr(V, 'pytest_step', fail_pytest)                                # a failing base test fails the reuse
    monkeypatch.setattr(C, 'decide_pr', lambda *a, **k: yes)
    assert C.main(['pr-reused', '--base', A, '--head', B, '--out', str(tmp_path / 'f')]) == 1
    def boom(*a, **k): raise RuntimeError('unexpected')
    monkeypatch.setattr(C, 'decide_pr', boom)
    assert C.main(['pr-reused', '--base', A, '--head', B, '--out', str(tmp_path / 'e')]) == 1


def test_pr_reuse_always_runs_every_test_that_reads_the_pr_base():
    """Codex review of a2a7a50: push uses event.before + full history, PR uses base.sha + shallow checkout, so a passed push
    run does not cover tests that read ZB_GOLDEN_BASE. Every such test file must be in PR_BASE_TESTS (and exist)."""
    readers = set()
    for dp, dn, fn in os.walk(os.path.join(ROOT, 'tests')):
        for f in fn:
            if f.endswith('.py') and f != 'test_ci.py':
                p = os.path.join(dp, f)
                if 'ZB_GOLDEN_BASE' in open(p, encoding='utf-8').read():
                    readers.add(os.path.relpath(p, ROOT).replace(os.sep, '/'))
    assert readers and readers <= set(C.PR_BASE_TESTS), readers - set(C.PR_BASE_TESTS)
    assert all(os.path.isfile(os.path.join(ROOT, *t.split('/'))) for t in C.PR_BASE_TESTS)


def test_pr_reuse_scope_stays_docs_only():
    """Root documents are read by executed tests (tests/test_installer.py hashes README.md), so *.md outside docs/ never
    qualifies; the rule is the same docs_only as the push reuse."""
    assert 'README.md' in open(os.path.join(ROOT, 'tests', 'test_installer.py'), encoding='utf-8').read()
    for bad in (['README.md'], ['CLAUDE.md'], ['ROADMAP.md'], ['research_evidence/x.md'], ['tests/golden/notes.md']):
        assert not C.docs_only(bad), bad
    assert C.DOCS_PREFIXES == ('docs/',)


def test_codeql_advanced_setup_is_only_a_proposal():
    """Default CodeQL setup and an advanced codeql workflow cannot coexist; switching is an owner settings change, so the
    advanced workflow ships only as an inert document (never under .github/workflows, never a .yml there)."""
    wfdir = os.path.join(ROOT, '.github', 'workflows')
    assert not [f for f in os.listdir(wfdir) if 'codeql' in f.lower()]
    prop = os.path.join(ROOT, 'docs', 'ci', 'codeql-advanced-proposal.yml.txt')
    txt = open(prop, encoding='utf-8').read()
    assert txt.startswith('# CI-QUOTA-01 PROPOSAL ONLY - NOT AN ACTIVE WORKFLOW')
    assert "- '**/*.py'" in txt and "- '.github/workflows/**'" in txt and 'schedule:' in txt and 'branches: [master]' in txt


def test_nothing_executed_reads_docs():
    """The reuse rule rests on this: no code, script, page, workflow or config outside docs/ refers to docs/."""
    allowed = {os.path.join(ROOT, 'verify_ci.py'), os.path.join(ROOT, 'tests', 'test_ci.py')}
    exts = ('.py', '.pyw', '.ps1', '.psm1', '.bat', '.cmd', '.html', '.js', '.spec', '.yml', '.yaml', '.toml', '.ini', '.cfg')
    hits, scanned = [], set()
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if d not in ('.git', 'docs', 'data', 'data1h', 'data_long', 'research', 'dev_out', 'verify_out', '__pycache__')]
        for fn in fns:
            p = os.path.join(dp, fn)
            if p in allowed or not fn.lower().endswith(exts): continue
            scanned.add(os.path.relpath(p, ROOT).replace(os.sep, '/'))
            txt = open(p, encoding='utf-8', errors='ignore').read()
            # External documentation URLs are provenance, not runtime reads from
            # the repository's local docs/ tree.
            txt = re.sub(r'https?://[^\s\'\"]+', '', txt)
            if re.search(r"""['"/\\]docs['"/\\]""", txt): hits.append(os.path.relpath(p, ROOT))
    assert {'.github/workflows/verify.yml', '.github/workflows/verify-push.yml', '.github/workflows/verify-fast.yml'} <= scanned
    assert hits == []


def test_c257_original_scaffold_is_fetched_and_blob_checked_in_both_shallow_workflows():
    commit = '27f3eef77a4d10d300a288ef917fc5842170550d'
    path = 'research_evidence/prereg/funding_shock_reversal_xsec_c257_successor.v1.json'
    for workflow in (WF, WQ):
        assert f'git fetch --no-tags --depth=1 origin {commit}\n' in workflow
        assert f"git cat-file -e '{commit}^{{commit}}'" in workflow
        assert f"git cat-file -e '{commit}:{path}'" in workflow


def test_c258_frozen_authority_base_is_fetched_in_both_shallow_workflows():
    commit = '6754a336652496952aaab82e42fbe9bd6171430a'
    for workflow in (WF, WQ):
        assert f'git fetch --no-tags --depth=1 origin {commit}\n' in workflow
        assert f"git cat-file -e '{commit}^{{commit}}'" in workflow


# ---------------------------------------------------------------- round 2: deterministic dataset bytes on every checkout
def _manifest():
    return json.load(open(os.path.join(ROOT, 'DATA_MANIFEST.json'), encoding='utf-8'))['files']


def _git(*a, cwd=ROOT):
    return subprocess.run(['git', '-C', cwd] + list(a), capture_output=True, text=True)


def test_every_manifest_file_is_checked_out_with_lf():
    """Codex round 2 P1: Git for Windows (core.autocrlf=true) converted the 64 hashed CSVs to CRLF. .gitattributes pins
    eol=lf for every manifest path and for DATA_MANIFEST.json itself."""
    paths = list(_manifest()) + ['DATA_MANIFEST.json']
    assert len(paths) == 65
    if _git('rev-parse', '--git-dir').returncode != 0: pytest.skip('not a git checkout')
    out = _git('check-attr', 'eol', '--', *paths).stdout.splitlines()
    eol = {l.split(': ')[0]: l.rsplit(': ', 1)[1] for l in out}
    assert {p: eol.get(p) for p in paths} == {p: 'lf' for p in paths}
    ga = open(os.path.join(ROOT, '.gitattributes'), encoding='utf-8').read()
    assert '*.bat' not in ga                                               # the CRLF launchers are left alone


@pytest.mark.slow
def test_a_fresh_autocrlf_clone_passes_the_manifest_check(tmp_path):
    """A brand-new clone with core.autocrlf=true (Git for Windows' default) must reproduce the hashed bytes exactly."""
    if _git('rev-parse', '--git-dir').returncode != 0: pytest.skip('not a git checkout')
    if _git('cat-file', '-e', 'HEAD:.gitattributes').returncode != 0: pytest.skip('.gitattributes not committed in this checkout')
    dst = tmp_path / 'clone'
    r = subprocess.run(['git', '-c', 'core.autocrlf=true', 'clone', '-q', '--no-hardlinks', ROOT, str(dst)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert _git('config', 'core.autocrlf', cwd=str(dst)).stdout.strip() in ('', 'true')
    bad = []
    for rel, meta in _manifest().items():
        b = open(dst / rel, 'rb').read()
        if b'\r\n' in b or hashlib.sha256(b).hexdigest() != meta['sha256']: bad.append(rel)
    assert bad == [], f'{len(bad)} manifest files differ in a fresh autocrlf=true clone, e.g. {bad[:3]}'
    rep = V.Report('full', str(tmp_path / 'rep'))
    old = V.ROOT
    try:
        V.ROOT = str(dst); assert V.manifest_check(rep)
    finally:
        V.ROOT = old


def test_shallow_ci_fetches_the_f01f02_repro_pin_commit():
    """Codex 6492724762: the FACTORY-F01F02-REPRO contract hashes `git show f189ff7:<path>` blobs, which a shallow
    Actions checkout lacks. Both workflows that run the fast tests must fetch that exact commit and fail closed."""
    sha = 'f189ff7ba64a4ce2a3ed0a6699f556335df33e14'
    for name in ('verify-fast.yml', 'verify.yml'):
        wf = WORKFLOWS[name]
        assert f'git fetch --no-tags --depth=1 origin {sha}\n' in wf, name
        assert f"git cat-file -e '{sha}^{{commit}}'\n" in wf, name
        assert wf.index(f'origin {sha}') < wf.index(f"cat-file -e '{sha}"), name
