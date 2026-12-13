#!/usr/bin/env python3
"""Show what moving the SDK and CRACKLS repositories to an eLxr build would do.

A dry run: it only reads. It lists, in build order, the manifest changes, tags
and package versions, and what stands in the way. Opening PRs, merging and
tagging are not implemented.

    elxr_bump.py --build 3.1.0_develop_B3393 [--release 3.1.0] [--readiness readiness.json]

Needs GITHUB_TOKEN with read access to the repositories' contents and actions.
"""
import argparse
import base64
import copy
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_version import decide  # noqa: E402
from resolve_sysroot import firmware_identity, resolve_manifest  # noqa: E402

CONFIG = Path(__file__).resolve().parents[1] / 'policies/elxr-bump.json'
TRACKER = 'tools/ci/policies/tracker-latency.json'
TRACKER_RUNS = 5


class Missing(Exception):
    """GitHub has no such file, branch or repository, or the token cannot see it."""


def selection(manifest):
    """The fields that choose the platform, as a person would compare them."""
    sdk = manifest.get('sdk') if isinstance(manifest.get('sdk'), dict) else {}
    return {'elxr_version': manifest.get('elxr_version'), 'sdk.sysroot-version': sdk.get('sysroot-version')}


def moved(manifest, build, release):
    """The manifest after the bump, without the pins to other repositories."""
    result = copy.deepcopy(manifest)
    result['elxr_version'] = build
    if release:
        result.setdefault('sdk', {})['sysroot-version'] = release
    elif isinstance(result.get('sdk'), dict):
        result['sdk'].pop('sysroot-version', None)
        if not result['sdk']:
            del result['sdk']
    return result


def tag_for(repository, manifest, kind, number):
    """(tag, package version) the bump would create, by the shared version rule."""
    if repository == 'sdk':
        version = manifest.get('sdk-version')
        if not version:
            raise ValueError('its manifest has no sdk-version')
        if kind == 'pre-release':
            raise ValueError('the tag for a pre-release SDK is not decided yet')
        return (f'v{version}' if kind == 'official' else f'v{version}_weekly_B{number}'), None
    version = manifest.get('package-version')
    tag = f'v{version}' if kind == 'official' else f'v{version}_B{number}'
    return tag, decide(manifest, tag)['package_version']


def dependencies(manifest, repositories, names):
    """Repositories this manifest takes a build from."""
    found = {names.get(key, key) for key, value in manifest.items()
             if isinstance(value, dict) and ('policy' in value or 'ref' in value or 'branch' in value)}
    return sorted(found & set(repositories))


def order_problems(manifests, waves, names):
    """Dependencies that the configured build order would not have built yet."""
    wave = {repository: number for number, group in enumerate(waves) for repository in group}
    return [f'{repository} needs {needed}, which the build order does not build before it'
            for repository, manifest in manifests.items()
            for needed in dependencies(manifest, wave, names) if wave[needed] >= wave[repository]]


def stale_tracker_types(policy, build):
    """DevKit types whose Tracker speed numbers come from another build."""
    return sorted(name for name, entry in policy['provenance'].items() if entry.get('elxr_version') != build)


def ci_state(runs):
    """'passed', 'running', 'failed' or 'none' for the newest run of each workflow."""
    newest = {}
    for run in sorted(runs, key=lambda run: run['id']):
        newest[run['workflow_id']] = run
    if any(run['status'] != 'completed' for run in newest.values()):
        return 'running'
    results = {run['conclusion'] for run in newest.values()} - {'skipped', 'neutral'}
    return 'none' if not results else 'passed' if results == {'success'} else 'failed'


def plan(build, release, config, get, owner='sima-neat', base=None, readiness=None, resolver=resolve_manifest):
    platform, channel, number = firmware_identity(build)
    if release and channel != 'master':
        raise ValueError('an official release needs a master build')
    kind = 'official' if release else 'pre-release' if channel == 'master' else 'daily'
    base = base or f'{platform}-prep'
    branch = f'elxr-bump/{build}'
    wanted = {'elxr_version': build, 'platform-version': platform}
    if release:
        wanted['sdk'] = {'sysroot-version': release}
    # Stops here when the build is not on its mirror.
    receipt = resolver(wanted)
    blockers, people, notes = [], [], []

    def file(repository, path):
        answer = get(f'/repos/{owner}/{repository}/contents/{path}?ref={quote(base, safe="")}')
        return json.loads(base64.b64decode(answer['content']))

    manifests, repositories = {}, {}
    for repository in (name for group in config['waves'] for name in group):
        try:
            manifests[repository] = file(repository, 'deps/manifest.json')
        except Missing:
            blockers.append(f'{repository}: cannot read deps/manifest.json on {base}')
    blockers += order_problems(manifests, config['waves'], config['dependency_names'])

    tags = {}
    for repository, manifest in manifests.items():
        root = f'/repos/{owner}/{repository}'
        entry = repositories[repository] = {'changes': [], 'tag': None, 'package_version': None}
        current, after = selection(manifest), moved(manifest, build, release)
        if manifest.get('platform-version') != platform:
            blockers.append(f'{repository}: {base} is on platform {manifest.get("platform-version")}, not {platform}')
        for field, value in selection(after).items():
            if value != current[field]:
                entry['changes'].append({'field': field, 'from': current[field], 'to': value})
        entry['on_build'] = not entry['changes']
        try:
            tag, entry['package_version'] = tag_for(repository, after, kind, number)
            tags[repository] = entry['tag'] = tag
            existing = {ref['ref'] for ref in get(f'{root}/git/matching-refs/tags/{quote(tag, safe="")}')}
            entry['tagged'] = f'refs/tags/{tag}' in existing
            if entry['tagged'] and not entry['on_build']:
                blockers.append(f'{repository}: tag {tag} already exists, but {base} is not on this build')
        except ValueError as error:
            blockers.append(f'{repository}: {error}')
        for name, fields in config['pins'].get(repository, {}).items():
            source = config['dependency_names'].get(name, name)
            # The commit is known only once the pinned repository has been tagged.
            values = {'ref': tags.get(source), 'spec': f'commit of {tags.get(source)}'}
            pinned = manifest.get(name) if isinstance(manifest.get(name), dict) else {}
            if values['ref'] and pinned.get('ref') != values['ref']:
                entry['changes'] += [{'field': f'{name}.{field}', 'from': pinned.get(field), 'to': values[field]}
                                     for field in fields]
        head = get(f'{root}/commits/{quote(base, safe="")}')['sha']
        # Only the branch's own pushes: a manual or tag run on this commit says nothing about the branch.
        runs = get(f'{root}/actions/runs?head_sha={head}&branch={quote(base, safe="")}&event=push&per_page=100')
        entry['ci'] = ci_state(runs['workflow_runs'])
        if entry['ci'] == 'failed':
            blockers.append(f'{repository}: CI on {base} is failing before the bump')
        elif entry['ci'] != 'passed':
            notes.append(f'{repository}: CI on {base} is {"still running" if entry["ci"] == "running" else "missing"}')
        open_branch = {ref['ref'] for ref in get(f'{root}/git/matching-refs/heads/{quote(branch, safe="/")}')}
        if f'refs/heads/{branch}' in open_branch:
            notes.append(f'{repository}: branch {branch} already exists')

    builds = {manifest.get('elxr_version') for manifest in manifests.values()}
    if len(builds) > 1:
        notes.append(f'{base} is mixed: ' + ', '.join(
            f'{repository} on {manifest.get("elxr_version")}' for repository, manifest in manifests.items()))
    for old in builds - {None, build}:
        old_platform, old_channel, old_number = firmware_identity(old)
        if (old_platform, old_channel) == (platform, channel) and int(old_number) > int(number):
            blockers.append(f'{build} is older than {old}, which {base} already uses')

    if 'kernels' in manifests:
        try:
            stale = stale_tracker_types(file('kernels', TRACKER), build)
            if stale:
                people.append(f'Measure Tracker speed on this build: {TRACKER_RUNS} runs on each of '
                              f'{", ".join(stale)}. A kernels maintainer approves the numbers')
        except Missing:
            blockers.append(f'kernels: cannot read {TRACKER} on {base}')
    if readiness is None:
        blockers.append('Device readiness is unknown: the check did not finish')
    elif readiness['elxr_version'] != build:
        raise ValueError(f'the readiness report is for {readiness["elxr_version"]}, not {build}')
    elif not readiness['ready']:
        missing = [row['name'] for row in readiness['devkits'] if not row['ready']]
        if readiness['group_problem']:
            blockers.append(readiness['group_problem'])
        if missing:
            people.append(f'Update DevKits to {readiness["devkit_firmware"]}: {", ".join(missing)}')
        if not readiness['pcie']['ready']:
            people.append(f'Get the PCIe host and card ready: {readiness["pcie"]["detail"]}')

    done = bool(repositories) and len(repositories) == sum(map(len, config['waves'])) and all(
        entry['on_build'] and entry.get('tagged') and not entry['changes'] for entry in repositories.values())
    return {'elxr_version': build, 'kind': kind, 'base': base, 'branch': branch,
            'sysroot_version': receipt['sysroot_version'], 'apt_channel': receipt['channel'],
            'waves': config['waves'], 'repositories': repositories, 'done': done,
            'blockers': blockers, 'people': people, 'notes': notes,
            'status': 'done' if done else 'blocked' if blockers else 'waiting' if people else 'ready'}


def markdown(result):
    title = {'done': 'nothing to do', 'blocked': '❌ cannot start', 'waiting': '⏳ waiting for people',
             'ready': '✅ can start'}[result['status']]
    lines = [f'## eLxr bump dry run for {result["elxr_version"]}: {title}', '',
             'Nothing was changed.', '',
             f'- Build kind: {result["kind"]}, apt channel `{result["apt_channel"]}`',
             f'- Sysroot: `{result["sysroot_version"]}`',
             f'- PRs: from `{result["branch"]}` into `{result["base"]}`', '']
    for heading, key in (('In the way', 'blockers'), ('For people to do', 'people'), ('Worth knowing', 'notes')):
        if result[key]:
            lines += [f'### {heading}', '', *(f'- {text}' for text in result[key]), '']
    lines += ['### Steps, in order', '', '| Wave | Repository | Change in `deps/manifest.json` | Tag | Package version | CI now |',
              '|---|---|---|---|---|---|']
    for number, group in enumerate(result['waves'], 1):
        for repository in group:
            entry = result['repositories'].get(repository)
            if entry is None:
                lines.append(f'| {number} | {repository} | unknown | unknown | unknown | unknown |')
                continue
            changes = '<br>'.join(
                f'`{change["field"]}`: {change["from"] or "none"} → {change["to"] or "removed"}'
                for change in entry['changes']) or 'none'
            tag = f'`{entry["tag"]}`{" (exists)" if entry.get("tagged") else ""}' if entry['tag'] else 'not decided'
            lines.append(f'| {number} | {repository} | {changes} | {tag} | '
                         f'{entry["package_version"] or "n/a"} | {entry["ci"]} |')
    lines += ['', '### Not checked here', '',
              '- Whether the tests pass on this build. Only the real bump shows that.',
              '- Which PCIe host driver this build needs. Nothing records it.',
              '- Newer sima-cli and insight versions. The SDK keeps its current pins.']
    return '\n'.join(lines) + '\n'


def github(token, api):
    def get(path):
        request = Request(api + path, headers={
            'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28'})
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 404:
                raise Missing(path) from None
            raise ValueError(f'GitHub API {path.partition("?")[0]} returned HTTP {error.code}') from None
    return get


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--build', required=True, help='for example 3.1.0_develop_B3393')
    parser.add_argument('--release', default='', help='official release, for example 3.1.0; needs a master build')
    parser.add_argument('--base', default='', help='branch to bump (default: <platform>-prep)')
    parser.add_argument('--readiness', type=Path, help='readiness.json of the Device readiness workflow')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN', '')
    if not token:
        raise ValueError('GITHUB_TOKEN needs read access to the repositories')
    readiness = json.loads(args.readiness.read_text()) if args.readiness and args.readiness.is_file() else None
    result = plan(args.build.strip(), args.release.strip() or None, json.loads(CONFIG.read_text()),
                  github(token, os.environ.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')),
                  base=args.base.strip() or None, readiness=readiness)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(markdown(result), end='')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, Missing) as error:
        print(f'eLxr bump dry run failed: {error}', file=sys.stderr)
        sys.exit(1)
