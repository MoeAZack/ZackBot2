"""T04d: faster GitHub CI, built on verify.py's canonical full plan (no gate is weakened).

    python verify_ci.py part tests|replay2|replay1-ui --out DIR     one exact slice of verify.FULL_PLAN, as a parallel job
    python verify_ci.py merge --parts DIR --out DIR [--expected-sha SHA]
                                                                    the required "verify full" check: the checked-out commit
                                                                    must be the approved SHA, the slices an exact partition of
                                                                    verify.FULL_PLAN, every slice present once, on this commit,
                                                                    passed, with exactly its steps in order -> one summary
    python verify_ci.py guard --expected SHA                        exit 0 only if the checked-out commit IS that SHA
    python verify_ci.py plan --before SHA --head SHA                push workflow (master) only: docs-only reuse decision
    python verify_ci.py reused --before SHA --head SHA --out DIR    push workflow (master) only: re-proves reuse, runs the
                                                                    cheap static checks, records heavy steps SKIPPED (reused)
    python verify_ci.py pr-plan --base SHA --head SHA               PR "verify fast" only: docs-only reuse decision against
                                                                    the base commit's successful push check
    python verify_ci.py pr-reused --base SHA --head SHA --out DIR   PR "verify fast" only: re-proves reuse, runs the cheap
                                                                    static checks, records heavy steps SKIPPED (reused)

Workflows (round 2, Codex review on 99a276e + owner speed decision):
  - verify-fast.yml  (pull_request into master): the ONLY producer of the required "verify fast" - one run per PR commit.
  - verify.yml       (pull_request `labeled` into master ONLY): the ONLY producer of the required "verify full".
    Codex adds the label `full-ready` once code review is clean (round 4: a workflow_dispatch run is not counted in the
    PR's required-check rollup; a pull_request run is). The event's PR head SHA is format-checked as the first step of
    every job, checked out explicitly, re-proved after checkout (`guard`), recorded in every slice and re-checked by
    `merge --expected-sha`. Any other label runs no slice and names the aggregator "full gate not requested", so it can
    never publish "verify full". synchronize does not start this workflow, so a later commit has no "verify full" and
    branch protection blocks it until Codex removes and re-adds `full-ready`. Rejected review iterations therefore
    cost only "verify fast" (no full run).
  - verify-push.yml  (push to master ONLY, job "push fast", not required): one fast run per master commit, so a feature
    commit is never verified twice. Docs-only reuse exists only here and only from the same context:
      - push event, a real previous commit (`before`, not all zeros) that is an ancestor of the new head;
      - every changed file is a document under docs/ (no code/config extension; nothing executed reads docs/);
      - a successful run of the SAME push workflow, from a push event, on exactly `before`.
    Any error or unknown answer means "no reuse". The summary records the run it reused.
  - verify-fast.yml (CI-QUOTA-01, owner request): the job "verify fast" ALWAYS runs and publishes its name. Its heavy
    steps are recorded REUSED (static + manifest checks still run) only when the checked-out PR merge commit's first
    parent is the event's base, the base -> merge tree diff is non-empty and only plain documents under docs/, and the
    push workflow passed on exactly that base (decide_pr). Anything else - or any doubt - runs `verify.py fast`.
    `verify full` (verify.yml) is never reused.
No required job has a job-level condition that can skip it; the full aggregator uses `if: always()` so that a failed or
cancelled slice FAILS "verify full" instead of skipping it.
"""
import argparse, glob, json, os, re, sys, urllib.parse, urllib.request
import verify as V

DOCS_PREFIXES = ('docs/',)
CODE_EXT = ('.py', '.pyw', '.ps1', '.psm1', '.bat', '.cmd', '.js', '.html', '.yml', '.yaml', '.toml', '.ini', '.cfg', '.json',
            '.txt', '.spec')
ZERO = '0' * 40
SHA_RX = re.compile(r'[0-9a-f]{40}')
PUSH_WORKFLOW = '.github/workflows/verify-push.yml'
FULL_WORKFLOW = '.github/workflows/verify.yml'
FAST_WORKFLOW = '.github/workflows/verify-fast.yml'
PARTS = {                                       # slice -> the FULL_PLAN steps it runs (plan order is kept)
    'tests': ['tests (all)'],
    'replay2': [V.REPLAYS[1][0]],
    'replay1-ui': [V.REPLAYS[0][0], V.UI_STEP],  # the UI harness seeds its closed trades from replay 1 of the same run
}


def head_problem(expected, actual):
    """Why `actual` (the checked-out commit) is not the approved full-gate SHA `expected` (None = it is)."""
    if not SHA_RX.fullmatch(expected or ''): return f'approved head_sha {expected!r} is not a full 40-character SHA'
    if actual != expected: return f'checked-out commit {str(actual)[:12]} is not the approved head {expected[:12]} (stale or moved head)'
    return None


def cmd_guard(a):
    actual = V.git_info().get('commit')     # the CHECKED-OUT commit (git rev-parse HEAD), never the event's merge ref
    prob = head_problem(a.expected, actual)
    print(f"exact-head guard: {'OK ' + str(actual) if prob is None else 'REFUSED - ' + prob}", flush=True)
    return 0 if prob is None else 1


def plan_names():
    return [n for n, _ in V.FULL_PLAN]


def partition_problems():
    """Why the slices are not an exact, duplicate-free partition of verify.FULL_PLAN ([] = they are)."""
    flat = [s for steps in PARTS.values() for s in steps]
    plan = plan_names()
    out = []
    if len(flat) != len(set(flat)): out.append('a step is in more than one slice')
    if set(flat) - set(plan): out.append(f'slices run steps that are not in the plan: {sorted(set(flat) - set(plan))}')
    if set(plan) - set(flat): out.append(f'plan steps missing from every slice: {sorted(set(plan) - set(flat))}')
    return out


# ---------------------------------------------------------------- parallel slices of verify.py full
def _report(level, out):
    rep = V.Report(level, os.path.abspath(out))
    rep.data['git'] = V.git_info()
    rep.data['dependencies'] = V.dependency_versions()
    bi = os.path.join(V.ROOT, 'build_info.py')
    rep.data['build_id'] = re.search(r"'(.*)'", open(bi).read()).group(1) if os.path.exists(bi) else 'dev'
    rep.data['ci'] = dict(run_id=os.environ.get('GITHUB_RUN_ID'), run_number=os.environ.get('GITHUB_RUN_NUMBER'),
                          event=os.environ.get('GITHUB_EVENT_NAME'), workflow=os.environ.get('GITHUB_WORKFLOW'))
    print(f"VERIFY {level.upper()} - commit {str(rep.data['git'].get('commit'))[:12]} - {rep.data['started']} Cairo", flush=True)
    return rep


def cmd_part(a):
    rep = _report(f'full-{a.name}', a.out)
    bad = partition_problems()
    if bad:
        rep.step('slice plan covers verify.py full exactly', False, why='; '.join(bad))
        return rep.finish()
    V.run_full_plan(rep, names=PARTS[a.name])
    return rep.finish()


def load_parts(parts_dir):
    """{slice: [summaries]} from latest_full-<slice>.json files anywhere under parts_dir (one artifact folder per slice)."""
    found = {}
    for p in glob.glob(os.path.join(parts_dir, '**', 'latest_full-*.json'), recursive=True):
        name = os.path.basename(p)[len('latest_full-'):-len('.json')]
        try: found.setdefault(name, []).append(json.load(open(p, encoding='utf-8')))
        except Exception as e: found.setdefault(name, []).append(dict(error=f'unreadable summary: {e}'))
    return found


def slice_problem(name, s, commit):
    """Why one slice summary cannot be merged (None = it can): exact level, commit, passed, ordered step list, statuses."""
    if not isinstance(s, dict) or s.get('error'): return (s or {}).get('error') or 'malformed summary'
    if s.get('level') != f'full-{name}': return f"wrong level {s.get('level')!r}"
    if not commit or (s.get('git') or {}).get('commit') != commit: return 'slice ran on another commit'
    if s.get('passed') is not True: return f"slice passed={s.get('passed')!r}"
    steps = s.get('steps')
    if not isinstance(steps, list) or not all(isinstance(x, dict) for x in steps): return 'malformed step list'
    names = [x.get('name') for x in steps]
    if names != PARTS[name]: return f'step list {names} is not exactly {PARTS[name]}'
    bad = [x.get('name') for x in steps if x.get('status') != 'passed']
    if bad: return f'steps not passed: {bad}'
    return None


def cmd_merge(a):
    rep = _report('full', a.out)
    commit = rep.data['git'].get('commit')
    if a.expected_sha is not None:                               # the labelled final gate: bind to the PR head SHA
        prob = head_problem(a.expected_sha, commit)
        rep.data['approved_head_sha'] = a.expected_sha
        rep.step('exact approved head', prob is None, why=prob)
    V.static_checks(rep)
    V.manifest_check(rep)
    bad = partition_problems()
    rep.step('slice plan covers verify.py full exactly', not bad, why='; '.join(bad) or None, plan=plan_names())
    found = load_parts(a.parts)
    rep.data['parts'] = {}
    extra = sorted(set(found) - set(PARTS))
    if extra: rep.step('no unexpected slice summaries', False, why=f'unexpected slices: {extra}')
    by_name = {}
    for name in PARTS:
        got = found.get(name) or []
        prob = f'{len(got)} summaries found (expected exactly 1)' if len(got) != 1 else slice_problem(name, got[0], commit)
        rep.data['parts'][name] = dict(problem=prob, run=(got[0].get('ci') if len(got) == 1 and isinstance(got[0], dict) else None))
        if prob is None:
            for x in got[0]['steps']: by_name[x['name']] = x
            for key in ('tests', 'replays'): rep.data.setdefault(key, {}).update(got[0].get(key) or {})
            if got[0].get('ui') is not None: rep.data['ui'] = got[0]['ui']
        else:
            for step in PARTS[name]: by_name[step] = dict(name=step, status='FAILED', why=f'slice "{name}": {prob}')
    for step in plan_names():                                    # the merged summary lists the gates in plan order
        x = by_name.get(step) or dict(why='no slice ran this step')
        info = {k: v for k, v in x.items() if k not in ('name', 'status', 'seconds', 'why')}
        rep.step(step, x.get('status') == 'passed', x.get('seconds', 0.0), why=x.get('why'), **info)
    V.installer_mode(rep, 'buildcheck', 3600)                    # Windows only, exactly as verify.py full (skipped on Linux)
    return rep.finish()


# ---------------------------------------------------------------- push workflow only: docs-only reuse
def changed_files(before, head):
    """Files changed from before to head, or None when git cannot tell (unknown commit, not an ancestor, git error)."""
    if not (SHA_RX.fullmatch(before or '') and SHA_RX.fullmatch(head or '')) or before == ZERO: return None
    rc, _, _ = V.run(['git', 'merge-base', '--is-ancestor', before, head], 60)
    if rc != 0: return None
    rc, out, _ = V.run(['git', 'diff', '--name-only', '--no-renames', f'{before}..{head}'], 120)
    if rc != 0: return None
    return [l.strip() for l in out.splitlines() if l.strip()]


def docs_only(files):
    """True only for a non-empty change set of documents under docs/ (code- or config-like files there do not count)."""
    return bool(files) and all(f.startswith(DOCS_PREFIXES) and '..' not in f and not f.lower().endswith(CODE_EXT) for f in files)


def prior_push_success(sha, repo=None, token=None, opener=urllib.request.urlopen):
    """The successful run of the push workflow, from a push event, on exactly `sha` - or None. Fail-closed."""
    repo = repo or os.environ.get('GITHUB_REPOSITORY'); token = token or os.environ.get('GITHUB_TOKEN')
    if not (repo and token and SHA_RX.fullmatch(sha or '')): return None
    q = urllib.parse.urlencode(dict(head_sha=sha, event='push', status='success', per_page=50))
    req = urllib.request.Request(f'https://api.github.com/repos/{repo}/actions/runs?{q}', headers={
        'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'})
    try:
        with opener(req, timeout=30) as r: data = json.loads(r.read().decode('utf-8'))
    except Exception as e:
        print(f'reuse: run lookup failed ({e})', flush=True); return None
    for run in data.get('workflow_runs') or []:
        if (run.get('head_sha') == sha and run.get('event') == 'push' and run.get('status') == 'completed'
                and run.get('conclusion') == 'success' and run.get('path') == PUSH_WORKFLOW):
            return dict(run_id=run.get('id'), url=run.get('html_url'), event='push', workflow=PUSH_WORKFLOW, head_sha=sha)
    return None


def decide(event, before, head, lookup=prior_push_success):
    """dict(reuse=bool, why=str, ...). Every 'no' is explicit so the log shows why the full check ran."""
    if event != 'push': return dict(reuse=False, why=f'event {event}: reuse exists only for push')
    files = changed_files(before, head)
    if files is None: return dict(reuse=False, why=f'no usable previous commit ({(before or "none")[:12]} -> {(head or "none")[:12]})')
    if not docs_only(files): return dict(reuse=False, why='code or config changed', files=files[:20])
    prior = lookup(before)
    if not prior: return dict(reuse=False, why=f'no successful push run of {PUSH_WORKFLOW} on {before[:12]}', files=files)
    return dict(reuse=True, why=f'docs-only change on top of {before[:12]}, where the push check passed', reused_from=before,
                prior=prior, files=files)


# ---------------------------------------------------------------- PR workflow: docs-only reuse of the base's push check
# The required "verify fast" job always runs and always publishes its name; only its heavy steps can be recorded REUSED.
# What is compared is the TESTED tree (the PR merge commit GitHub checks out) against the base commit whose push check
# passed - not the PR's own diff - so whatever the branch history, the reused proof covers every byte outside docs/.
REGULAR_MODES = ('100644', '000000')            # a plain non-executable file, or absent on one side (added/deleted)


def commit_parents(sha):
    """The parent SHAs recorded in the commit object itself (works in a shallow checkout), or None."""
    if not SHA_RX.fullmatch(sha or ''): return None
    rc, out, _ = V.run(['git', 'cat-file', 'commit', sha], 60)
    if rc != 0: return None
    head = out.split('\n\n', 1)[0].splitlines()
    return [l[len('parent '):] for l in head if l.startswith('parent ')]


def tree_diff(base, head):
    """[(old_mode, new_mode, status, path)] from base to head (paths unquoted, no rename pairing), or None on any git error."""
    rc, out, _ = V.run(['git', 'diff', '--raw', '-z', '--no-renames', '--no-ext-diff', base, head], 120)
    if rc != 0: return None
    tok, rows = out.split('\0'), []
    if tok and tok[-1] == '': tok.pop()
    if len(tok) % 2: return None
    for meta, path in zip(tok[0::2], tok[1::2]):
        f = meta.lstrip(':').split(' ')
        if len(f) != 5: return None
        rows.append((f[0], f[1], f[4], path))
    return rows


def decide_pr(event, base, head, lookup=prior_push_success, checked_out=None):
    """PR "verify fast": dict(reuse=bool, why=str, ...). Reuse only when ALL hold, else the full fast gate runs:
      - pull_request event; base and head are full SHAs; head is the checked-out commit;
      - head is GitHub's merge commit whose FIRST parent is exactly the PR event's base (a master commit);
      - the base -> head tree diff is non-empty and every entry is a plain (100644) document under docs/ (docs_only);
      - the push workflow passed on exactly that base (prior_push_success, same rule as the push reuse)."""
    if event != 'pull_request': return dict(reuse=False, why=f'event {event}: PR reuse exists only for pull_request')
    if not (SHA_RX.fullmatch(base or '') and SHA_RX.fullmatch(head or '')) or base == ZERO:
        return dict(reuse=False, why='base or head is not a full SHA')
    actual = checked_out if checked_out is not None else V.git_info().get('commit')
    if actual != head: return dict(reuse=False, why=f'checked-out commit {str(actual)[:12]} is not {head[:12]}')
    parents = commit_parents(head)
    if not parents or len(parents) != 2 or parents[0] != base:
        return dict(reuse=False, why=f'{head[:12]} is not a merge commit on top of base {base[:12]} (parents {parents})')
    rows = tree_diff(base, head)
    if rows is None: return dict(reuse=False, why=f'git could not diff {base[:12]} -> {head[:12]}')
    files = [r[3] for r in rows]
    if not docs_only(files): return dict(reuse=False, why='empty change, or code or config changed', files=files[:20])
    odd = [r[3] for r in rows if r[0] not in REGULAR_MODES or r[1] not in REGULAR_MODES]
    if odd: return dict(reuse=False, why='a symlink, submodule or executable changed', files=odd[:20])
    prior = lookup(base)
    if not prior: return dict(reuse=False, why=f'no successful push run of {PUSH_WORKFLOW} on base {base[:12]}', files=files)
    return dict(reuse=True, why=f'docs-only change on top of base {base[:12]}, where the push check passed', reused_from=base,
                prior=prior, files=files)


def _gh_output(**kv):
    p = os.environ.get('GITHUB_OUTPUT')
    if p:
        with open(p, 'a', encoding='utf-8') as f:
            for k, v in kv.items(): f.write(f'{k}={v}\n')


def cmd_plan(a):
    d = decide(os.environ.get('GITHUB_EVENT_NAME', ''), a.before, a.head)
    print(f"plan push fast: {'REUSE' if d['reuse'] else 'run'} - {d['why']}", flush=True)
    _gh_output(reuse=str(d['reuse']).lower())
    return 0


def _safe(fn, *args):
    """A decision that raised is a 'no' (fail-closed: the full fast gate runs)."""
    try: return fn(*args)
    except Exception as e: return dict(reuse=False, why=f'reuse decision failed ({type(e).__name__}: {e})')


def cmd_pr_plan(a):
    d = _safe(decide_pr, os.environ.get('GITHUB_EVENT_NAME', ''), a.base, a.head)
    print(f"plan verify fast: {'REUSE' if d['reuse'] else 'run'} - {d['why']}", flush=True)
    _gh_output(reuse=str(d['reuse']).lower())
    return 0


# Tests that read the PR base (ZB_GOLDEN_BASE) - the one thing a master push run cannot have checked for this PR, because the
# push lane uses event.before with full history while the PR lane uses base.sha on a shallow checkout (Codex review of
# a2a7a50). They always run on the PR reuse lane, so reuse never drops base-dependent coverage.
PR_BASE_TESTS = ('tests/golden/test_ledger.py', 'tests/golden/test_hardening.py', 'tests/test_res01_manifest_ledger.py',
                 'tests/test_causal_v4_execution_adapter.py')


def cmd_pr_reused(a):
    """Re-decides independently (does not trust the plan step), then runs static + manifest + the base-dependent tests
    and records the reuse."""
    rep = _report('fast', a.out)
    return _record_reuse(rep, _safe(decide_pr, os.environ.get('GITHUB_EVENT_NAME', ''), a.base, a.head),
                         extra=lambda r: V.pytest_step(r, 'tests (PR-base dependent, always run)', list(PR_BASE_TESTS), 1800))


def cmd_reused(a):
    """Re-decides independently (does not trust the plan step), then runs static + manifest and records the reuse."""
    rep = _report('push-fast', a.out)
    return _record_reuse(rep, decide(os.environ.get('GITHUB_EVENT_NAME', ''), a.before, a.head))


def _record_reuse(rep, d, extra=None):
    rep.data['reuse'] = d
    V.static_checks(rep)
    V.manifest_check(rep)
    if extra is not None: extra(rep)
    if not d['reuse']:
        rep.step('docs-only reuse re-check', False, why=f"the reuse conditions do not hold: {d['why']}")
        return rep.finish()
    for name in ('tests (fast set: -m "not slow")', 'installer preflight'):
        rep.step(name, True, skip=True, detail=f"REUSED: docs-only change; passed on {d['reused_from'][:12]} in push run "
                                               f"{d['prior'].get('run_id')} ({d['prior'].get('url')})", reused_from=d['reused_from'])
    return rep.finish()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('plan', 'reused'):
        p = sub.add_parser(name)
        p.add_argument('--before', default=''); p.add_argument('--head', default='')
        if name == 'reused': p.add_argument('--out', required=True)
    for name in ('pr-plan', 'pr-reused'):
        p = sub.add_parser(name)
        p.add_argument('--base', default=''); p.add_argument('--head', default='')
        if name == 'pr-reused': p.add_argument('--out', required=True)
    p = sub.add_parser('part'); p.add_argument('name', choices=list(PARTS)); p.add_argument('--out', required=True)
    p = sub.add_parser('merge'); p.add_argument('--parts', required=True); p.add_argument('--out', required=True)
    p.add_argument('--expected-sha', default=None)
    p = sub.add_parser('guard'); p.add_argument('--expected', required=True)
    a = ap.parse_args(argv)
    return dict(plan=cmd_plan, reused=cmd_reused, **{'pr-plan': cmd_pr_plan, 'pr-reused': cmd_pr_reused}, part=cmd_part, merge=cmd_merge, guard=cmd_guard)[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
