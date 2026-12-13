import base64
import copy
import json
from pathlib import Path
import sys
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import elxr_bump as bump  # noqa: E402

CONFIG = json.loads(bump.CONFIG.read_text())
REPOSITORIES = [name for group in CONFIG['waves'] for name in group]
OLD, NEW = '3.1.0_develop_B3120', '3.1.0_develop_B3393'
SNAP = {'policy': 'snap'}
READY = {'elxr_version': NEW, 'ready': True, 'devkit_firmware': NEW, 'group_problem': None, 'devkits': [],
         'pcie': {'ready': True, 'detail': ''}}


def manifests():
    common = {'package-version': '1.0.0', 'platform-version': '3.1.0', 'elxr_version': OLD, 'sdk': {'channel': 'develop'}}
    return {
        'kernels': {**common}, 'codecs': {**common},
        'runner': {**common, 'kernels': SNAP},
        'scheduler': {**common, 'runner': SNAP, 'codecs': SNAP, 'kernels': {'policy': 'runner-lock'}},
        'llima': {**common, 'runner': SNAP},
        'core': {**common, 'scheduler': SNAP, 'llima': SNAP},
        'apps': {**common, 'neat-core': {'ref': 'v1.0.0_B3120', 'spec': 'abc'}},
        'sdk': {'sdk-version': '3.1.0', 'platform-version': '3.1.0', 'elxr_version': OLD,
                'core': {'ref': 'v1.0.0_B3120'}, 'apps': {'ref': 'v1.0.0_B3120'}, 'sima-cli': {'ref': 'v2.1.24'}}}


class GitHub:
    """Answers like the API and refuses anything the dry run should not read."""

    def __init__(self, files=None, tags=(), runs=None, tracker=NEW, branches=(), missing=()):
        self.files, self.tags, self.branches = files or manifests(), tags, branches
        self.runs = runs or [{'id': 1, 'workflow_id': 1, 'status': 'completed', 'conclusion': 'success'}]
        self.tracker, self.missing = {'provenance': {'8gig': {'elxr_version': tracker}, '16gig': {'elxr_version': NEW}}}, missing

    def __call__(self, path):
        _, _, _, repository, rest = unquote(path).split('/', 4)
        if repository in self.missing:
            raise bump.Missing(path)
        if rest.startswith('contents/'):
            assert rest.endswith('?ref=3.1.0-prep')
            value = self.tracker if 'tracker' in rest else self.files[repository]
            return {'content': base64.b64encode(json.dumps(value).encode()).decode()}
        if rest.startswith('git/matching-refs/'):
            kind, _, prefix = rest.removeprefix('git/matching-refs/').partition('/')
            names = self.tags if kind == 'tags' else self.branches
            return [{'ref': f'refs/{kind}/{name}'} for name in names if name.startswith(prefix)]
        if rest.startswith('commits/'):
            return {'sha': 'head'}
        if rest.startswith('actions/runs?head_sha=head&branch=3.1.0-prep&event=push&'):
            return {'workflow_runs': self.runs}
        raise AssertionError(path)


def plan(build=NEW, release=None, readiness=READY, **kwargs):
    def resolver(manifest):
        return {'sysroot_version': '3.1.0~x', 'channel': 'daily', 'manifest': manifest}
    readiness = readiness and {**readiness, 'elxr_version': build}
    return bump.plan(build, release, CONFIG, GitHub(**kwargs), readiness=readiness, resolver=resolver)


def test_daily_build_changes_only_the_build_and_the_pins():
    result = plan()
    assert result['status'] == 'ready', result['blockers'] + result['people']
    changes = {name: {change['field']: change['to'] for change in entry['changes']}
               for name, entry in result['repositories'].items()}
    assert changes.pop('apps') == {'elxr_version': NEW, 'neat-core.ref': 'v1.0.0_B3393',
                                   'neat-core.spec': 'commit of v1.0.0_B3393'}
    assert changes.pop('sdk') == {'elxr_version': NEW, 'core.ref': 'v1.0.0_B3393', 'apps.ref': 'v1.0.0_B3393'}
    assert set(map(json.dumps, changes.values())) == {json.dumps({'elxr_version': NEW})}
    assert result['repositories']['core']['package_version'] == '1.0.0+b3393'
    assert result['repositories']['sdk']['tag'] == 'v3.1.0_weekly_B3393'
    assert 'can start' in bump.markdown(result)


def test_official_build_adds_the_pin_and_the_next_daily_removes_it():
    result = plan('3.1.0_master_B3400', '3.1.0')
    assert result['kind'] == 'official' and result['repositories']['sdk']['tag'] == 'v3.1.0'
    assert (result['repositories']['runner']['tag'], result['repositories']['runner']['package_version']) == ('v1.0.0', '1.0.0')
    official = {name: bump.moved(manifest, '3.1.0_master_B3400', '3.1.0') for name, manifest in manifests().items()}
    assert official['sdk']['sdk'] == {'sysroot-version': '3.1.0'}
    back = plan(files=copy.deepcopy(official))['repositories']['runner']['changes']
    assert {'field': 'sdk.sysroot-version', 'from': '3.1.0', 'to': None} in back
    assert bump.moved(official['sdk'], OLD, None) == manifests()['sdk']


def test_prerelease_sdk_tag_is_an_open_decision():
    result = plan('3.1.0_master_B3400')
    assert result['kind'] == 'pre-release' and result['status'] == 'blocked'
    assert result['blockers'] == ['sdk: the tag for a pre-release SDK is not decided yet']


@pytest.mark.parametrize('kwargs, blocker', [
    ({'tags': ['v1.0.0_B3393']}, 'tag v1.0.0_B3393 already exists'),
    ({'missing': ['llima']}, 'llima: cannot read deps/manifest.json'),
    ({'runs': [{'id': 1, 'workflow_id': 1, 'status': 'completed', 'conclusion': 'failure'}]}, 'CI on 3.1.0-prep is failing'),
    ({'readiness': None}, 'Device readiness is unknown'),
    ({'build': '3.1.0_develop_B3000'}, 'is older than'),
    ({'files': {**manifests(), 'kernels': {**manifests()['kernels'], 'runner': SNAP}}}, 'kernels needs runner'),
    ({'files': {**manifests(), 'core': {**manifests()['core'], 'platform-version': '3.0.1'}}}, 'core: 3.1.0-prep is on platform 3.0.1')])
def test_problems_stop_the_bump(kwargs, blocker):
    result = plan(**kwargs)
    assert result['status'] == 'blocked' and any(blocker in text for text in result['blockers'])
    assert 'cannot start' in bump.markdown(result)


def test_a_longer_tag_with_the_same_start_is_not_the_tag():
    assert plan(tags=['v1.0.0_B33930'])['status'] == 'ready'


def test_people_are_asked_for_devices_and_speed_numbers():
    readiness = {**READY, 'ready': False, 'devkits': [{'name': '16 GB', 'ready': False}, {'name': '8 GB', 'ready': True}],
                 'pcie': {'ready': False, 'detail': f'The card is on {OLD}'}}
    result = plan(readiness=readiness, tracker=OLD)
    assert result['status'] == 'waiting' and not result['blockers']
    text = '\n'.join(result['people'])
    assert '5 runs on each of 8gig.' in text and 'Update DevKits' in text and '8 GB' not in text and f'card is on {OLD}' in text


def test_finished_and_half_finished_bumps():
    files = {name: bump.moved(manifest, NEW, None) for name, manifest in manifests().items()}
    files['apps']['neat-core']['ref'] = files['sdk']['core']['ref'] = files['sdk']['apps']['ref'] = 'v1.0.0_B3393'
    tags = ['v1.0.0_B3393', 'v3.1.0_weekly_B3393']
    assert plan(files=files, tags=tags)['status'] == 'done'
    assert plan(files=files)['status'] == 'ready'  # tags are still missing
    half = plan(files={**manifests(), 'kernels': files['kernels']}, branches=[f'elxr-bump/{NEW}'])
    assert any('is mixed' in text for text in half['notes'])
    assert f'kernels: branch elxr-bump/{NEW} already exists' in half['notes']


def test_ci_uses_the_newest_run_of_each_workflow():
    def run(number, workflow, conclusion, status='completed'):
        return {'id': number, 'workflow_id': workflow, 'status': status, 'conclusion': conclusion}
    assert bump.ci_state([run(2, 1, 'success'), run(1, 1, 'failure'), run(3, 2, 'skipped')]) == 'passed'
    assert bump.ci_state([run(1, 1, 'success'), run(2, 2, 'cancelled')]) == 'failed'
    assert bump.ci_state([run(1, 1, 'success'), run(2, 2, None, 'in_progress')]) == 'running'
    assert bump.ci_state([]) == 'none'


def test_bad_requests_are_refused():
    with pytest.raises(ValueError):
        plan('B3393')
    with pytest.raises(ValueError, match='needs a master build'):
        plan(NEW, '3.1.0')
    with pytest.raises(ValueError, match='readiness report is for'):
        bump.plan(NEW, None, CONFIG, GitHub(), readiness={**READY, 'elxr_version': OLD},
                  resolver=lambda _: {'sysroot_version': '', 'channel': ''})


def test_workflow_token_covers_exactly_the_configured_repositories():
    text = (ROOT / '.github/workflows/elxr-bump.yml').read_text()
    listed = text.split('repositories: |\n', 1)[1].split('permission-', 1)[0].split()
    assert listed == sorted(REPOSITORIES)
    assert 'write' not in [word for line in text.splitlines() if 'permission' in line for word in line.split()]
