#!/usr/bin/env python3
"""Report whether CI hardware is on an eLxr build. Reads only; never changes a device.

    device_readiness.py inventory --elxr-version V --output inventory.json
    device_readiness.py report --inventory inventory.json [--pcie pcie.json] --output readiness.json

`inventory` reads the GitHub runner inventory, so it needs RUNNER_DISCOVERY_TOKEN.
`report` judges it together with the PCIe probe, prints Markdown and writes JSON.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from resolve_modalix_runner import COMPATIBILITY_POLICY, collect, compatibility_target  # noqa: E402

CONFIG = Path(__file__).resolve().parents[1] / 'policies/device-readiness.json'
IMAGE_INDEX = 'https://artifacts.neat.sima.ai/daily-platform-images/index-v2.json'
BUILD = re.compile(r'(\d+\.\d+\.\d+)_(master|develop)_B([1-9]\d*)')


def labels_of(runner):
    return {label['name'].casefold() for label in runner['labels']}


def firmware_of(runner):
    """The build label on a runner; None when absent or ambiguous."""
    builds = [label['name'] for label in runner['labels'] if BUILD.fullmatch(label['name'])]
    return builds[0] if len(builds) == 1 else None


def image_name(firmware, index):
    """The published image to flash for a firmware, or None when none is listed.

    Image names add how a build was made (`3.1.0_daily_develop_B3393`), so they
    are looked up, not spelled out from the firmware.
    """
    platform, channel, number = BUILD.fullmatch(firmware).groups()
    pattern = re.compile(rf'{re.escape(platform)}_(?:[a-z-]+_)?{channel}_B{number}')
    names = [build['name'] for build in index['builds'] if pattern.fullmatch(build['name'])]
    return names[0] if len(names) == 1 else None


def group_problem(group, name, repositories, get, base):
    """Why a job of one of these repositories could not be scheduled on this group, or None."""
    if group is None:
        return f'Runner group {name} does not exist'
    if not group.get('allows_public_repositories', False):
        return f'Runner group {name} does not allow public repositories'
    if group['visibility'] == 'selected':
        allowed = {repo['full_name'].casefold() for repo in
                   collect(get, f'{base}/{group["id"]}/repositories', 'repositories')}
        missing = [repo for repo in repositories if repo.casefold() not in allowed]
        if missing:
            return f'Runner group {name} is not open to: {", ".join(missing)}'
    return None


def inventory(version, config, get, repository, load_index):
    """What GitHub knows about the hardware; `repository` is the one that runs the PCIe probe."""
    match = BUILD.fullmatch(version)
    if not match:
        raise ValueError(f'Invalid eLxr version {version!r}; expected for example 3.1.0_develop_B3393')
    platform = match[1]
    firmware = compatibility_target(version, COMPATIBILITY_POLICY)
    result = {'elxr_version': version, 'platform_version': platform, 'devkit_firmware': firmware,
              'image': None, 'image_error': None}
    try:
        result['image'] = image_name(firmware, load_index())
    except (OSError, ValueError, KeyError, TypeError) as error:
        result['image_error'] = f'Could not read the image list: {error}'

    owner = repository.split('/')[0]
    base = f'/orgs/{quote(owner, safe="")}/actions/runner-groups'
    groups = {group['name']: group for group in collect(get, base, 'runner_groups')}

    def runners(group):
        return [] if group is None else [
            {'name': runner['name'], 'online': runner['status'] == 'online', 'busy': bool(runner.get('busy')),
             'firmware': firmware_of(runner), 'labels': sorted(labels_of(runner))}
            for runner in collect(get, f'{base}/{group["id"]}/runners', 'runners')]

    name = config['runner_group_prefix'] + platform
    result['devkit_group'] = name
    users = sorted({f'{owner}/{repo}' for need in config['devkits'] for repo in need['used_by']})
    result['group_problem'] = group_problem(groups.get(name), name, users, get, base)
    result['devkits'] = runners(groups.get(name))

    pcie = config['pcie']
    wanted = [*pcie['labels'], platform + pcie['platform_label_suffix']]
    result['pcie_labels'] = wanted
    group = groups.get(pcie['runner_group'])
    # A host this repository cannot use must not be offered to the probe job: it would wait for a day.
    users = [*(f'{owner}/{repo}' for repo in pcie['used_by']), repository]
    result['pcie_group_problem'] = group_problem(group, pcie['runner_group'], users, get, base)
    result['pcie_hosts'] = [] if result['pcie_group_problem'] else [
        runner['name'] for runner in runners(group)
        if runner['online'] and {label.casefold() for label in wanted} <= set(runner['labels'])]
    return result


def judge_pcie(data, probe, expected_driver=None):
    """(ready, what was found) for the PCIe host and card."""
    if data['pcie_group_problem']:
        return False, data['pcie_group_problem']
    if not data['pcie_hosts']:
        return False, f'No online host has the label {data["pcie_labels"][-1]}'
    if probe is None:
        return False, 'The check on the PCIe host did not finish'
    if probe.get('card_error') or not probe.get('card_build'):
        return False, probe.get('card_error') or 'The card did not report its build'
    if probe['card_build'] != data['devkit_firmware']:
        return False, f'The card is on {probe["card_build"]}'
    if not probe.get('device_present'):
        return False, 'The card is on the right build, but the host has no PCIe device for it'
    driver = probe.get('driver') or {}
    loaded, installed = driver.get('srcversion'), driver.get('installed_srcversion')
    if loaded and installed and loaded != installed:
        return False, 'The driver installed on the host is not the one it is running; reload it or restart the host'
    known = [value for value in (driver.get('version'), loaded) if value]
    if expected_driver and expected_driver not in known:
        return False, f'The host needs driver {expected_driver}; it runs {" / ".join(known) or "an unknown one"}'
    return True, f'The card is on {probe["card_build"]}'


def report(data, config, probe=None, expected_driver=None):
    firmware = data['devkit_firmware']
    rows = []
    for need in config['devkits']:
        required = {label.casefold() for label in need['labels']}
        matching = [runner for runner in data['devkits'] if required <= set(runner['labels'])]
        online = [runner for runner in matching if runner['online']]
        ready = [runner['name'] for runner in online if runner['firmware'] == firmware]
        rows.append({
            'name': need['name'], 'used_by': need['used_by'], 'minimum': need['minimum'],
            'on_build': ready, 'ready': len(ready) >= need['minimum'],
            'on_other_builds': {runner['name']: runner['firmware'] for runner in online
                                if runner['firmware'] != firmware},
            'offline': [runner['name'] for runner in matching if not runner['online']]})
    pcie_ready, pcie_detail = judge_pcie(data, probe, expected_driver)
    return {
        **{key: data[key] for key in ('elxr_version', 'platform_version', 'devkit_firmware', 'image',
                                      'image_error', 'devkit_group', 'group_problem')},
        'ready': data['group_problem'] is None and all(row['ready'] for row in rows) and pcie_ready,
        'devkits': rows,
        'pcie': {'ready': pcie_ready, 'detail': pcie_detail, 'used_by': config['pcie']['used_by'],
                 'hosts': data['pcie_hosts'], 'probe': probe, 'expected_driver': expected_driver}}


def markdown(result):
    def names(values):
        return ', '.join(f'`{value}`' for value in values) or 'none'

    def mark(ready):
        return '✅ ready' if ready else '❌ not ready'

    lines = [f'## Device readiness for {result["elxr_version"]}: {mark(result["ready"])}', '']
    if result['devkit_firmware'] != result['elxr_version']:
        lines += [f'Devices need `{result["devkit_firmware"]}`, the DevKit build that goes with this SDK build.', '']
    lines += [f'Image to flash: `{result["image"]}`' if result['image'] else
              (result['image_error'] or f'No published image was found for `{result["devkit_firmware"]}`.'), '']
    if result['group_problem']:
        lines += [f'❌ {result["group_problem"]}.', '']
    lines += ['| Hardware | Used by | Needed | Online on this build | Online on another build | Offline | Status |',
              '|---|---|---|---|---|---|---|']
    for row in result['devkits']:
        others = ', '.join(f'`{name}` ({build or "unknown build"})'
                           for name, build in row['on_other_builds'].items()) or 'none'
        lines.append(f'| {row["name"]} | {", ".join(row["used_by"])} | {row["minimum"]} | {names(row["on_build"])} | '
                     f'{others} | {names(row["offline"])} | {mark(row["ready"])} |')
    pcie = result['pcie']
    lines += ['', f'### PCIe host and card: {mark(pcie["ready"])}', '',
              f'- Used by: {", ".join(pcie["used_by"])}', f'- Host: {names(pcie["hosts"])}', f'- {pcie["detail"]}']
    if pcie['probe']:
        driver = pcie['probe'].get('driver')
        lines.append(f'- Host driver: could not be identified; SiMa modules loaded: {names(pcie["probe"].get("sima_modules", []))}'
                     if not driver else
                     f'- Host driver: `{driver["module"]}`, version {driver["version"] or "not given"}, '
                     f'source fingerprint `{driver["srcversion"] or "not given"}`')
        lines.append(f'- Host library: sha256 `{(pcie["probe"].get("library_sha256") or "not found")[:16]}`')
        lines += [f'- Host package `{name}`: {version}'
                  for name, version in pcie['probe']['host_packages'].items() if version]
        if len(pcie['hosts']) > 1:
            lines.append(f'- Only `{pcie["probe"]["host"]}` was checked; core may run on any of these hosts.')
        if not pcie['expected_driver']:
            lines.append('- The driver is shown, not compared: no expected driver was given.')
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    collecting = commands.add_parser('inventory')
    collecting.add_argument('--elxr-version', required=True)
    judging = commands.add_parser('report')
    judging.add_argument('--inventory', type=Path, required=True)
    judging.add_argument('--pcie', type=Path, help='probe result; a missing file means the probe did not finish')
    judging.add_argument('--pcie-driver', default='')
    for command in (collecting, judging):
        command.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    config = json.loads(CONFIG.read_text())

    if args.command == 'inventory':
        token = os.environ.get('RUNNER_DISCOVERY_TOKEN', '')
        if not token:
            raise ValueError('RUNNER_DISCOVERY_TOKEN needs organization self-hosted-runners read access')
        api = os.environ.get('GITHUB_API_URL', 'https://api.github.com').rstrip('/')

        def get(path):
            request = Request(api + path, headers={
                'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': '2022-11-28'})
            try:
                with urlopen(request, timeout=30) as response:
                    return json.load(response)
            except HTTPError as error:
                raise ValueError(f'GitHub API {path.partition("?")[0]} returned HTTP {error.code}') from None

        def load_index():
            with urlopen(IMAGE_INDEX, timeout=30) as response:
                return json.load(response)

        result = inventory(args.elxr_version.strip(), config, get,
                           os.environ.get('GITHUB_REPOSITORY', 'sima-neat/.github'), load_index)
    else:
        probe = json.loads(args.pcie.read_text()) if args.pcie and args.pcie.is_file() else None
        result = report(json.loads(args.inventory.read_text()), config, probe, args.pcie_driver.strip())
        print(markdown(result), end='')
    args.output.write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError) as error:
        print(f'Device readiness failed: {error}', file=sys.stderr)
        sys.exit(1)
