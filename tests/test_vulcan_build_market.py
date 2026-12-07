import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/vulcan-build.yml"


def resolve(tmp_path, market, profile="sdk"):
    content = WORKFLOW.read_text()
    script = textwrap.dedent(content.split("python3 - <<'PY'\n", 1)[1].split("          PY\n", 1)[0])
    output = tmp_path / "output"
    env = dict(os.environ, RUNNER_PROFILE=profile, ARCHITECTURE="arm64", CAPACITY="default",
               MARKET=market, VULCAN_ENV="stg", SDK_CACHE="sdk-latest", CACHE="", GITHUB_OUTPUT=str(output))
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
