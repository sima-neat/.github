import json
import os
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
REPOSITORY = 'sima-neat/.github'
INDEX = {'builds': [{'name': name} for name in (
    '3.1.0_daily_develop_B3393', '3.1.0_daily_develop_B33930', '3.0.1_release_master_B2798')]}
PROBE = {'host': 'host', 'card_build': NEW, 'card_error': None, 'device_present': True,
         'driver': {'module': 'simaai_mla', 'version': None, 'srcversion': 'ABC', 'installed_srcversion': 'ABC'},
         'sima_modules': ['simaai_mla'], 'library_sha256': 'f' * 64,
         'host_packages': {'simaai-pcie-host': None, 'simaai-mla-drv-dkms': None}}


def runner(name, labels, status='online'):
    return {'name': name, 'status': status, 'busy': False, 'labels': [{'name': label} for label in labels]}


def github(devkits, *, pcie_label='3.1.0-pcie-test', group=None, repositories=(), pcie=None,
           pcie_repositories=(), hosts=('host',)):
    groups = [{'id': 1, 'name': 'pcie-hosts', 'visibility': 'all', 'allows_public_repositories': True,
               **(pcie or {})}]
    if group != 'missing':
        groups.append({'id': 2, 'name': 'modalix-devkit-3.1.0', 'visibility': 'all',
                       'allows_public_repositories': True, **(group or {})})

    def get(path):
        path = path.partition('?')[0]
        if path.endswith('/runner-groups'):
            return {'runner_groups': groups}
        if path.endswith('/1/runners'):
            return {'runners': [runner(name, ['self-hosted', 'Linux', 'X64', 'pcie', pcie_label]) for name in hosts]}
        if path.endswith('/1/repositories'):
            return {'repositories': [{'full_name': f'sima-neat/{name}'} for name in pcie_repositories]}
        if path.endswith('/2/runners'):
            return {'runners': devkits}
        if path.endswith('/2/repositories'):
            return {'repositories': [{'full_name': f'sima-neat/{name}'} for name in repositories]}
        raise AssertionError(path)
    return get


def run(devkits, version=NEW, probe=PROBE, expected_driver='', index=lambda: INDEX, **kwargs):
    data = readiness.inventory(version, CONFIG, github(devkits, **kwargs), REPOSITORY, index)
    return readiness.report(data, CONFIG, probe, expected_driver)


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
    data = readiness.inventory('3.0.1_master_B2796', CONFIG, github([]), REPOSITORY, lambda: INDEX)
    assert (data['devkit_firmware'], data['image']) == ('3.0.1_master_B2798', '3.0.1_release_master_B2798')
    assert data['group_problem'] == 'Runner group modalix-devkit-3.0.1 does not exist'


@pytest.mark.parametrize('group, repositories, problem', [
    ('missing', (), 'does not exist'),
    ({'allows_public_repositories': False}, (), 'does not allow public'),
    ({'visibility': 'selected'}, ['apps', 'codecs', 'core', 'kernels', 'runner', 'scheduler'],
     'not open to: sima-neat/llima')])
def test_a_group_the_repositories_cannot_use_is_not_ready(group, repositories, problem):
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], group=group, repositories=repositories)
    assert not result['ready'] and problem in result['group_problem']


def test_image_list_failure_is_shown_but_does_not_decide():
    def broken():
        raise OSError('down')
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], index=broken)
    assert result['ready'] and 'down' in readiness.markdown(result)


@pytest.mark.parametrize('change, expected_driver, detail', [
    (None, '', 'did not finish'),
    ({'card_build': OLD}, '', OLD),
    ({'card_build': None, 'card_error': 'Could not log in'}, '', 'Could not log in'),
    ({'device_present': False}, '', 'no PCIe device'),
    ({}, 'DEF', 'The host needs driver DEF; it runs ABC'),
    ({'driver': None}, 'DEF', 'it runs an unknown one'),
    ({'driver': {**PROBE['driver'], 'installed_srcversion': 'DEF'}}, '', 'not the one it is running')])
def test_pcie_is_not_ready_unless_the_probe_shows_it(change, expected_driver, detail):
    probe = None if change is None else {**PROBE, **change}
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], probe=probe, expected_driver=expected_driver)
    assert not result['ready'] and detail in result['pcie']['detail']
    assert run([], expected_driver='ABC')['pcie']['ready']


@pytest.mark.parametrize('pcie, repositories, problem', [
    ({'allows_public_repositories': False}, (), 'does not allow public'),
    ({'visibility': 'selected'}, ['core'], 'not open to: sima-neat/.github'),
    ({'visibility': 'selected'}, ['.github'], 'not open to: sima-neat/core')])
def test_a_pcie_group_that_cannot_be_used_offers_no_host_to_the_probe(pcie, repositories, problem):
    args = dict(pcie=pcie, pcie_repositories=repositories)
    data = readiness.inventory(NEW, CONFIG, github([], **args), REPOSITORY, lambda: INDEX)
    assert data['pcie_hosts'] == []
    result = run([runner('s', [*SMALL, NEW]), runner('l', [*LARGE, NEW])], probe=None, **args)
    assert not result['ready'] and problem in readiness.markdown(result)


def test_pcie_group_open_to_both_repositories_is_probed():
    result = run([], pcie={'visibility': 'selected'}, pcie_repositories=['core', '.github'])
    assert result['pcie']['ready'] and result['pcie']['hosts'] == ['host']


def test_names_the_checked_host_when_there_are_several():
    assert 'Only `host` was checked' in readiness.markdown(run([], hosts=('host', 'other')))
    assert 'Only' not in readiness.markdown(run([]))


def test_no_host_for_the_platform_is_not_ready():
    result = run([], pcie_label='3.0.0-pcie-test')
    assert result['pcie']['hosts'] == [] and '3.1.0-pcie-test' in result['pcie']['detail']


@pytest.mark.parametrize('version', ['3.1.0', 'B3393', '3.1.0_develop_B0', '3.1.0_develop_B1; ls', ''])
def test_invalid_version_is_refused(version):
    with pytest.raises(ValueError, match='Invalid eLxr version'):
        readiness.inventory(version, CONFIG, github([]), REPOSITORY, lambda: INDEX)


def test_command_line_report_with_a_missing_probe_file(tmp_path, capsys):
    data = readiness.inventory(NEW, CONFIG, github([]), REPOSITORY, lambda: INDEX)
    (tmp_path / 'inventory.json').write_text(json.dumps(data))
    readiness.main(['report', '--inventory', str(tmp_path / 'inventory.json'), '--pcie', str(tmp_path / 'none.json'),
                    '--output', str(tmp_path / 'out.json')])
    assert 'not ready' in capsys.readouterr().out
    assert json.loads((tmp_path / 'out.json').read_text())['ready'] is False


@pytest.mark.parametrize('code, out, build, error', [
    (0, f'SIMA_BUILD_VERSION = {NEW}\nSIMA_BUILD_VERSION={NEW}\n', NEW, None),
    (0, f'SIMA_BUILD_VERSION={NEW}\nSIMA_BUILD_VERSION={OLD}\n', None, 'disagree'),
    (0, '', None, 'no build version'),
    (255, 'Permission denied (publickey)', None, 'pcie-setup.sh'),
    (255, 'No route to host', None, 'Could not reach the card: No route')])
def test_probe_reads_the_card_build(code, out, build, error):
    calls = []

    def ssh(command, **_):
        calls.append(command)
        return SimpleNamespace(returncode=code, stdout=out, stderr=out)
    found, problem = pcie_probe.card_build('10.0.0.2', 'sima', Path('key'), ssh)
    assert found == build and (problem is None if error is None else error in problem)
    assert 'BatchMode=yes' in calls[0]


def test_report_shows_the_driver_however_it_was_installed():
    text = readiness.markdown(run([]))
    assert 'Host driver: `simaai_mla`, version not given, source fingerprint `ABC`' in text
    assert 'Host package' not in text and 'shown, not compared' in text
    text = readiness.markdown(run([], probe={**PROBE, 'driver': None, 'sima_modules': ['sima_a', 'sima_b']}))
    assert 'could not be identified; SiMa modules loaded: `sima_a`, `sima_b`' in text


def module(sys, name, loaded=True, **fields):
    (sys / 'module' / name).mkdir(parents=True)
    for field, value in {**({'initstate': 'live'} if loaded else {}), **fields}.items():
        (sys / 'module' / name / field).write_text(value + '\n')


def test_probe_finds_the_module_behind_the_device(tmp_path):
    number = os.stat('/dev/null').st_rdev
    module(tmp_path, 'vendor_pcie', srcversion='ABC')
    module(tmp_path, 'simaai_other')
    device = tmp_path / f'dev/char/{os.major(number)}:{os.minor(number)}/device/driver'
    device.mkdir(parents=True)
    (device / 'module').symlink_to(tmp_path / 'module/vendor_pcie')
    assert pcie_probe.driver_module('/dev/null', tmp_path) == 'vendor_pcie'


def test_probe_falls_back_to_the_only_sima_module(tmp_path):
    module(tmp_path, 'simaai_mla', version='1.2', srcversion='ABC')
    module(tmp_path, 'simaai_builtin', loaded=False)
    assert pcie_probe.driver_module('/no/device', tmp_path) == 'simaai_mla'

    def modinfo(*_, **__):
        return SimpleNamespace(returncode=0, stdout='DEF\n')
    assert pcie_probe.driver('simaai_mla', tmp_path, modinfo) == {
        'module': 'simaai_mla', 'version': '1.2', 'srcversion': 'ABC', 'installed_srcversion': 'DEF'}
    module(tmp_path, 'simaai_second')
    assert pcie_probe.driver_module('/no/device', tmp_path) is None
    assert pcie_probe.driver(None) is None


def test_probe_without_modinfo_or_versions(tmp_path):
    module(tmp_path, 'simaai_mla')

    def missing(*_, **__):
        raise FileNotFoundError
    assert pcie_probe.driver('simaai_mla', tmp_path, missing) == {
        'module': 'simaai_mla', 'version': None, 'srcversion': None, 'installed_srcversion': None}


def test_remote_command_keeps_the_build_files_apart(tmp_path):
    (tmp_path / 'build').write_text(f'SIMA_BUILD_VERSION={NEW}\nX=1')
    (tmp_path / 'buildinfo').write_text(f'SIMA_BUILD_VERSION={OLD}\n')

    def ssh(command, **options):
        options.pop('timeout')
        return subprocess.run(['sh', '-c', command[-1].replace('/etc/', f'{tmp_path}/')], **options)
    assert 'disagree' in pcie_probe.card_build('h', 'u', Path('k'), ssh)[1]


def test_probe_timeout_and_packages():
    def slow(*_, **__):
        raise subprocess.TimeoutExpired('ssh', 60)
    assert pcie_probe.card_build('h', 'u', Path('k'), slow)[1] == 'The card did not answer over SSH'

    def dpkg(code, out):
        return lambda *_, **__: SimpleNamespace(returncode=code, stdout=out)
    assert pcie_probe.package_version('p', dpkg(0, 'installed 1.0+a')) == '1.0+a'
    assert pcie_probe.package_version('p', dpkg(0, 'config-files 1.0')) is None
    assert pcie_probe.package_version('p', dpkg(1, '')) is None
