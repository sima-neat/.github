import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('package_version', Path(__file__).parents[1] / 'scripts/package_version.py')
V = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(V)

# Shapes taken from the CRACKLS manifests on 3.1.0-prep, main and v0.6.2.
DAILY = {'package-version': '1.0.0', 'platform-version': '3.1.0',
         'elxr_version': '3.1.0_develop_B3120', 'sdk': {'channel': 'develop'}}
PRE_RELEASE = {'package-version': '1.0.0', 'platform-version': '3.1.0',
               'elxr_version': '3.1.0_master_B3400', 'sdk': {'channel': 'develop'}}
OFFICIAL = {'package-version': '0.6.2', 'platform-version': '3.0.1',
            'elxr_version': '3.0.1_master_B2796',
            'sdk': {'channel': 'develop', 'sysroot-version': '3.0.1'}}
LEGACY_CORE = {'package-version': '0.6.2', 'platform-version': '3.0.1', 'sdk': {'channel': 'develop'}}


@pytest.mark.parametrize('manifest,tag,kind,version', [
    (DAILY, 'v1.0.0_B3120', 'build', '1.0.0+b3120'),
    (PRE_RELEASE, 'v1.0.0_B3400', 'build', '1.0.0+b3400'),
    (OFFICIAL, 'v0.6.2', 'official', '0.6.2'),
    (LEGACY_CORE, 'v0.6.2', 'official', '0.6.2'),
])
def test_release_tags_map_to_one_package_version(manifest, tag, kind, version):
    assert V.decide(manifest, tag) == {'kind': kind, 'package_version': version, 'tag': tag}


@pytest.mark.parametrize('tag', [None, '', 'release-1.0', 'nightly', 'docs-preview'])
def test_branches_and_other_tags_are_development(tag):
    assert V.decide(DAILY, tag)['kind'] == 'development'
    assert V.decide(DAILY, tag)['package_version'] is None


@pytest.mark.parametrize('manifest,tag,message', [
    (DAILY, 'v1.0.1_B3120', 'differs from package-version'),
    (DAILY, 'v1.0.0_B3121', 'differs from elxr_version'),
    (DAILY, 'v1.0.0', 'official sdk.sysroot-version pin'),
    (PRE_RELEASE, 'v1.0.0', 'official sdk.sysroot-version pin'),
    (OFFICIAL, 'v0.6.2_B2796', 'cannot be used with an official'),
    (OFFICIAL, 'v0.6.3', 'differs from package-version'),
    (LEGACY_CORE, 'v0.6.2_B2796', 'needs elxr_version'),
    (DAILY, 'v1.0.0_weekly_B3120', 'neither'),
    (DAILY, 'v1.0.0.1', 'neither'),
])
def test_tags_that_disagree_with_the_manifest_are_refused(manifest, tag, message):
    with pytest.raises(ValueError, match=message):
        V.decide(manifest, tag)


def test_official_tag_refuses_develop_firmware_even_with_a_pin():
    manifest = dict(OFFICIAL, elxr_version='3.0.1_develop_B2796')
    with pytest.raises(ValueError, match='master firmware'):
        V.decide(manifest, 'v0.6.2')


@pytest.mark.parametrize('pin', ['3.1.0~pre3400', '', '3.0.1', '3.1', '3.1.0\n', 310, True, [], {}])
def test_official_tag_refuses_a_pin_that_is_not_an_official_release_of_the_base(pin):
    # Regression for review on sima-neat/.github#211: a non-null pin alone must
    # not make a manifest official. These are the pins resolve_sysroot rejects.
    manifest = dict(PRE_RELEASE, sdk={'channel': 'develop', 'sysroot-version': pin})
    with pytest.raises(ValueError, match='official release matching the master firmware base'):
        V.decide(manifest, 'v1.0.0')


@pytest.mark.parametrize('pin', ['3.0.1', '3.0.1-1', '3.0.1+sima1'])
def test_official_pins_accepted_by_the_resolver_are_accepted(pin):
    manifest = dict(OFFICIAL, sdk={'channel': 'develop', 'sysroot-version': pin})
    assert V.decide(manifest, 'v0.6.2')['kind'] == 'official'


def test_official_pin_without_elxr_version_is_refused():
    manifest = dict(LEGACY_CORE, sdk={'channel': 'develop', 'sysroot-version': '3.0.1'})
    with pytest.raises(ValueError, match='needs elxr_version'):
        V.decide(manifest, 'v0.6.2')


def test_helper_and_resolver_agree_on_which_pins_are_official():
    resolver_spec = importlib.util.spec_from_file_location(
        'resolver', Path(__file__).parents[1] / 'scripts/resolve_sysroot.py')
    resolver = importlib.util.module_from_spec(resolver_spec)
    resolver_spec.loader.exec_module(resolver)
    for firmware in ('3.1.0_master_B3400', '3.1.0_develop_B3400'):
        for pin in ('3.1.0', '3.1.0-1', '3.1.0~pre3400', '', '3.0.1', 310):
            manifest = {'package-version': '1.0.0', 'platform-version': '3.1.0',
                        'elxr_version': firmware, 'sdk': {'channel': 'develop', 'sysroot-version': pin}}
            try:
                resolver.manifest_selection(manifest)
                resolver_ok = True
            except ValueError:
                resolver_ok = False
            try:
                helper_ok = V.decide(manifest, 'v1.0.0')['kind'] == 'official'
            except ValueError:
                helper_ok = False
            assert helper_ok == resolver_ok, (firmware, pin)


@pytest.mark.parametrize('manifest', [{}, {'package-version': '1.0'}, dict(DAILY, elxr_version='3.1.0_B3120')])
def test_malformed_manifests_fail_closed(manifest):
    with pytest.raises(ValueError):
        V.decide(manifest, 'v1.0.0_B3120')


def test_cli_reads_the_github_tag_and_prints_one_field(tmp_path, monkeypatch, capsys):
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps(DAILY))
    monkeypatch.setenv('GITHUB_REF_TYPE', 'tag')
    monkeypatch.setenv('GITHUB_REF_NAME', 'v1.0.0_B3120')
    assert V.main(['--manifest', str(manifest), '--field', 'package_version']) == 0
    assert capsys.readouterr().out == '1.0.0+b3120\n'
    monkeypatch.setenv('GITHUB_REF_TYPE', 'branch')
    monkeypatch.setenv('GITHUB_REF_NAME', '3.1.0-prep')
    assert V.main(['--manifest', str(manifest), '--field', 'package_version']) == 0
    assert capsys.readouterr().out == ''
    assert V.main(['--manifest', str(manifest), '--tag', 'v1.0.0_B9999']) == 1
    assert 'differs from elxr_version' in capsys.readouterr().err
