import gzip
import hashlib
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('resolver', Path(__file__).parents[1] / 'scripts/resolve_sysroot.py')
R = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(R)


def mirror(versions, *, corrupt=False):
    text = '\n\n'.join(f'Package: simaai-palette-modalix\nVersion: {v}\nArchitecture: all\n' for v in versions)
    data = gzip.compress(text.encode())
    digest = hashlib.sha256(data).hexdigest()
    calls = []
    def fetch(url):
        calls.append(url)
        if url.endswith('/Release'):
            return f'SHA256:\n {digest} {len(data)} {R.INDEX}\n'.encode()
        assert url.endswith('/by-hash/SHA256/' + digest)
        return b'corrupt' if corrupt else data
    return fetch, calls


@pytest.mark.parametrize('firmware,version,channel', [
    ('3.0.0_master_B2263', '3.0.0~pre2263', 'pre-release'),
    ('3.0.0_develop_B2121', '3.0.0~git202610140145.e5ece50-2121', 'daily'),
    ('3.1.0_develop_B3120', '3.1.0~git202612020244.3e3b68e-3120', 'daily'),
])
def test_resolves_unique_cohort_using_verified_by_hash(firmware, version, channel):
    fetch, calls = mirror([version, '3.0.0~pre1', '3.0.0~git202601010000.abcdef0-12'])
    result = R.resolve(firmware, fetch)
    assert result['sysroot_version'] == version
    assert result['channel'] == channel
    assert len(calls) == 2
    assert not any(url.endswith('/Packages.gz') for url in calls)


@pytest.mark.parametrize('versions', [[], ['3.0.0~pre2121'], [
    '3.0.0~git202610140145.e5ece50-2121', '3.0.0~git202610140145.abcdef0-2121']])
def test_missing_wrong_channel_or_ambiguous_cohort_fails(versions):
    fetch, _ = mirror(versions)
    with pytest.raises(ValueError, match='expected one'):
        R.resolve('3.0.0_develop_B2121', fetch)


def test_checksum_mismatch_fails_without_flat_index_fallback():
    fetch, calls = mirror(['3.0.0~pre2263'], corrupt=True)
    with pytest.raises(ValueError, match='SHA256'):
        R.resolve('3.0.0_master_B2263', fetch)
    assert len(calls) == 2


@pytest.mark.parametrize('value', ['', '2.1.3_develop_B3120', '4.0.0_develop_B3120', '3.0.0', '3.0.0_master_B2263\n', '$(id)', '3.0.0_release_B2263'])
def test_invalid_firmware_rejected(value):
    with pytest.raises(ValueError):
        R.firmware_identity(value)


def test_manifest_migration_and_legacy_compatibility():
    assert R.manifest_selection({'platform-version': '3.0.0', 'elxr_version': '3.0.0_master_B2263'}) == ('3.0.0_master_B2263', None)
    assert R.manifest_selection({'platform-version': '3.0.0', 'sysroot-version': '3.0.0~pre2263'}) == (None, '3.0.0~pre2263')
    for manifest in [
        {'elxr_version': '3.0.0_master_B2263', 'platform-version': '2.1.3'},
        {'elxr_version': '3.0.0_master_B2263', 'platform-version': '3.0.0', 'sysroot-version': '3.0.0~pre2263'},
        {'platform-version': '3.0.0'},
    ]:
        with pytest.raises(ValueError):
            R.manifest_selection(manifest)


def test_2499_sysroot_stays_2499_even_when_2501_packages_exist():
    firmware = '3.0.0_master_B2499'
    manifest = {'platform-version': '3.0.0', 'elxr_version': firmware}
    selected, legacy = R.manifest_selection(manifest)
    assert selected == firmware and legacy is None
    fetch, _ = mirror(['3.0.0~pre2499', '3.0.0~pre2501'])
    result = R.resolve(selected, fetch)
    assert result['elxr_version'] == firmware
    assert result['sysroot_version'] == '3.0.0~pre2499'


def release_manifest():
    return {'platform-version': '3.0.0', 'elxr_version': '3.0.0_master_B2499',
            'sdk': {'channel': 'develop', 'sysroot-version': '3.0.0'}}


def official_repository(versions, *, corrupt=False):
    text = '\n\n'.join(f'Package: simaai-palette-modalix\nVersion: {v}\nArchitecture: arm64\n' for v in versions)
    data = gzip.compress(text.encode())
    digest = hashlib.sha256(data).hexdigest()
    calls = []
    def fetch(url):
        calls.append(url)
        assert url.startswith(R.OFFICIAL_REPOSITORY + '/dists/agate/'), url
        if url.endswith('/Release'):
            return f'SHA256:\n {digest} {len(data)} {R.INDEX}\n'.encode()
        assert url.endswith('/' + R.INDEX)
        return b'corrupt' if corrupt else data
    return fetch, calls, digest


@pytest.mark.parametrize('version,firmware', [
    ('3.0.0', '3.0.0_master_B2499'),
    ('3.0.1', '3.0.1_master_B2796'),
])
def test_official_pin_is_checked_in_the_release_repository_only(version, firmware):
    fetch, calls, digest = official_repository(['3.0.0', '3.0.1', '3.0.1~pre2796'])
    manifest = {'platform-version': version, 'elxr_version': firmware,
                'sdk': {'channel': 'develop', 'sysroot-version': version}}
    result = R.resolve_manifest(manifest, fetch)
    assert result == {'elxr_version': firmware, 'sysroot_version': version,
                      'channel': 'release', 'package': R.PACKAGE, 'source': 'release-sdk-manifest',
                      'index_url': f'{R.OFFICIAL_REPOSITORY}/dists/agate/{R.INDEX}',
                      'index_sha256': digest}
    assert len(calls) == 2
    assert not any(R.MIRROR in url for url in calls)


def test_unpublished_official_pin_fails_at_resolution():
    fetch, _, _ = official_repository(['3.0.0'])
    manifest = {'platform-version': '3.0.1', 'elxr_version': '3.0.1_master_B2796',
                'sdk': {'channel': 'develop', 'sysroot-version': '3.0.1'}}
    with pytest.raises(ValueError, match='not published'):
        R.resolve_manifest(manifest, fetch)


def test_official_index_checksum_mismatch_fails_after_retries():
    fetch, calls, _ = official_repository(['3.0.1'], corrupt=True)
    waits = []
    with pytest.raises(ValueError, match='SHA256'):
        R.verified_versions(f'{R.OFFICIAL_REPOSITORY}/dists/agate', fetch, by_hash=False, sleep=waits.append)
    assert len(calls) == 6 and waits == [5, 10]


def test_official_index_republished_between_downloads_is_retried():
    stale, _, _ = official_repository(['3.0.0'])
    fresh, _, digest = official_repository(['3.0.0', '3.0.1'])
    calls = []
    def fetch(url):
        calls.append(url)
        # First Release is the old one, but the index is already the new one.
        if len(calls) == 1:
            return stale(url)
        return fresh(url)
    waits = []
    _, seen, versions = R.verified_versions(f'{R.OFFICIAL_REPOSITORY}/dists/agate', fetch,
                                            by_hash=False, sleep=waits.append)
    assert seen == digest and '3.0.1' in versions and waits == [5] and len(calls) == 4


@pytest.mark.parametrize('firmware,pin', [
    ('3.0.1_develop_B2796', '3.0.1'),
    ('3.0.1_master_B2796', '3.0.0'),
    ('3.0.1_master_B2796', '3.0.1~pre2796'),
])
def test_official_pin_requires_matching_master_firmware(firmware, pin):
    def no_network(url):
        pytest.fail('An invalid pin must fail before any download: ' + url)
    with pytest.raises(ValueError, match='official release'):
        R.resolve_official(firmware, pin, no_network)


@pytest.mark.parametrize('pin', [None, '', '3.0.1', '3.0.0~pre2499', '3.0.0\n', '$(id)', 300])
def test_malformed_or_conflicting_release_pin_fails_closed(pin):
    data = release_manifest()
    data['sdk']['sysroot-version'] = pin
    with pytest.raises(ValueError, match='official release'):
        R.resolve_manifest(data)


def test_release_pin_does_not_allow_develop_firmware_or_legacy_ambiguity():
    data = release_manifest()
    data['elxr_version'] = '3.0.0_develop_B2499'
    with pytest.raises(ValueError):
        R.resolve_manifest(data)
    data = release_manifest()
    data['sysroot-version'] = '3.0.0~pre2499'
    with pytest.raises(ValueError):
        R.resolve_manifest(data)
    data.pop('elxr_version')
    with pytest.raises(ValueError, match='require elxr_version'):
        R.resolve_manifest(data)


def test_no_release_pin_keeps_verified_development_resolution():
    data = release_manifest()
    data['sdk'].pop('sysroot-version')
    fetch, calls = mirror(['3.0.0~pre2499'])
    assert R.resolve_manifest(data, fetch)['sysroot_version'] == '3.0.0~pre2499'
    assert len(calls) == 2


def test_release_cli_emits_existing_workflow_outputs_receipt_and_summary(tmp_path, monkeypatch):
    import json
    import sys
    manifest = tmp_path / 'manifest.json'
    receipt = tmp_path / 'receipt.json'
    output = tmp_path / 'output'
    summary = tmp_path / 'summary'
    manifest.write_text(json.dumps(release_manifest()))
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setattr(sys, 'argv', ['resolve_sysroot.py', '--manifest', str(manifest), '--receipt', str(receipt)])
    monkeypatch.setattr(R, 'resolve', lambda *args: pytest.fail('Release CLI must not use development resolution'))
    official_fetch, _, _ = official_repository(['3.0.0'])
    monkeypatch.setattr(R, 'fetch', official_fetch)
    R.main()
    assert json.loads(receipt.read_text())['sysroot_version'] == '3.0.0'
    assert output.read_text() == 'elxr_version=3.0.0_master_B2499\nsysroot_version=3.0.0\n'
    assert '3.0.0_master_B2499' in summary.read_text()
