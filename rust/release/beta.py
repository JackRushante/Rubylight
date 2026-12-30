"""The daily beta, vX.Y.Z-beta.N: what beta.yml decides, starts and clears away. README.md in this folder explains it.

  python rust/release/beta.py plan --notes <file> [--rehearse]
  python rust/release/beta.py verify <commit>
  python rust/release/beta.py quiet
  python rust/release/beta.py start <workflow.yml> [name=value ...]
  python rust/release/beta.py wait <run> [--minutes 120]
  python rust/release/beta.py clean <run of beta.yml> <tag>
  python rust/release/beta.py prune [--dry-run]

plan     takes main's newest green commit and decides whether there is a beta today. If so it writes the
         release text, makes the version commit and pushes it as the beta's tag. There is none while a release is under way or when the host didn't change.
         --rehearse plans one even without changes.
verify   ends with 0 only for a commit on main, or one on top of main that changes nothing but the version and takes
         its workflows from a newer commit of main.
quiet    waits until no run that may log in to the signing account is going. Then it refuses if the last login failed,
         and writes go=false if a release began meanwhile.
start    starts a workflow on main and writes its run. `wait` ends with 0 only if that run ends green.
clean    deletes the tag, the draft and the kept signed files of a beta that wasn't published.
prune    deletes the betas older than the newest full release, and the unsigned release candidates that a published beta
         contains: a host reads only the newest 30 releases, and the weekly version has to stay among them. Also the tag
         of a beta that stopped before `clean` could.

X.Y.Z is the patch after the released version, so 8.3.0 < 8.3.1-beta.1 < 8.3.1-beta.2 < 8.3.1. The version commit is on
top of main's commit, outside any branch: its only ref is the beta's tag. GitHub never lets a workflow's token tag a
commit whose workflows differ from those at main's head, and main moves on while a beta is made. So the commit takes
main's newest workflows, which are also the ones that build it, and is tagged before anything is built or signed.
"""
import argparse, base64, itertools, json, math, os, pathlib, re, subprocess, sys, tempfile, time
import signed_files
from signed_files import Refused, api

ROOT = pathlib.Path(__file__).resolve().parents[2]
REPOSITORY = os.environ.get('GITHUB_REPOSITORY', 'RamazanKara/Rubylight')
PAGE = f'https://github.com/{REPOSITORY}'
TAG = re.compile(r'v(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?')
CANDIDATE = re.compile(r'v\d+\.\d+\.\d+-rc\.\d+')
# The files that carry the workspace version, and what a line of them with a version looks like.
VERSIONED = ('Cargo.toml', 'Cargo.lock', 'rust/web/package.json', 'rust/web/package-lock.json')
VERSION_LINE = re.compile(r'([+-])\s*"?version"?\s*[=:]\s*"([^"]+)",?')
# What the host is made of: rust-windows.yml's paths and the Mac app, less what only tests or releases it.
SOURCES = ('rust/**', 'client/protocol/**', 'packaging/linux/**', 'packaging/debian/**', 'packaging/macos/**',
           'client/app/src/main/jni/pyrowave-renderer/prebuilt/include/**', 'Cargo.*', 'rust-toolchain.toml', '.cargo/**',
           'third-party/**')
NOT_SOURCES = ('rust/**/*.md', 'rust/release/**', 'rust/tests/**', 'client/protocol/**/*.md', 'client/protocol/build-android.sh',
               'client/protocol/desktop/**', 'client/protocol/desktop-config/**', 'client/protocol/desktop-media/**',
               'client/protocol/desktop-ui/**', 'client/protocol/android/**', 'client/protocol/cli/**', 'client/protocol/ffi/**',
               'client/protocol/vendor/sdl3-src/**', 'client/protocol/vendor/rav1d/**', 'client/protocol/vendor/egui_glow/**')
# A subject that says itself that nobody notices it in the host.
QUIET = re.compile(r'(?i)(tests?|lint|ci|docs?|readme|website|nightjar)(\([^)]*\))?:|release (notes?|lines?|page|text)\b')
MOST = 100
TAKEN = 'rubylight-signed'  # beta.yml's own copy, once it has taken them.
ONLY_VERSION = 'Rubylight {}: only the version'
WORKFLOWS = '.github/workflows'
BOT = {'NAME': 'github-actions[bot]', 'EMAIL': '41898282+github-actions[bot]@users.noreply.github.com'}
LOGIN = 'Log in to SimplySign'
# Where that step is, here and in Nightjar's repository.
LOGIN_STEPS = ((None, 'signing-check.yml'), ('RamazanKara/nightjar', 'release.yml'))


def git(*arguments, tree=None):
    who = {f'GIT_{role}_{what}': value for role in ('AUTHOR', 'COMMITTER') for what, value in BOT.items()}
    done = subprocess.run(['git', *arguments], cwd=tree or ROOT, env=os.environ | who, capture_output=True, text=True, encoding='utf-8')
    if done.returncode:
        raise Refused(f'git {arguments[0]}: {done.stderr.strip()}')
    return done.stdout.strip()


def contains(newer, older):
    """Whether `newer` has the commit `older` in its history. Also false for a commit this clone doesn't have."""
    return subprocess.run(['git', 'merge-base', '--is-ancestor', older, newer], cwd=ROOT, capture_output=True).returncode == 0


def send(method, path, body=None):
    done = subprocess.run(['gh', 'api', '-X', method, f'repos/{REPOSITORY}/{path}', *(['--input', '-'] if body else [])],
                          input=json.dumps(body) if body else None, capture_output=True, text=True, encoding='utf-8', timeout=120)
    if done.returncode:
        raise Refused(f'{method} {path}: {(done.stderr or done.stdout).strip()}')
    return json.loads(done.stdout) if done.stdout.strip() else None


def output(**values):
    for name, value in values.items():
        line = f'{name}={str(value).lower() if isinstance(value, bool) else value}'
        print(line)
        if file := os.environ.get('GITHUB_OUTPUT'):
            with open(file, 'a', encoding='utf-8') as out:
                out.write(line + '\n')


def key(tag):
    """A full release's or beta's version for comparing, None for any other tag."""
    found = TAG.fullmatch(tag)
    return found and (int(found[1]), int(found[2]), int(found[3]), int(found[4]) if found[4] else math.inf)


def releases():
    # The newest 100. The full release is among them: prune keeps the others few.
    return api('releases', '.[] | {id, tag: .tag_name, draft, pre: .prerelease} | tojson')


def newest(every, beta):
    """The highest published beta's tag, or the highest full release's."""
    fits = [made['tag'] for made in every if not made['draft'] and key(made['tag'])
            and made['pre'] == beta and ('-' in made['tag']) == beta]
    return max(fits, key=key, default=None)


def cargo_version(text):
    return re.search(r'(?m)^version = "([^"]+)"', text)[1]


def under_way(full):
    """The version main already bears without a release: its signing and its tag come next."""
    [content] = api('contents/Cargo.toml?ref=main', '.content | tojson')
    version = cargo_version(base64.b64decode(content).decode('utf-8'))
    return None if f'v{version}' == full else version


def green(full):
    """Main's newest commit with everything passed, the tests, the packages and the checks of the tools, since the full release."""
    for made in itertools.islice(signed_files.builds(), 10):
        sha = made['sha']
        if not contains('HEAD', sha):
            continue  # Pushed after this run began.
        if not contains(sha, full):
            break
        tools = next(signed_files.runs('developer-tools.yml', 'push', commit=sha, green=False), None)
        try:
            signed_files.built(sha, ended=True)
        except Refused as reason:
            print(reason)
            continue
        if tools and tools['conclusion'] in signed_files.RED:
            print(f'{sha}: Developer workflow checks {tools["id"]} ended with {tools["conclusion"]}')
            continue
        return sha
    return None


def changes(since, commit):
    """What players may notice between two commits, from the commits' subjects."""
    paths = [f':(top,glob){path}' for path in SOURCES] + [f':(top,exclude,glob){path}' for path in NOT_SOURCES]
    subjects = git('log', '--no-merges', '--format=%s', f'{since}..{commit}', '--', *paths).splitlines()
    return [plain(subject) for subject in dict.fromkeys(subjects) if not QUIET.match(subject)]


def plain(subject):
    """A subject without its type, and without a name GitHub would notify."""
    text = re.sub(r'^[a-z]+(\([^)]*\))?!?:\s+', '', subject)
    if text.split(' ')[0].islower():
        text = text[0].upper() + text[1:]
    return re.sub(r'@(?=\w)', '@\u200b', text)


def notes(tag, commit, previous, full, lines):
    more = [f'- … and {len(lines) - MOST} more'] if len(lines) > MOST else []
    run = f'{PAGE}/actions/runs/{os.environ["GITHUB_RUN_ID"]}' if 'GITHUB_RUN_ID' in os.environ else f'{PAGE}/actions/workflows/beta.yml'
    return '\n\n'.join([
        f'This is a beta release for experienced players: the newest features and fixes, with a rough edge now and then. To go back to '
        f'the weekly version, turn off **Beta releases**, uninstall Rubylight, keep your settings and install [{full[1:]}]({PAGE}/releases/tag/{full}) '
        'again. Or stay on this one until the next weekly version is offered to you.',
        f'## Changes since {previous[1:]}',
        '\n'.join([*(f'- {line}' for line in lines[:MOST]), *more]) or '- Nothing in Rubylight itself.',
        f'[Every change since {previous[1:]}]({PAGE}/compare/{previous}...{tag}) · [How it was built]({run}), from {commit[:10]} on main',
    ]) + '\n'


def verify(commit):
    """The commit of main that this one is, or is on top of with nothing but another version and newer workflows of main."""
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise Refused('the commit must be its whole SHA')
    # GitHub also hands out the commits of forks by their SHA, so only the history of main counts.
    if contains('origin/main', commit):
        return commit
    parents = git('log', '-1', '--format=%P', commit).split()
    if len(parents) != 1 or not contains('origin/main', parents[0]):
        raise Refused(f'{commit} is neither on main nor right on top of it')
    since = git('rev-list', f'{parents[0]}..origin/main').splitlines()
    known = git('rev-parse', *(f'{sha}:{WORKFLOWS}' for sha in (parents[0], *since))).splitlines()
    if git('rev-parse', f'{commit}:{WORKFLOWS}') not in known:
        raise Refused(f"{commit} has workflows that main never had since {parents[0]}")
    rest = ('--no-renames', parents[0], commit, '--', ':/', f':(top,exclude){WORKFLOWS}')
    names = git('diff', '--name-only', *rest).splitlines()
    modes = git('diff', '--summary', *rest)
    lines = [line for line in git('diff', '--unified=0', '--no-color', '--no-ext-diff', *rest).splitlines()
             if line.startswith(('+', '-')) and not line.startswith(('+++ ', '--- '))]
    version = {sign: cargo_version(git('show', f'{side}:Cargo.toml')) for sign, side in (('-', parents[0]), ('+', commit))}
    major, minor, patch, _ = key('v' + version['-'])
    found = [VERSION_LINE.fullmatch(line) for line in lines]
    if (modes or not lines or not set(names) <= set(VERSIONED) or not all(line and line[2] == version[line[1]] for line in found)
            or not re.fullmatch(rf'{major}\.{minor}\.{patch + 1}-beta\.\d+', version['+'])):
        raise Refused(f"{commit} changes more than main's version to the next beta's")
    return parents[0]


def version_commit(commit, version):
    """A commit on top of main's that only sets the version, so that the programs, packages and drivers bear it and the
    beta's tag holds exactly what was built. bump.py makes it, as for a full release. Its workflows are main's newest."""
    git('fetch', '--quiet', 'origin', 'main')
    with tempfile.TemporaryDirectory() as folder:
        tree = pathlib.Path(folder) / 'tree'
        git('worktree', 'add', '--quiet', '--detach', str(tree), commit)
        try:
            subprocess.run([sys.executable, str(tree / 'rust/release/bump.py'), version], check=True, cwd=tree, stdout=subprocess.DEVNULL)
            git('add', *VERSIONED, tree=tree)
            git('rm', '-rq', '--cached', WORKFLOWS, tree=tree)
            git('read-tree', f'--prefix={WORKFLOWS}/', f'origin/main:{WORKFLOWS}', tree=tree)
            made = git('commit-tree', git('write-tree', tree=tree), '-p', commit, '-m',
                       f'{ONLY_VERSION.format(version)}, on top of {commit[:10]}')
        finally:
            git('worktree', 'remove', '--force', str(tree))
    if verify(made) != commit:
        raise Refused(f'{made} is not on top of {commit}')
    return made


def plan(file, rehearse):
    def none(why):
        print(f'::notice::no beta today: {why}')
        output(go=False)

    every = releases()
    full, last = newest(every, beta=False), newest(every, beta=True)
    if not full:
        raise Refused('no full release among the newest 100')
    if version := under_way(full):
        return none(f'the release of {version} is under way')
    if not (commit := green(full)):
        return none(f'main has no green commit since {full}')
    previous = last if last and key(last) > key(full) else full
    lines = [] if contains(previous, commit) else changes(previous, commit)
    if not lines and not rehearse:
        return none(f"the host didn't change since {previous}")
    major, minor, patch, _ = key(full)
    base = f'v{major}.{minor}.{patch + 1}'
    taken = [made['tag'] for made in every] + git('tag', '--list', f'{base}-beta.*').splitlines()
    number = max((key(tag)[3] for tag in taken if tag.startswith(f'{base}-beta.') and key(tag)), default=0) + 1
    tag = f'{base}-beta.{number}'
    file.write_text(notes(tag, commit, previous, full, lines), encoding='utf-8', newline='\n')
    print(f'::notice::{tag} from {commit}, {len(lines)} changes since {previous}')
    made = version_commit(commit, tag[1:])
    git('-c', 'credential.helper=!gh auth git-credential', 'push', '--quiet', 'origin', f'{made}:refs/tags/{tag}')
    output(go=True, version=tag[1:], tag=tag, commit=made)


def last_login():
    """How the newest login to the signing account ended, in either repository."""
    found = []
    for repository, workflow in LOGIN_STEPS:
        for run in api(f'actions/workflows/{workflow}/runs', '.workflow_runs[] | .id | tojson', repository)[:20]:
            steps = api(f'actions/runs/{run}/jobs?filter=all',
                        f'.jobs[] | .html_url as $url | .steps[]? | select(.name == "{LOGIN}" and .conclusion != null and .conclusion != "skipped") '
                        '| {at: .completed_at, conclusion, url: $url} | tojson', repository)
            if steps:
                found.append(max(steps, key=lambda step: step['at']))
                break
    return max(found, key=lambda step: step['at'], default=None)


def quiet(minutes=180):
    end = time.monotonic() + minutes * 60
    while True:
        try:
            signed_files.others()
            break
        except Refused as reason:
            if time.monotonic() > end:
                raise
            print(reason, flush=True)
            time.sleep(180)
    login = last_login()
    if login and login['conclusion'] != 'success':
        raise Refused(f'the last login to the signing account ended with {login["conclusion"]} ({login["url"]}). Wrong codes lock it, so none '
                      'is sent before somebody looked at it. A Signing check without keep that ends green clears this')
    if version := under_way(newest(releases(), beta=False)):
        print(f'::notice::the release of {version} began meanwhile: the beta gives way')
        return output(go=False)
    output(go=True)


def start(workflow, values):
    answer = send('POST', f'actions/workflows/{workflow}/dispatches',
                  {'ref': 'main', 'inputs': dict(value.split('=', 1) for value in values), 'return_run_details': True})
    run = (answer or {}).get('workflow_run_id')
    if not run:
        raise Refused(f"GitHub started {workflow} but didn't name its run")
    print(f'::notice::{workflow}: {PAGE}/actions/runs/{run}')
    output(run=run)


def wait(run, minutes):
    end, failures = time.monotonic() + minutes * 60, 0
    while True:
        try:
            [now] = api(f'actions/runs/{run}', '{status, conclusion} | tojson')
            failures = 0
        except (RuntimeError, ValueError, subprocess.SubprocessError):
            # One answer that didn't come must not cost the beta.
            now, failures = {'status': None}, failures + 1
            if failures == 10:
                raise
        if now['status'] == 'completed':
            if now['conclusion'] != 'success':
                raise Refused(f'{PAGE}/actions/runs/{run} ended with {now["conclusion"]}')
            return
        if time.monotonic() > end:
            raise Refused(f'{PAGE}/actions/runs/{run} is still not done after {minutes} minutes')
        time.sleep(30)


def clean(run, tag, minutes=60):
    """Also after a run that was stopped while the files were being signed: they come when the Signing check ends."""
    if not (key(tag) and '-' in tag):
        raise Refused(f'{tag} is no beta')
    made = [made for made in releases() if made['tag'] == tag]
    if any(not one['draft'] for one in made):
        raise Refused(f'{tag} is published, so nothing of it is deleted')
    for one in made:
        send('DELETE', f'releases/{one["id"]}')
    if api(f'git/matching-refs/tags/{tag}', f'.[] | select(.ref == "refs/tags/{tag}") | .ref | tojson'):
        send('DELETE', f'git/refs/tags/{tag}')
        print(f'::notice::deleted the tag {tag} of a beta that was not published')
    end = time.monotonic() + minutes * 60
    while busy := api('actions/workflows/signing-check.yml/runs', '.workflow_runs[] | select(.status != "completed") | .id | tojson'):
        if time.monotonic() > end:
            raise Refused(f'Signing check {busy[0]} is still not done. Signed files named {signed_files.KEPT}{run} must be deleted by hand')
        time.sleep(30)
    for files in signed_files.kept([{'id': run}], green=False) + signed_files.artifacts(run, TAKEN):
        if not files['expired']:
            send('DELETE', f'actions/artifacts/{files["id"]}')
            print(f'::notice::deleted the signed files {files["id"]} of a beta that was not published')


def outdated(every):
    full, last = newest(every, beta=False), newest(every, beta=True)
    for made in every:
        tag = made['tag']
        if made['draft'] or not made['pre']:
            continue
        if key(tag) and '-' in tag and full and key(tag) < key(full):
            yield made
        elif CANDIDATE.fullmatch(tag) and last and contains(last, tag):
            yield made


def stray(every):
    """The tags beta.yml pushed for betas that have no release, not even a draft."""
    for tag in set(git('tag', '--list', 'v*-beta.*').splitlines()) - {made['tag'] for made in every}:
        if key(tag) and git('log', '-1', '--format=%s', tag).startswith(ONLY_VERSION.format(tag[1:])):
            yield {'id': None, 'tag': tag}


def prune(dry_run):
    every = releases()
    for made in [*outdated(every), *stray(every)]:
        if not dry_run:
            if made['id']:
                send('DELETE', f'releases/{made["id"]}')
            send('DELETE', f'git/refs/tags/{made["tag"]}')
        print(f'{"would delete" if dry_run else "deleted"} {made["tag"]}')


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='what', required=True)
    command = commands.add_parser('plan')
    command.add_argument('--notes', type=pathlib.Path, required=True)
    command.add_argument('--rehearse', action='store_true')
    commands.add_parser('verify').add_argument('commit')
    commands.add_parser('quiet')
    command = commands.add_parser('start')
    command.add_argument('workflow')
    command.add_argument('values', nargs='*')
    command = commands.add_parser('wait')
    command.add_argument('run', type=int)
    command.add_argument('--minutes', type=int, default=120)
    command = commands.add_parser('clean')
    command.add_argument('run', type=int)
    command.add_argument('tag')
    commands.add_parser('prune').add_argument('--dry-run', action='store_true')
    args = parser.parse_args(arguments)
    try:
        if args.what == 'plan':
            plan(args.notes, args.rehearse)
        elif args.what == 'verify':
            print(f'{args.commit}: {verify(args.commit)} of main')
        elif args.what == 'quiet':
            quiet()
        elif args.what == 'start':
            start(args.workflow, args.values)
        elif args.what == 'wait':
            wait(args.run, args.minutes)
        elif args.what == 'clean':
            clean(args.run, args.tag)
        else:
            prune(args.dry_run)
    except Refused as reason:
        print(f'::error::{reason}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
