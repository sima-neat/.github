import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import device_readiness as readiness  # noqa: E402
import pcie_probe  # noqa: E402

CONFIG = json.loads(readiness.CONFIG.read_text())
OLD, NEW = '3.1.0_develop_B3120', '3.1.0_develop_B3393'
BASE = ['self-hosted', 'Linux', 'ARM64', 'modalix', 'vulcan-production', 'kernels-ev74-test']
SMALL, LARGE = [*BASE, 'modalix-som-8gig--single-dram'], [*BASE, 'modalix-som-16gig']
INDEX = {'builds': [{'name': name} for name in (
    '3.1.0_daily_develop_B3393', '3.1.0_daily_develop_B33930', '3.0.1_release_master_B2798')]}
PROBE = {'card_build': NEW, 'card_error': None, 'device_present': True,
         'host_packages': {'simaai-pcie-host': '1', 'simaai-mla-drv-dkms': '1'}}


def runner(name, labels, status='online'):
    return {'name': name, 'status': status, 'busy': False, 'labels': [{'name': label} for label in labels]}


def github(devkits, *, pcie_label='3.1.0-pcie-test', group=None, repositories=()):
    groups = [{'id': 1, 'name': 'pcie-hosts', 'visibility': 'all', 'allows_public_repositories': True}]
    if group != 'missing':
        groups.append({'id': 2, 'name': 'modalix-devkit-3.1.0', 'visibility': 'all',
                       'allows_public_repositories': True, **(group or {})})

    def get(path):
        path = path.partition('?')[0]
        if path.endswith('/runner-groups'):
            return {'runner_groups': groups}
        if path.endswith('/1/runners'):
            return {'runners': [runner('host', ['self-hosted', 'Linux', 'X64', 'pcie', pcie_label])]}
        if path.endswith('/2/runners'):
            return {'runners': devkits}
        if path.endswith('/2/repositories'):
            return {'repositories': [{'full_name': f'sima-neat/{name}'} for name in repositories]}
        raise AssertionError(path)
    return get


def run(devkits, version=NEW, probe=PROBE, host_version='', index=lambda: INDEX, **kwargs):
    data = readiness.inventory(version, CONFIG, github(devkits, **kwargs), 'sima-neat', index)
    return readiness.report(data, CONFIG, probe, host_version)


def test_ready_when_every_need_has_a_device_on_the_build():
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])])
    assert result['ready'] and result['image'] == '3.1.0_daily_develop_B3393'
    assert [row['on_build'] for row in result['devkits']] == [['s', 'l'], ['s'], ['l'], ['l']]


def test_names_what_is_missing_when_only_one_type_was_updated():
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, OLD])])
    assert not result['ready']
    assert [row['ready'] for row in result['devkits']] == [True, True, False, False]
    assert result['devkits'][2]['on_other_builds'] == {'l': OLD}
    assert f'`l` ({OLD})' in readiness.markdown(result)


@pytest.mark.parametrize('labels, status', [
    ([*LARGE, NEW], 'offline'), (LARGE, 'online'), ([*LARGE, OLD, NEW], 'online')])
def test_offline_unlabelled_and_ambiguous_devices_are_not_ready(labels, status):
    result = run([runner('s', [*SMALL, NEW]), runner('l', labels, status)])
    assert [row['ready'] for row in result['devkits']] == [True, True, False, False]


def test_official_build_needs_its_mapped_devkit_firmware():
    data = readiness.inventory('3.0.1_master_B2796', CONFIG, github([]), 'sima-neat', lambda: INDEX)
    assert (data['devkit_firmware'], data['image']) == ('3.0.1_master_B2798', '3.0.1_release_master_B2798')
    assert data['group_problem'] == 'Runner group modalix-devkit-3.0.1 does not exist'


@pytest.mark.parametrize('group, repositories, problem', [
    ('missing', (), 'does not exist'),
    ({'allows_public_repositories': False}, (), 'does not allow public'),
    ({'visibility': 'selected'}, [name for name in CONFIG['repositories'] if name != 'llima'], 'not open to: llima')])
def test_a_group_the_repositories_cannot_use_is_not_ready(group, repositories, problem):
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], group=group, repositories=repositories)
    assert not result['ready'] and problem in result['group_problem']


def test_image_list_failure_is_shown_but_does_not_decide():
    def broken():
        raise OSError('down')
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], index=broken)
    assert result['ready'] and 'down' in readiness.markdown(result)


@pytest.mark.parametrize('change, host_version, detail', [
    (None, '', 'did not finish'),
    ({'card_build': OLD}, '', OLD),
    ({'card_build': None, 'card_error': 'Could not log in'}, '', 'Could not log in'),
    ({'device_present': False}, '', 'no PCIe device'),
    ({}, '2', 'The host needs 2')])
def test_pcie_is_not_ready_unless_the_probe_shows_it(change, host_version, detail):
    probe = None if change is None else {**PROBE, **change}
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], probe=probe, host_version=host_version)
    assert not result['ready'] and detail in result['pcie']['detail']
    assert run([], host_version='1')['pcie']['ready']


def test_no_host_for_the_platform_is_not_ready():
    result = run([], pcie_label='3.0.0-pcie-test')
    assert result['pcie']['hosts'] == [] and '3.1.0-pcie-test' in result['pcie']['detail']


@pytest.mark.parametrize('version', ['3.1.0', 'B3393', '3.1.0_develop_B0', '3.1.0_develop_B1; ls', ''])
def test_invalid_version_is_refused(version):
    with pytest.raises(ValueError, match='Invalid eLxr version'):
        readiness.inventory(version, CONFIG, github([]), 'sima-neat', lambda: INDEX)


def test_command_line_report_with_a_missing_probe_file(tmp_path, capsys):
    data = readiness.inventory(NEW, CONFIG, github([]), 'sima-neat', lambda: INDEX)
    (tmp_path / 'inventory.json').write_text(json.dumps(data))
    readiness.main(['report', '--inventory', str(tmp_path / 'inventory.json'), '--pcie', str(tmp_path / 'none.json'),
                    '--output', str(tmp_path / 'out.json')])
    assert 'not ready' in capsys.readouterr().out
    assert json.loads((tmp_path / 'out.json').read_text())['ready'] is False


@pytest.mark.parametrize('code, out, build, error', [
    (0, f'SIMA_BUILD_VERSION = {NEW}\nSIMA_BUILD_VERSION={NEW}\n', NEW, None),
    (0, f'SIMA_BUILD_VERSION={NEW}\nSIMA_BUILD_VERSION={OLD}\n', None, 'disagree'),
    (0, '', None, 'no build version'),
    (255, '', None, 'Permission denied')])
def test_probe_reads_the_card_build(code, out, build, error):
    calls = []

    def ssh(command, **_):
        calls.append(command)
        return SimpleNamespace(returncode=code, stdout=out, stderr='Permission denied (publickey)\n')
    found, problem = pcie_probe.card_build('10.0.0.2', 'sima', Path('key'), ssh)
    assert found == build and (problem is None if error is None else error in problem)
    assert 'BatchMode=yes' in calls[0]


def test_probe_timeout_and_packages():
    def slow(*_, **__):
        raise subprocess.TimeoutExpired('ssh', 60)
    assert pcie_probe.card_build('h', 'u', Path('k'), slow)[1] == 'The card did not answer over SSH'

    def dpkg(code, out):
        return lambda *_, **__: SimpleNamespace(returncode=code, stdout=out)
    assert pcie_probe.package_version('p', dpkg(0, 'installed 1.0+a')) == '1.0+a'
    assert pcie_probe.package_version('p', dpkg(0, 'config-files 1.0')) is None
    assert pcie_probe.package_version('p', dpkg(1, '')) is None
