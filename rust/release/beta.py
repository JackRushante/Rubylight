"""The daily beta, vX.Y.Z-beta.N: what beta.yml decides, starts and clears away. README.md in this folder explains it.

  python rust/release/beta.py plan --notes <file> [--rehearse]
  python rust/release/beta.py verify <commit>
  python rust/release/beta.py ready <tag> <commit>
  python rust/release/beta.py quiet <tag> <commit>
  python rust/release/beta.py start <workflow.yml> [name=value ...]
  python rust/release/beta.py wait <run> [--minutes 120]
  python rust/release/beta.py clean <run of beta.yml> <tag>
  python rust/release/beta.py prune [--dry-run]

plan     takes main's newest green commit and decides whether there is a beta today. If so it writes the
         release text, makes the version commit and pushes it as the beta's tag. There is none while a release is under way or when the host didn't change.
         --rehearse plans one even without changes.
verify   ends with 0 only for a commit on main, or one on top of main that changes nothing but the version and takes
         its workflows from a newer commit of main.
ready    ends with 0 only while the beta's tag points at its commit and no full release is as new. Also asked right
         before the login (signing-check.yml) and before it is published.
quiet    asks what ready does, for someone may run failed jobs again after `clean`. Then it waits until no run that may log in to the signing account is going. Then it refuses after a failed login that
         nobody cleared (client/scripts/signing_logins.py), and writes go=false if a release began meanwhile.
start    starts a workflow on main and writes its run. `wait` ends with 0 only if that run ends green.
clean    deletes the tag, the draft and the kept signed files of a beta that wasn't published.
prune    deletes the betas older than the newest full release, and the unsigned release candidates that a published beta
         contains: a host reads only the newest 30 releases, and the weekly version has to stay among them. Also what a
         beta left that stopped before `clean` could: its tag, its draft and its kept signed files.

X.Y.Z is the patch after the released version, so 8.3.0 < 8.3.1-beta.1 < 8.3.1-beta.2 < 8.3.1. The version commit is on
top of main's commit, outside any branch: its only ref is the beta's tag. GitHub never lets a workflow's token tag a
commit whose workflows differ from those at main's head, and main moves on while a beta is made. So the commit takes
main's newest workflows, which are also the ones that build it, and is tagged before anything is built or signed.
"""
import argparse, base64, itertools, json, math, os, pathlib, re, subprocess, sys, tempfile, time
import fragments, signed_files
sys.path.append(str(pathlib.Path(__file__).resolve().parents[2] / 'client/scripts'))
import signing_logins
from signed_files import Refused, api

ROOT = pathlib.Path(__file__).resolve().parents[2]
REPOSITORY = os.environ.get('GITHUB_REPOSITORY', 'RamazanKara/Rubylight')
PAGE = f'https://github.com/{REPOSITORY}'
TAG = re.compile(r'v(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?')
CANDIDATE = re.compile(r'v\d+\.\d+\.\d+-rc\.\d+')
# The files that carry the workspace version.
VERSIONED = ('Cargo.toml', 'Cargo.lock', 'rust/web/package.json', 'rust/web/package-lock.json')
# What the host is made of: rust-windows.yml's paths and the Mac app, less what only tests or releases it.
SOURCES = ('rust/**', 'client/protocol/**', 'packaging/linux/**', 'packaging/debian/**', 'packaging/macos/**',
           'packaging/dkms/**', 'kernel/rubylight-vdisplay/**',
           'client/app/src/main/jni/pyrowave-renderer/prebuilt/include/**', 'Cargo.*', 'rust-toolchain.toml', '.cargo/**',
           'third-party/**')
NOT_SOURCES = ('rust/**/*.md', 'rust/release/**', 'rust/tests/**', 'client/protocol/**/*.md', 'client/protocol/build-android.sh',
               'client/protocol/desktop/**', 'client/protocol/desktop-config/**', 'client/protocol/desktop-media/**',
               'client/protocol/desktop-ui/**', 'client/protocol/android/**', 'client/protocol/cli/**', 'client/protocol/ffi/**',
               'client/protocol/vendor/sdl3-src/**', 'client/protocol/vendor/rav1d/**', 'client/protocol/vendor/egui_glow/**')
TAKEN = 'rubylight-signed'  # beta.yml's own copy, once it has taken them.
ONLY_VERSION = 'Rubylight {}: only the version'
WORKFLOWS = '.github/workflows'
BOT = {'NAME': 'github-actions[bot]', 'EMAIL': '41898282+github-actions[bot]@users.noreply.github.com'}


def git(*arguments, tree=None, ok=(0,)):
    who = {f'GIT_{role}_{what}': value for role in ('AUTHOR', 'COMMITTER') for what, value in BOT.items()}
    done = subprocess.run(['git', *arguments], cwd=tree or ROOT, env=os.environ | who, capture_output=True, text=True, encoding='utf-8')
    if done.returncode not in ok:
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
    return api('releases', '.[] | {id, tag: .tag_name, draft, pre: .prerelease, bot: (.author.login == "github-actions[bot]")} | tojson')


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
        # None at all is a commit that touches nothing they check. One that was cancelled or isn't done says nothing.
        if tools and tools['conclusion'] != 'success':
            print(f'{sha}: Developer workflow checks {tools["id"]} ended with {tools["conclusion"] or "no result yet"}')
            continue
        return sha
    return None


def changes(since, commit):
    """What players may notice between two commits, from the commits' subjects."""
    paths = [f':(top,glob){path}' for path in SOURCES] + [f':(top,exclude,glob){path}' for path in NOT_SOURCES]
    subjects = git('log', '--no-merges', '--format=%s', f'{since}..{commit}', '--', *paths).splitlines()
    return [plain(subject) for subject in dict.fromkeys(subjects)]


def plain(subject):
    """A subject without its type, and without a name GitHub would notify."""
    text = re.sub(r'^[a-z]+(\([^)]*\))?!?:\s+', '', subject)
    if text.split(' ')[0].islower():
        text = text[0].upper() + text[1:]
    return re.sub(r'@(?=\w)', '@\u200b', text)


def fragments_at(commit):
    """The release-note fragments a commit holds, and their blobs."""
    lines = git('ls-tree', commit, '--', f'{fragments.NOTES_D}/').splitlines()
    return {line.split('\t')[1]: line.split()[2] for line in lines if line.endswith('.md') and not line.lower().endswith('/readme.md')}


def news(previous, commit):
    """What the fragments say to players: the headline if it is new, [(topic, bullet)] that are new since the previous
    beta or full release, and those that an earlier beta had already. A full release empties the folder."""
    before, now = fragments_at(previous), fragments_at(commit)
    headline, new, known = '', [], []
    for path, blob in sorted(now.items()):
        text = git('show', blob)
        fresh = before.get(path) != blob
        if path.endswith(f'/{fragments.HEADLINE}'):
            headline = re.sub(r'(?s)<!--.*?-->', '', text).strip() if fresh else ''
            continue
        topic, lines = fragments.parse(text, path)
        bullets = re.split(r'\n(?=- )', '\n'.join(lines))
        (new if fresh else known).extend((topic, bullet) for bullet in bullets)
    return headline, new, known


def grouped(bullets, level):
    """The bullets under their topics, those without one last. The topic with the most to tell comes first."""
    topics = {}
    for topic, bullet in bullets:
        topics.setdefault(topic, []).append(bullet)
    order = sorted(topics, key=lambda topic: (not topic, -len(topics[topic])))
    return '\n\n'.join(f'{level} {topic or "And more"}\n\n' * (len(topics) > 1 or bool(topic)) + '\n'.join(topics[topic]) for topic in order)


def thanked(bullets):
    """The bullets without their thanks, and the thanks, each with what it is for."""
    rest, thanks = [], []
    for topic, bullet in bullets:
        if found := re.fullmatch(r'(?s)(- (\*\*.+?\*\*)?.*?)\s(Thanks to .*)', bullet):
            bullet = found[1]
            thanks.append(f'- {found[2] + " " if found[2] else ""}{found[3]}')
        rest.append((topic, bullet))
    return rest, thanks


def notes(tag, commit, previous, full, lines, told=('', [], [])):
    run = f'{PAGE}/actions/runs/{os.environ["GITHUB_RUN_ID"]}' if 'GITHUB_RUN_ID' in os.environ else f'{PAGE}/actions/workflows/beta.yml'
    version, files = tag[1:], f'{PAGE}/releases/download/{tag}'
    headline, new, known = told
    new, thanks = thanked(new)
    subjects = '\n'.join(f'- {line}' for line in lines) or '- Nothing in Rubylight itself.'
    folded = '<details><summary>{}</summary>\n\n{}\n\n</details>'.format
    return '\n\n'.join(part for part in [
        headline or '**The newest Rubylight, before everyone else gets it.**',
        f'**[Download for Windows]({files}/rubylight-setup-{version}.exe)** · [Portable ZIP]({files}/rubylight-{version}-windows-x64.zip) · '
        f'[Debian and Ubuntu]({files}/rubylight-{version}-linux-x86_64.deb) · [Fedora and openSUSE]({files}/rubylight-{version}-linux-x86_64.rpm) · '
        f'[Arch Linux]({files}/rubylight-{version}-linux-x86_64.pkg.tar.zst) · [Mac]({files}/rubylight-{version}-macos-arm64.dmg) (follows a little later)',
        '**Already on Rubylight?** Turn on **Settings → This PC → Updates → Beta releases**, and it offers you the newest beta.',
        '### Thank you!\n\n' + '\n'.join(thanks) if thanks else '',
        f'### New since {previous[1:]}',
        grouped(new, '####') or subjects,
        folded(f'Already in the betas since {full[1:]}', grouped(known, '####')) if known else '',
        folded('Every change, one by one', subjects) if new else '',
        '### Good to know',
        f'This is a beta release for experienced players: the newest features and fixes, with a rough edge now and then. To go back to '
        f'the weekly version, turn off **Beta releases**, uninstall Rubylight, keep your settings and install [{full[1:]}]({PAGE}/releases/tag/{full}) '
        'again. Or stay on this one until the next weekly version is offered to you.',
        f'[Every change since {previous[1:]}]({PAGE}/compare/{previous}...{tag}) · [How it was built]({run}), from {commit[:10]} on main',
    ] if part) + '\n'


def version_tree(commit, version, workflows):
    """The tree of main's commit with this version, set by the commit's own bump.py, and these workflows."""
    with tempfile.TemporaryDirectory() as folder:
        tree = pathlib.Path(folder) / 'tree'
        git('worktree', 'add', '--quiet', '--detach', str(tree), commit)
        try:
            subprocess.run([sys.executable, str(tree / 'rust/release/bump.py'), version], check=True, cwd=tree, stdout=subprocess.DEVNULL)
            git('add', *VERSIONED, tree=tree)
            git('rm', '-rq', '--cached', WORKFLOWS, tree=tree)
            git('read-tree', f'--prefix={WORKFLOWS}/', workflows, tree=tree)
            return git('write-tree', tree=tree)
        finally:
            git('worktree', 'remove', '--force', str(tree))


def version_commit(commit, version):
    """A commit on top of main's that only sets the version, so that the programs, packages and drivers bear it and the
    beta's tag holds exactly what was built. Its workflows are main's newest."""
    git('fetch', '--quiet', 'origin', 'main')
    return git('commit-tree', version_tree(commit, version, f'origin/main:{WORKFLOWS}'), '-p', commit, '-m',
               f'{ONLY_VERSION.format(version)}, on top of {commit[:10]}')


def verify(commit):
    """The commit of main that this one is, or is on top of as version_commit makes it."""
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise Refused('the commit must be its whole SHA')
    # GitHub also hands out the commits of forks by their SHA, so only the history of main counts.
    if contains('origin/main', commit):
        return commit
    parents = git('log', '-1', '--format=%P', commit).split()
    if len(parents) != 1 or not contains('origin/main', parents[0]):
        raise Refused(f'{commit} is neither on main nor right on top of it')
    since = git('rev-list', f'{parents[0]}..origin/main').splitlines()
    workflows = git('rev-parse', f'{commit}:{WORKFLOWS}')
    if workflows not in git('rev-parse', *(f'{sha}:{WORKFLOWS}' for sha in (parents[0], *since))).splitlines():
        raise Refused(f'{commit} has workflows that main never had since {parents[0]}')
    major, minor, patch, _ = key('v' + cargo_version(git('show', f'{parents[0]}:Cargo.toml')))
    version = cargo_version(git('show', f'{commit}:Cargo.toml'))
    if (not re.fullmatch(rf'{major}\.{minor}\.{patch + 1}-beta\.\d+', version)
            or git('rev-parse', f'{commit}^{{tree}}') != version_tree(parents[0], version, workflows)):
        raise Refused(f"{commit} is not main's {parents[0]} with nothing but the next beta's version")
    return parents[0]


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
    # The jobs after the login run the beta's own commit's scripts.
    if not git('grep', '-l', '^def ready(', commit, '--', 'rust/release', ok=(0, 1)):
        return none(f'{commit} is older than the daily beta itself')
    previous = last if last and key(last) > key(full) else full
    lines = [] if contains(previous, commit) else changes(previous, commit)
    if not lines and not rehearse:
        return none(f"the host didn't change since {previous}")
    if why := signing_logins.refusal():
        raise Refused(why)
    major, minor, patch, _ = key(full)
    base = f'v{major}.{minor}.{patch + 1}'
    taken = [made['tag'] for made in every] + git('tag', '--list', f'{base}-beta.*').splitlines()
    number = max((key(tag)[3] for tag in taken if tag.startswith(f'{base}-beta.') and key(tag)), default=0) + 1
    tag = f'{base}-beta.{number}'
    file.write_text(notes(tag, commit, previous, full, lines, news(previous, commit)), encoding='utf-8', newline='\n')
    print(f'::notice::{tag} from {commit}, {len(lines)} changes since {previous}')
    made = version_commit(commit, tag[1:])
    git('-c', 'credential.helper=!gh auth git-credential', 'push', '--quiet', 'origin', f'{made}:refs/tags/{tag}')
    output(go=True, version=tag[1:], tag=tag, commit=made)


def tagged(tag):
    """What a tag points at, in a list that is empty without the tag."""
    return api(f'git/matching-refs/tags/{tag}', f'.[] | select(.ref == "refs/tags/{tag}") | .object.sha | tojson')


def ready(tag, commit):
    if (at := tagged(tag)) != [commit]:
        raise Refused(f'the tag {tag} is {f"at {at[0]}" if at else "gone"}, not at {commit}: start a new beta instead of running this one again')
    full = newest(releases(), beta=False)
    if not full or key(tag) <= key(full):
        raise Refused(f'{tag} is not newer than the full release {full}')


def quiet(tag, commit, minutes=180):
    ready(tag, commit)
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
    if why := signing_logins.refusal():
        raise Refused(why)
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
    if tagged(tag):
        send('DELETE', f'git/refs/tags/{tag}')
        print(f'::notice::deleted the tag {tag} of a beta that was not published')
    end = time.monotonic() + minutes * 60
    while busy := api('actions/workflows/signing-check.yml/runs', '.workflow_runs[] | select(.status != "completed") | .id | tojson'):
        if time.monotonic() > end:
            raise Refused(f'Signing check {busy[0]} is still not done. Signed files named {signed_files.KEPT}{run} must be deleted by hand')
        time.sleep(30)
    forget([{'id': run}])


def forget(betas, dry_run=False):
    """Deletes the signed files kept of these runs of beta.yml. A published beta's are in its release."""
    for files in signed_files.kept(betas, green=False) + [files for made in betas for files in signed_files.artifacts(made['id'], TAKEN)]:
        if not files['expired']:
            if not dry_run:
                send('DELETE', f'actions/artifacts/{files["id"]}')
            print(f'{"would delete" if dry_run else "deleted"} the signed files {files["id"]}, kept by run {files["run"]}')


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


def left(every, tags):
    """What beta.yml's token made for betas that were never published: drafts, and tags without even a draft."""
    betas = {tag for tag in tags if key(tag) and '-' in tag}
    ours = {tag for tag in betas if git('log', '-1', '--format=%s', tag).startswith(ONLY_VERSION.format(tag[1:]))}
    for made in every:
        if made['draft'] and made['bot'] and key(made['tag']) and '-' in made['tag'] and made['tag'] not in betas - ours:
            yield made
    for tag in ours - {made['tag'] for made in every}:
        yield {'id': None, 'tag': tag}


def prune(dry_run):
    """Only beta.yml runs this, one run at a time, so no other beta is under way."""
    every, tags = releases(), set(git('tag', '--list').splitlines())
    for made in [*outdated(every), *left(every, tags)]:
        if not dry_run:
            if made['id']:
                send('DELETE', f'releases/{made["id"]}')
            if made['tag'] in tags:
                send('DELETE', f'git/refs/tags/{made["tag"]}')
        tags.discard(made['tag'])
        print(f'{"would delete" if dry_run else "deleted"} {made["tag"]}')
    # Kept files expire after seven days, and there is one run a day.
    runs = api(f'actions/workflows/{signed_files.BETA}/runs', '.workflow_runs[] | select(.status == "completed") | {id} | tojson')
    forget(runs[:15], dry_run)


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='what', required=True)
    command = commands.add_parser('plan')
    command.add_argument('--notes', type=pathlib.Path, required=True)
    command.add_argument('--rehearse', action='store_true')
    commands.add_parser('verify').add_argument('commit')
    for name in ('ready', 'quiet'):
        command = commands.add_parser(name)
        command.add_argument('tag')
        command.add_argument('commit')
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
        elif args.what == 'ready':
            ready(args.tag, args.commit)
        elif args.what == 'quiet':
            quiet(args.tag, args.commit)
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
