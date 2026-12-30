"""Exercise the updater's actual Python without credentials, S3 or network calls."""
from email.message import Message
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import textwrap
import urllib.request
from urllib.parse import quote

import pytest

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/vulcan-update-latest-artifacts.yml'
SCRIPT = textwrap.dedent(WORKFLOW.read_text().split('      - name: Update latest.tag\n', 1)[1]
                         .split("python3 - <<'PY'\n", 1)[1].split('\n          PY', 1)[0])
COMMIT = 'a' * 40
PAYLOADS = {'metadata.json': b'{}', 'data/lib+test.bin': b'x' * (1024 * 1024 + 1)}


def entry(path, content=b'{}', component='sample-lib'):
    return dict(path=path, size=len(content), sha256=hashlib.sha256(content).hexdigest(),
                s3_key=f'{component}/develop/{COMMIT[:12]}/{path}')


@pytest.fixture
def update(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, 'run', lambda args, check: update.uploads.append(list(args)))

    def head(args, text):
        assert text and args[:6] == ['aws', 's3api', 'head-object', '--bucket', 'fixture', '--key']
        assert args[7:] == ['--query', 'VersionId', '--output', 'text']
        key = args[6]
        stage = 'after' if update.uploads else 'before'
        update.heads.append((stage, key))
        if update.replaced and stage == update.replaced[0] and key.endswith('/' + update.replaced[1]):
            return 'other-version\n'
        return 'origin-version\n'

    def download(request, timeout):
        assert timeout > 0
        prefix = f'https://artifacts.neat.sima.ai/{update.component}/develop/'
        headers = Message()
        headers['x-amz-version-id'] = update.version
        if request.full_url == prefix + 'latest.tag':
            source = BytesIO(update.tag)
            if not update.stripped:
                for name, value in update.expected.items():
                    headers['x-amz-meta-' + name] = value
        elif request.full_url == prefix + COMMIT[:12] + '/manifest.json':
            source = BytesIO(update.data)
        else:
            urls = {prefix + COMMIT[:12] + '/' + quote(path): content
                    for path, content in update.payloads.items()}
            source = BytesIO(urls[request.full_url])
        if update.duplicate in headers:
            headers[update.duplicate] = headers[update.duplicate]
        source.headers = headers
        source.status = 200
        source.url = request.full_url
        return source

    def update(component='sample-lib', *, enabled=True, manifest_change=None, **environment):
        update.component = component
        env = dict(ARTIFACT_NAMESPACE=component, SOURCE_BRANCH_INPUT='', SOURCE_COMMIT_INPUT='',
                   ARTIFACT_FOLDER_INPUT='.', LATEST_TAG_INPUT='', ARTIFACT_BUCKET='fixture',
                   VALIDATE_MANIFEST='true', BIND_ROOT_PROMOTION=str(enabled).lower(),
                   PROMOTION_ENVIRONMENT='production', GITHUB_REPOSITORY='sima-neat/' + component,
                   GITHUB_SHA=COMMIT, GITHUB_REF='refs/heads/develop', GITHUB_HEAD_REF='',
                   GITHUB_REF_NAME='develop', GITHUB_EVENT_NAME='workflow_dispatch',
                   GITHUB_RUN_ID='12345', GITHUB_RUN_ATTEMPT='2')
        env.update(environment)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        manifest = dict(repository='sima-neat/' + component, repository_key=component,
                        branch='develop', branch_key='develop', artifact_folder='', commit=COMMIT,
                        commit_folder=COMMIT[:12], run_id='12345', run_attempt='2')
        manifest['artifacts'] = [entry(path, content, component) for path, content in PAYLOADS.items()]
        manifest.update(manifest_change or {})
        update.data = json.dumps(manifest, indent=2).encode() + b'\n'
        if update.repeat_field:
            name = update.repeat_field.encode()
            update.data = update.data.replace(name, name + b' null, ' + name, 1)
        update.expected = {'manifest-sha256': hashlib.sha256(update.data).hexdigest(),
                           'run-id': '12345', 'run-attempt': '2'}
        exec(compile(SCRIPT, '<latest.tag>', 'exec'), {})

    update.repeat_field = None
    update.payloads = PAYLOADS.copy()
    update.tag = (COMMIT[:12] + '\n').encode()
    update.duplicate = ''
    update.heads = []
    update.replaced = None
    update.uploads = []
    update.version = 'origin-version'
    update.stripped = False
    monkeypatch.setattr(subprocess, 'check_output', head)
    monkeypatch.setattr(urllib.request, 'urlopen', download)
    return update


@pytest.mark.parametrize('component', ['sample-lib', 'example'])
def test_promote_approved_generation_without_changing_selector_or_permissions(update, component):
    update(component)
    assert len(update.uploads) == 1
    keys = [f'{component}/develop/{COMMIT[:12]}/{path}' for path in ['manifest.json', *PAYLOADS]]
    assert update.heads == ([('before', k) for k in keys] + [('after', k) for k in keys]
                            + [('after', f'{component}/develop/latest.tag')])
    command, = update.uploads
    assert command[:3] == ['aws', 's3', 'cp']
    assert Path(command[3]).read_bytes() == (COMMIT[:12] + '\n').encode()
    assert command[4] == f's3://fixture/{component}/develop/latest.tag'
    assert json.loads(command[command.index('--metadata') + 1]) == update.expected
    assert command[command.index('--cache-control') + 1] == 'no-store'


def test_unrelated_callers_keep_the_pointer_protocol(update):
    update('other', enabled=False, GITHUB_REF_NAME='feature/example')
    head, upload = update.uploads
    assert head == ['aws', 's3api', 'head-object', '--bucket', 'fixture', '--key',
                    'other/feature%2Fexample/aaaaaaaaaaaa/manifest.json']
    assert '--metadata' not in upload
    assert upload[4] == 's3://fixture/other/feature%2Fexample/latest.tag'


@pytest.mark.parametrize('change', [
    {'run_id': '54321'}, {'run_attempt': '1'}, {'repository': 'sima-neat/other'},
    {'commit': COMMIT[:12] + 'c' * 28}, {'branch': 'main'}, {'artifact_folder': 'other'},
])
def test_mismatched_manifest_never_moves_pointer(update, change):
    with pytest.raises(SystemExit):
        update(manifest_change=change)
    assert not update.uploads


@pytest.mark.parametrize('change', [
    {'PROMOTION_ENVIRONMENT': 'dev'}, {'GITHUB_REF': 'refs/heads/main'},
    {'GITHUB_EVENT_NAME': 'pull_request'}, {'GITHUB_REPOSITORY': 'sima-neat/other'},
    {'GITHUB_REPOSITORY': 'fork/sample-lib'}, {'ARTIFACT_NAMESPACE': 'alias'},
    {'VALIDATE_MANIFEST': 'false'}, {'ARTIFACT_FOLDER_INPUT': 'other'},
    {'SOURCE_BRANCH_INPUT': 'other'}, {'LATEST_TAG_INPUT': 'a' * 12},
])
def test_only_trusted_root_develop_promotions_can_opt_in(update, change):
    with pytest.raises(SystemExit):
        update(**change)
    assert not update.uploads


@pytest.mark.parametrize('version', ['', 'null', 'cdn-does-not-match-origin'])
def test_stale_cdn_or_replaced_origin_never_moves_pointer(update, version):
    update.version = version
    with pytest.raises(SystemExit):
        update()
    assert not update.uploads


def test_missing_custom_headers_fail_readback(update):
    update.stripped = True
    with pytest.raises(SystemExit, match='readback'):
        update()
    assert len(update.uploads) == 1


@pytest.mark.parametrize('artifacts', [
    [], None, [None], [entry('metadata.json')] * 129,
    [entry('metadata.json')] * 2, [entry('manifest.json')],
    [entry('../metadata.json')], [entry('/other')], [entry('data//nested')],
    [entry('data/%2e%2e/nested')], [dict(entry('metadata.json'), s3_key='other/file')],
    [dict(entry('metadata.json'), size=False)], [dict(entry('metadata.json'), size=-1)],
    [dict(entry('metadata.json'), size=1024 ** 3 + 1)],
    [dict(entry('metadata.json'), sha256=None)],
])
def test_invalid_inventory_never_moves_pointer(update, artifacts):
    with pytest.raises(SystemExit):
        update(manifest_change={'artifacts': artifacts})
    assert not update.uploads


@pytest.mark.parametrize('content', [b'[]', b'{', b'{}extra'])
def test_changed_payload_before_replacement_manifest_is_not_approved(update, content):
    update.payloads['metadata.json'] = content
    with pytest.raises(SystemExit, match='payload'):
        update()
    assert not update.uploads


@pytest.mark.parametrize('stage,key', [
    ('before', 'metadata.json'), ('before', 'manifest.json'),
    ('after', 'data/lib+test.bin'), ('after', 'manifest.json'), ('after', 'latest.tag')
])
def test_version_drift_before_or_during_promotion_is_detected(update, stage, key):
    update.replaced = stage, key
    with pytest.raises(SystemExit, match='version'):
        update()
    assert len(update.uploads) == int(stage == 'after')


@pytest.mark.parametrize('header', ['x-amz-version-id', 'x-amz-meta-run-id'])
def test_duplicate_header_is_not_proof(update, header):
    update.duplicate = header
    with pytest.raises(SystemExit):
        update()
    assert len(update.uploads) == int(header.startswith('x-amz-meta'))


def test_wrong_tag_body_fails_readback(update):
    update.tag = b'other'
    with pytest.raises(SystemExit, match='readback'):
        update()
    assert len(update.uploads) == 1


def test_legacy_custom_selector_can_still_skip_manifest_check(update):
    update(enabled=False, VALIDATE_MANIFEST='false', LATEST_TAG_INPUT='example')
    upload, = update.uploads
    assert '--metadata' not in upload
    assert Path(upload[3]).read_bytes() == b'example\n'
    assert not update.heads


def test_push_on_canonical_branch_can_opt_in(update):
    update(GITHUB_EVENT_NAME='push', PROMOTION_ENVIRONMENT='prod')
    assert len(update.uploads) == 1


def test_missing_origin_access_fails_closed_before_write(update, monkeypatch):
    def denied(args, text):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, 'check_output', denied)
    with pytest.raises(subprocess.CalledProcessError):
        update()
    assert not update.uploads


@pytest.mark.parametrize('field', ['"run_id":', '"artifacts":', '"path":', '"sha256":'])
def test_duplicate_manifest_field_never_moves_pointer(update, field):
    update.repeat_field = field
    with pytest.raises(SystemExit, match='Duplicate'):
        update()
    assert not update.uploads
