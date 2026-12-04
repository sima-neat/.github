import hashlib
import json
import os
import re
import subprocess
import textwrap
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / "actions" / "vulcan-publish-artifacts" / "action.yml"


def workflow() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def publisher_helpers() -> dict:
    content = workflow()
    match = re.search(
        r"^          def clean_path_part\(.*?(?=^          github_repo =)",
        content,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match is not None, "Unable to locate embedded artifact publisher helpers"
    namespace = {
        "datetime": datetime,
        "hashlib": hashlib,
        "json": json,
        "os": os,
        "Path": Path,
        "quote": quote,
        "re": re,
        "subprocess": subprocess,
        "time": time,
        "timezone": timezone,
        "urllib": urllib,
    }
    exec(textwrap.dedent(match.group()), namespace)
    return namespace


def test_encoded_branch_s3_key_is_encoded_again_for_cloudfront_viewer_path() -> None:
    helpers = publisher_helpers()

    branch = helpers["branch_key"]("integration/yolox-seg-pose-detessdequant")
    assert branch == "integration%2Fyolox-seg-pose-detessdequant"

    viewer_path = helpers["cloudfront_viewer_path"](f"core/{branch}/abc123")
    assert viewer_path == "/core/integration%252Fyolox-seg-pose-detessdequant/abc123"


def test_s3_prefix_check_happens_at_the_commit_scope() -> None:
    helpers = publisher_helpers()
    calls = []
    helpers["run_output"] = lambda *args: calls.append(args) or "1"

    assert helpers["s3_prefix_has_objects"]("artifact-bucket", "core/develop/abc123")
    assert calls == [(
        "aws", "s3api", "list-objects-v2",
        "--bucket", "artifact-bucket",
        "--prefix", "core/develop/abc123/",
        "--max-keys", "1",
        "--query", "KeyCount",
        "--output", "text",
    )]


def cloudfront_events(verification_results: list[bool], prefix_existed: bool) -> list[str]:
    helpers = publisher_helpers()
    events = []
    results = iter(verification_results)
    helpers["verify_cloudfront_file"] = (
        lambda *_args: events.append("verify") or next(results)
    )
    helpers["create_cloudfront_invalidation"] = (
        lambda _distribution, viewer_prefix: events.append(f"invalidate:{viewer_prefix}/*")
    )

    helpers["ensure_cloudfront_consistency"](
        "DIST123",
        "https://artifacts.example.com",
        "/core/feature%252Ffoo/abc123",
        {"/core/feature%252Ffoo/abc123/metadata-all.json": "expected-sha256"},
        prefix_existed,
    )
    return events


def test_fresh_prefix_verifies_without_invalidation() -> None:
    assert cloudfront_events([True], prefix_existed=False) == ["verify"]


def test_existing_prefix_invalidates_exact_commit_prefix_then_verifies() -> None:
    assert cloudfront_events([True], prefix_existed=True) == [
        "invalidate:/core/feature%252Ffoo/abc123/*",
        "verify",
    ]


def test_fresh_prefix_verification_failure_triggers_narrow_fallback() -> None:
    assert cloudfront_events([False, True], prefix_existed=False) == [
        "verify",
        "invalidate:/core/feature%252Ffoo/abc123/*",
        "verify",
    ]


def test_verification_must_succeed_after_fallback_invalidation() -> None:
    with pytest.raises(SystemExit, match="fallback invalidation"):
        cloudfront_events([False, False], prefix_existed=False)


def test_mutable_indexes_are_not_invalidation_paths() -> None:
    content = workflow()
    invalidation_helper = re.search(
        r"^          def create_cloudfront_invalidation\(.*?(?=^          def ensure_cloudfront_consistency)",
        content,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert invalidation_helper is not None
    assert "latest.tag" not in invalidation_helper.group()
    assert "branches.json" not in invalidation_helper.group()
    assert '"--paths", f"{viewer_prefix.rstrip(\'/\')}/*"' in invalidation_helper.group()


def test_publish_waits_for_required_invalidation_and_verifies_content() -> None:
    content = workflow()

    assert '"--query", "Invalidation.Id"' in content
    assert '"aws", "cloudfront", "wait", "invalidation-completed"' in content
    assert "verify_cloudfront_file(" in content
    assert "for key, checksum in sorted(published_checksums.items())" in content


def test_metadata_success_does_not_hide_unavailable_package() -> None:
    helpers = publisher_helpers()
    events = []
    outcomes = iter([True, False, True])
    helpers['verify_cloudfront_file'] = lambda _base, path, _sha: events.append(path) or next(outcomes)
    helpers['create_cloudfront_invalidation'] = lambda *_args: events.append('invalidate')
    helpers['ensure_cloudfront_consistency'](
        'DIST123', 'https://artifacts.example.com', '/core/main/abc',
        {'/metadata.json': 'metadata-sha', '/package.deb': 'package-sha'}, False,
    )
    assert events == ['/metadata.json', '/package.deb', 'invalidate', '/package.deb']


@pytest.mark.parametrize('failure', ['503', 'checksum'])
def test_file_verification_retries_transient_errors_and_corrupt_content(monkeypatch, failure) -> None:
    import io

    helpers = publisher_helpers()
    calls = []
    payload = b'package contents'

    def open_url(url, timeout):
        calls.append(url.full_url)
        if len(calls) == 1:
            if failure == '503':
                raise urllib.error.HTTPError(url.full_url, 503, 'Unavailable', {}, None)
            return io.BytesIO(b'corrupt content')
        return io.BytesIO(payload)

    monkeypatch.setattr(urllib.request, 'urlopen', open_url)
    monkeypatch.setattr(time, 'sleep', lambda _delay: None)
    assert helpers['verify_cloudfront_file'](
        'https://artifacts.example.com', '/metadata.json', hashlib.sha256(payload).hexdigest(),
    )
    assert len(calls) == 2


def test_persistent_package_failure_blocks_publication() -> None:
    helpers = publisher_helpers()
    helpers['verify_cloudfront_file'] = lambda *_args: False
    helpers['create_cloudfront_invalidation'] = lambda *_args: None
    with pytest.raises(SystemExit, match='existing commit prefix'):
        helpers['ensure_cloudfront_consistency'](
            'DIST123', 'https://artifacts.example.com', '/core/main/abc',
            {'/package.deb': 'sha'}, True,
        )


@pytest.mark.parametrize('selectable', [False, True])
def test_metadata_references_must_be_uploaded_with_matching_checksums(tmp_path, selectable) -> None:
    helpers = publisher_helpers()
    metadata_path = tmp_path / 'metadata-extras.json'
    metadata = ({'selectable-resources': [{'resource': 'extras.tar.gz', 'checksum': 'expected'}]}
                if selectable else
                {'resources': ['extras.tar.gz'], 'resources-checksum': {'extras.tar.gz': 'expected'}})
    metadata_path.write_text(json.dumps(metadata))
    validate = helpers['validate_metadata_resources']
    with pytest.raises(SystemExit, match='unpublished resource'):
        validate(tmp_path, [metadata_path], {})
    with pytest.raises(SystemExit, match='checksum mismatch'):
        validate(tmp_path, [metadata_path], {'extras.tar.gz': 'wrong'})
    validate(tmp_path, [metadata_path], {'extras.tar.gz': 'expected'})


@pytest.mark.parametrize('resource', [
    'ghcr:sima-neat/sdk:develop',
    'ghcr:sima-neat/sdk@sha256:' + 'a' * 64,
    'cr:sima-neat/sdk:develop',
])
@pytest.mark.parametrize('selectable', [False, True])
def test_container_resources_do_not_require_bundled_files(tmp_path, resource, selectable) -> None:
    helpers = publisher_helpers()
    metadata_path = tmp_path / 'metadata-edgematic-studio.json'
    metadata = ({'selectable-resources': [{'resource': resource},
                                          {'resource': 'install.sh', 'checksum': 'expected'}]}
                if selectable else
                {'resources': [resource, 'install.sh'],
                 'resources-checksum': {'install.sh': 'expected'}})
    metadata_path.write_text(json.dumps(metadata))
    validate = helpers['validate_metadata_resources']
    with pytest.raises(SystemExit, match='unpublished resource: install.sh'):
        validate(tmp_path, [metadata_path], {})
    with pytest.raises(SystemExit, match='checksum mismatch for resource: install.sh'):
        validate(tmp_path, [metadata_path], {'install.sh': 'wrong'})
    validate(tmp_path, [metadata_path], {'install.sh': 'expected'})


@pytest.mark.parametrize('status,content_range,payload,expected', [
    (206, 'bytes 0-0/52513526', b'x', True),
    (206, 'bytes 1-1/52513526', b'x', False),
    (200, '', b'x' * 100, False),
    (206, 'bytes 0-0/52513526', b'', False),
])
def test_package_readiness_uses_bounded_range_get(monkeypatch, status, content_range, payload, expected):
    import io

    helpers = publisher_helpers()
    requests = []
    reads = []

    class Response(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    def open_url(request, timeout):
        requests.append(request)
        response = Response(payload)
        response.status = status
        response.headers = {'Content-Range': content_range}
        return response

    monkeypatch.setattr(urllib.request, 'urlopen', open_url)
    monkeypatch.setattr(time, 'sleep', lambda _delay: None)
    assert helpers['verify_cloudfront_file'](
        'https://artifacts.example.com', '/large-package.deb', 'unused-sha',
    ) is expected
    assert all(request.get_header('Range') == 'bytes=0-0' for request in requests)
    assert reads and all(size == 1 for size in reads)


def test_local_publication_reads_the_prepared_directory_only(tmp_path):
    helpers = publisher_helpers()
    folder = tmp_path / 'public'
    folder.mkdir()
    (folder / 'metadata-img.json').write_text('{}')
    (folder / 'image.img.gz').write_bytes(b'compressed image')
    paths = helpers['local_artifact_files'](folder, '**/*')
    assert {p.name for p in paths} == {'metadata-img.json', 'image.img.gz'}
    assert all(p.parent == folder for p in paths)


def test_local_publication_rejects_symlinks_before_upload(tmp_path):
    helpers = publisher_helpers()
    folder = tmp_path / 'public'
    folder.mkdir()
    private = tmp_path / 'private.key'
    private.write_text('private')
    (folder / 'image.img.gz').symlink_to(private)
    with pytest.raises(SystemExit, match='without symlinks'):
        helpers['local_artifact_files'](folder, '**/*')


def test_local_publisher_and_transport_wrapper_share_one_implementation():
    import yaml
    action = yaml.safe_load(workflow())
    assert action['runs']['using'] == 'composite'
    assert action['inputs']['local_path']['required'] is True
    assert all(isinstance(v.get('required', False), bool) for v in action['inputs'].values())
    assert not any('artifact@' in step.get('uses', '') for step in action['runs']['steps'])
    wrapper = (ROOT / '.github/workflows/vulcan-publish-artifacts.yml').read_text()
    publisher_steps = [step for step in yaml.safe_load(wrapper)['jobs']['publish']['steps']
                       if step.get('uses', '').startswith(
                           'sima-neat/.github/actions/vulcan-publish-artifacts@')]
    assert len(publisher_steps) == 1
    assert re.fullmatch(r'sima-neat/\.github/actions/vulcan-publish-artifacts@[0-9a-f]{40}',
                        publisher_steps[0]['uses'])
    assert 'local_path: ${{ inputs.download_path }}' in wrapper
    assert 'actions/download-artifact@' in wrapper
    assert 'Delete temporary GitHub artifacts' in wrapper
    assert 'def clean_path_part' not in wrapper


def test_direct_publisher_supplies_its_own_github_token():
    import yaml

    action = yaml.safe_load(workflow())
    publish = next(step for step in action['runs']['steps']
                   if step['name'] == 'Publish artifacts and branch index')
    # The transport wrapper supplied this at job scope. Direct callers do not.
    assert publish['env']['GH_TOKEN'] == '${{ github.token }}'
    assert 'fetch_branches(github_repo, os.environ["GH_TOKEN"])' in publish['run']


@pytest.mark.parametrize('value', [None, '', ' ', '\t\r\n'])
def test_empty_local_path_fails_before_credentials_or_publication(tmp_path, value):
    import yaml

    steps = yaml.safe_load(workflow())['runs']['steps']
    validate = steps[0]
    assert validate['name'] == 'Validate local publication directory'
    assert 'if' not in validate
    assert validate['env']['INPUT_LOCAL_PATH'] == '${{ inputs.local_path }}'
    # A populated workspace must never be used as the fallback release directory.
    (tmp_path / 'workspace-only.txt').write_text('not a staged release file')
    env = dict(os.environ)
    env.pop('INPUT_LOCAL_PATH', None)
    if value is not None:
        env['INPUT_LOCAL_PATH'] = value
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', validate['run']],
                            cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert 'local_path must be a nonempty directory path' in result.stderr


@pytest.mark.parametrize('kind', ['missing', 'file', 'directory'])
def test_publication_directory_must_exist_and_be_a_directory(tmp_path, kind):
    import yaml

    validate = yaml.safe_load(workflow())['runs']['steps'][0]
    # Preserve legitimate path spaces; only whitespace-only inputs are rejected.
    path = tmp_path / 'public release files'
    if kind == 'file':
        path.write_text('not a directory')
    elif kind == 'directory':
        path.mkdir()
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', validate['run']],
                            cwd=tmp_path, env=dict(os.environ, INPUT_LOCAL_PATH=str(path)),
                            capture_output=True, text=True)
    assert (result.returncode == 0) == (kind == 'directory')
    if kind != 'directory':
        assert 'local_path must name an existing directory' in result.stderr
