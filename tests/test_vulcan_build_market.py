import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/vulcan-build.yml"


def resolve(tmp_path, market, profile="sdk", architecture="arm64", capacity="default", vulcan_env="stg"):
    content = WORKFLOW.read_text()
    script = textwrap.dedent(content.split("python3 - <<'PY'\n", 1)[1].split("          PY\n", 1)[0])
    output = tmp_path / "output"
    env = dict(os.environ, RUNNER_PROFILE=profile, ARCHITECTURE=architecture, CAPACITY=capacity,
               MARKET=market, VULCAN_ENV=vulcan_env, SDK_CACHE="sdk-latest", CACHE="", GITHUB_OUTPUT=str(output))
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    labels = None
    if output.exists():
        labels = json.loads(next(line.removeprefix("labels=") for line in output.read_text().splitlines()
                                 if line.startswith("labels=")))
    return result, labels


def test_omitted_market_preserves_sdk_labels(tmp_path):
    result, labels = resolve(tmp_path, "")
    assert result.returncode == 0, result.stderr
    assert labels == ["self-hosted", "linux", "arm64", "vulcan-stg", "sdk-build", "sdk-latest", "default"]


@pytest.mark.parametrize("market", ["spot", "on-demand"])
@pytest.mark.parametrize("profile", ["sdk", "ubuntu", "ros2", "model-compiler"])
def test_explicit_market_adds_exact_selector(tmp_path, market, profile):
    result, labels = resolve(tmp_path, market, profile)
    assert result.returncode == 0, result.stderr
    assert [label for label in labels if label.startswith("runner-market-")] == [f"runner-market-{market}"]


def test_invalid_market_fails_before_queueing_job(tmp_path):
    result, labels = resolve(tmp_path, "on-demand,spot")
    assert result.returncode != 0
    assert "Unsupported market" in result.stderr
    assert labels is None


@pytest.mark.parametrize("market", ["", "on-demand"])
@pytest.mark.parametrize("vulcan_env", ["stg", "staging"])
def test_gpu_profile_emits_gpu_labels(tmp_path, market, vulcan_env):
    result, labels = resolve(tmp_path, market, "gpu", "amd64", "moderate", vulcan_env)
    assert result.returncode == 0, result.stderr
    expected = ["self-hosted", "linux", "amd64", f"vulcan-{vulcan_env}", "gpu", "moderate"]
    assert labels == expected + ([f"runner-market-{market}"] if market else [])


@pytest.mark.parametrize("profile,architecture,vulcan_env,error", [
    ("gpu", "arm64", "stg", "supports only amd64"),
    ("gpu", "amd64", "dev", "available only in staging, not dev"),
    ("gpu", "amd64", "production", "available only in staging, not production"),
    ("qat", "amd64", "stg", "Unsupported runner_profile: qat"),
])
def test_unserved_gpu_requests_fail_before_queueing(tmp_path, profile, architecture, vulcan_env, error):
    result, labels = resolve(tmp_path, "", profile, architecture, vulcan_env=vulcan_env)
    assert result.returncode != 0
    assert error in result.stderr
    assert labels is None
