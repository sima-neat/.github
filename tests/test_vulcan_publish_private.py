"""Run the publish step of vulcan-publish-private.yml against a stand-in for S3."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/vulcan-publish-private.yml").read_text(encoding="utf-8"))
JOB = WORKFLOW["jobs"]["publish"]
STEP = next(step for step in JOB["steps"] if step.get("id") == "publish")
SCRIPT = STEP["run"].split("<<'PY'\n", 1)[1].rsplit("PY", 1)[0]
OLD, NEW = "a" * 40, "b" * 40

# The rules of the publisher roles: files are only added, pointers can change, nothing is listed.
AWS = f"""#!{sys.executable}
import os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
option = lambda name: args[args.index(name) + 1]
key = option("--key")
path = Path(os.environ["FAKE_S3"], key)
def fail(code):
    sys.exit(f"An error occurred ({{code}}) when calling the operation: refused")
if os.environ.get("REFUSE"):
    fail("AccessDenied")
if args[1] == "put-object":
    # The bucket policy refuses a write without KMS encryption.
    if "--server-side-encryption" not in args or option("--server-side-encryption") != "aws:kms":
        fail("AccessDenied")
    if option("--ssekms-key-id") != "alias/" + option("--bucket"):
        fail("AccessDenied")
    add_only = "--if-none-match" in args
    if not add_only and path.name not in ("latest.tag", "manifest.json"):
        fail("AccessDenied")
    if add_only and path.exists():
        fail("PreconditionFailed")
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(option("--body"), path)
elif path.exists():
    shutil.copy(path, args[args.index("--key") + 2])
else:
    fail("AccessDenied")
"""
GH = f"""#!{sys.executable}
import os, sys
status = os.environ.get("COMPARE", "ahead")
if status == "error":
    sys.exit("HTTP 404")
print(status)
"""


@pytest.fixture
def publish(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in (("aws", AWS), ("gh", GH)):
        (tools / name).write_text(text, encoding="utf-8")
        (tools / name).chmod(0o755)

    def run(files, commit=NEW, ref="refs/heads/develop", **extra):
        build = tmp_path / "build"
        subprocess.run(["rm", "-rf", str(build)], check=True)
        build.mkdir()
        for name, text in files.items():
            (build / name).write_text(text, encoding="utf-8")
        env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "FAKE_S3": str(tmp_path / "s3"),
               "BUCKET": "bucket", "FOLDER": "products/widget", "FILES": "*", "FILE_COUNT": "0",
               "GITHUB_REPOSITORY": "org/widget", "GITHUB_SHA": commit, "GITHUB_REF": ref, "GITHUB_RUN_ID": "1",
               "GITHUB_REF_NAME": ref.split("/", 2)[2],
               "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "GITHUB_OUTPUT": str(tmp_path / "output"), **extra}
        return subprocess.run([sys.executable, "-c", SCRIPT], cwd=tmp_path, env=env, capture_output=True, text=True)

    run.root = tmp_path / "s3/products/widget"
    run.output = tmp_path / "output"
    return run


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_a_build_is_added_with_a_manifest_and_becomes_the_latest(publish):
    result = publish({"one.deb": "1", "two.txt": "2"})
    assert result.returncode == 0, result.stderr
    target = publish.root / "develop" / NEW[:12]
    assert sorted(path.name for path in target.iterdir()) == ["manifest.json", "one.deb", "two.txt"]
    manifest = json.loads((target / "manifest.json").read_text())
    assert manifest["commit"] == NEW and manifest["branch"] == "develop"
    assert {item["path"]: item["sha256"] for item in manifest["artifacts"]} == {"one.deb": sha256("1"), "two.txt": sha256("2")}
    assert (publish.root / "develop/latest.tag").read_text() == NEW[:12] + "\n"
    assert publish.output.read_text() == f"path=s3://bucket/products/widget/develop/{NEW[:12]}/\n"


def test_a_published_file_stays_and_the_manifest_describes_it(publish):
    publish({"one.deb": "first"})
    result = publish({"one.deb": "second"})
    assert result.returncode == 0 and "::warning::" in result.stdout
    target = publish.root / "develop" / NEW[:12]
    assert (target / "one.deb").read_text() == "first"
    assert json.loads((target / "manifest.json").read_text())["artifacts"][0]["sha256"] == sha256("first")


@pytest.mark.parametrize("compare,latest", [("behind", NEW), ("ahead", OLD), ("diverged", OLD), ("error", OLD)])
def test_only_an_older_commit_does_not_become_the_latest(publish, compare, latest):
    publish({"one.deb": "1"})
    assert publish({"one.deb": "0"}, commit=OLD, COMPARE=compare).returncode == 0
    assert (publish.root / "develop" / OLD[:12] / "one.deb").exists()
    assert (publish.root / "develop/latest.tag").read_text().strip() == latest[:12]


@pytest.mark.parametrize("ref,folder", [("refs/heads/feat/x", "feat%2Fx"), ("refs/tags/v1.2.0", "v1.2.0")])
def test_the_branch_or_tag_names_the_folder(publish, ref, folder):
    assert publish({"one.deb": "1"}, ref=ref).returncode == 0
    assert (publish.root / folder / NEW[:12] / "one.deb").exists()


@pytest.mark.parametrize("files,extra,message", [
    ({}, {}, "Expected at least 1"),
    ({"one.deb": "1", "two.deb": "2"}, {"FILES": "*.deb", "FILE_COUNT": "1"}, "Expected 1 file"),
    ({"manifest.json": "{}"}, {}, "cannot contain one"),
    ({"one.deb": "1"}, {"ref": "refs/pull/1/merge"}, "not a pull request"),
    ({"one.deb": "1"}, {"FOLDER": "../other"}, "Not a valid folder"),
    ({"one.deb": "1"}, {"FOLDER": "products/"}, "Not a valid folder"),
    ({"one.deb": "1"}, {"REFUSE": "1"}, "AccessDenied"),
])
def test_a_wrong_build_or_a_refused_upload_fails(publish, files, extra, message):
    result = publish(files, **extra)
    assert result.returncode != 0 and message in result.stderr
    assert not publish.root.exists()


def test_the_job_keeps_the_identity_that_the_role_checks():
    assert "environment" not in JOB
    assert WORKFLOW["permissions"] == {"contents": "read", "id-token": "write"}
    assert "${{" not in STEP["run"]
