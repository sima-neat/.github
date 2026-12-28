"""The GPU to DevKit connection: messages, tunnel, waiting, and the caller's commands."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import textwrap
import time

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import devkit_link as link  # noqa: E402

KEY = "A" * 43 + "="
WORKFLOW = ROOT / ".github/workflows/vulcan-devkit-link.yml"


class FakeGitHub:
    peer_job = "GPU side (link)"

    def __init__(self, messages=(), finished=False):
        self.messages, self.finished = list(messages), finished

    def peer_finished(self):
        if isinstance(self.finished, Exception):
            raise self.finished
        return self.finished() if callable(self.finished) else self.finished

    def artifact(self, _):
        message = self.messages.pop(0) if self.messages else None
        if isinstance(message, Exception):
            raise message
        return message


def wait(github, timeout=60):
    now = [0.0]
    return link.wait_for(github, "offer", timeout, clock=lambda: now[0],
                         sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))


def test_wait_returns_the_message_even_after_a_network_error():
    assert wait(FakeGitHub([None, ConnectionError("down"), {"offer": "x"}])) == {"offer": "x"}


def test_wait_stops_when_the_other_job_ends_or_never_appears():
    with pytest.raises(SystemExit, match="ended without connecting"):
        wait(FakeGitHub(finished=True))
    with pytest.raises(SystemExit, match="did not connect within 60"):
        wait(FakeGitHub())
    # A message uploaded just before the job ended still counts.
    assert wait(FakeGitHub([{"offer": "x"}], finished=True))


@pytest.mark.parametrize(("name", "found"), [
    ("GPU side (link)", True), ("simulate / GPU side (link)", True), ("a / b (1, x) / GPU side (link)", True),
    ("simulate / GPU side (other)", False), ("simulate / DevKit side (link)", False),
])
def test_the_other_job_is_found_on_any_page_under_any_caller(monkeypatch, name, found):
    for key in ("GITHUB_API_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GH_TOKEN"):
        monkeypatch.setenv(key, "1")
    pages = [[{"name": f"job {i}", "status": "completed"} for i in range(100)], [{"name": name, "status": "completed"}]]
    github = link.GitHub("GPU side (link)")
    monkeypatch.setattr(github, "get", lambda url: json.dumps({"jobs": pages[int(url.rsplit("=", 1)[1]) - 1]}).encode())
    assert github.peer_finished() is found


# --- Messages


@pytest.mark.parametrize("value", [None, "", "short", KEY + "\nPostUp = reboot", "!" * 44, 5])
def test_invalid_keys_are_rejected(value):
    with pytest.raises(SystemExit, match="invalid WireGuard public key"):
        link.public_key(value)


@pytest.mark.parametrize("value", [None, "host.example", "10.0.0.1", "127.0.0.1", "8.8.8.8\nPostUp = reboot"])
def test_invalid_addresses_are_rejected_without_printing_them(value):
    with pytest.raises(SystemExit) as error:
        link.endpoint(value)
    assert value is None or str(value) not in str(error.value)


@pytest.fixture
def devkit_key(tmp_path):
    key = tmp_path / "offer.key"
    link.run("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key))
    return key, link.run("openssl", "pkey", "-in", str(key), "-pubout") + "\n"


def test_only_the_devkit_can_read_the_offer(tmp_path, devkit_key):
    private, public = devkit_key
    longest = json.dumps({"public_key": KEY, "address": "255.255.255.255"})
    sealed = link.encrypt(longest, public, tmp_path)
    assert "255" not in sealed and link.decrypt(sealed, private) == longest
    other = tmp_path / "other.key"
    link.run("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(other))
    for value, key in ((sealed, other), ("not base64!", private), (None, private), ("", private)):
        with pytest.raises(SystemExit, match="could not be decrypted"):
            link.decrypt(value, key)
    for bad in (None, "", "-----BEGIN PUBLIC KEY-----\n"):
        with pytest.raises(SystemExit, match="could not be encrypted"):
            link.encrypt(longest, bad, tmp_path)


@pytest.mark.parametrize("open_link", [False, True])
def test_messages_connect_both_sides_and_do_not_show_the_address(monkeypatch, tmp_path, open_link):
    monkeypatch.setattr(link, "stop", lambda: None)
    monkeypatch.setattr(link, "instance_address", lambda: "8.8.8.8")
    started = []
    monkeypatch.setattr(link, "start", lambda *argv: started.append(argv))
    real_run = link.run

    def run(*argv, data=None, check=True):
        if argv[0] == "openssl":
            return real_run(*argv, data=data, check=check)
        return {("wg", "pubkey"): KEY, ("wg", "genkey"): "private"}.get(argv[:2], "")

    monkeypatch.setattr(link, "run", run)
    monkeypatch.setattr(link, "STATE", tmp_path / "devkit")
    request = link.request(60)
    monkeypatch.setattr(link, "STATE", tmp_path / "gpu")
    offer = link.listen(request, 60, open_link, 600)
    monkeypatch.setattr(link, "STATE", tmp_path / "devkit")
    link.connect(offer, open_link, 600)
    assert started == [(link.GPU_ADDRESS, KEY, None, open_link, 600), (link.DEVKIT_ADDRESS, KEY, "8.8.8.8:51820", open_link, 600)]
    assert set(offer) == {"offer"} and "8.8.8.8" not in json.dumps(offer)
    assert "private" not in json.dumps([request, offer]).lower().replace("begin public", "")


# --- Tunnel


def test_only_the_gpu_side_listens_and_each_side_allows_one_address():
    gpu = link.render_config(link.GPU_ADDRESS, "private", KEY)
    devkit = link.render_config(link.DEVKIT_ADDRESS, "private", KEY, "8.8.8.8:51820")
    assert "ListenPort = 51820" in gpu and "Endpoint" not in gpu and "AllowedIPs = 10.78.0.2/32" in gpu
    assert "ListenPort" not in devkit and "Endpoint = 8.8.8.8:51820" in devkit and "AllowedIPs = 10.78.0.1/32" in devkit


@pytest.mark.parametrize("arguments,rate", [([], "100mbit"), (["--speed-mbit", "600"], "600mbit")])
@pytest.mark.parametrize("command", ["listen", "connect"])
def test_each_side_limits_its_speed_to_what_the_caller_asked_for(monkeypatch, tmp_path, command, arguments, rate):
    message = tmp_path / "message.json"
    message.write_text(json.dumps({"public_key": KEY, "offer": ""}))
    monkeypatch.setattr(link, "STATE", tmp_path)
    (tmp_path / "private.key").write_text("private")
    monkeypatch.setattr(link, "run", lambda *_, **__: "")
    monkeypatch.setattr(link, "prepare", lambda _: KEY)
    monkeypatch.setattr(link, "instance_address", lambda: "8.8.8.8")
    monkeypatch.setattr(link, "encrypt", lambda *_: "")
    monkeypatch.setattr(link, "decrypt", lambda *_: json.dumps({"public_key": KEY, "address": "8.8.8.8"}))
    minutes = ["--max-minutes", "60"] if command == "listen" else []
    monkeypatch.setattr(sys, "argv", ["devkit_link.py", command, str(message), *minutes, *arguments])
    assert link.main() == 0
    assert f" tbf rate {rate} burst " in (tmp_path / "vlink0.conf").read_text()


def test_tunnel_lets_in_only_policy_traffic():
    for address in (link.GPU_ADDRESS, link.DEVKIT_ADDRESS):
        rules = link.firewall_rules(address)
        accepted = [rule for rule in rules if rule[-1] == "ACCEPT"]
        assert len(accepted) == 1 and accepted[0] == rules[-1], "inserted last, so it is checked first"
        assert str(link.POLICY_PORT) in accepted[0]
        assert {(rule[0], rule[1]) for rule in rules if rule[-1] == "DROP"} == {
            ("INPUT", "--in-interface"), ("FORWARD", "--in-interface"), ("FORWARD", "--out-interface")}
    assert "--syn" in link.firewall_rules(link.GPU_ADDRESS)[-1], "the DevKit cannot open connections to the GPU machine"


def test_an_open_link_lets_in_anything_from_the_other_machine_only():
    for address, peer in ((link.GPU_ADDRESS, link.DEVKIT_ADDRESS), (link.DEVKIT_ADDRESS, link.GPU_ADDRESS)):
        rules = link.firewall_rules(address, open_link=True)
        accepted = [rule for rule in rules if rule[-1] == "ACCEPT"]
        assert accepted == [rules[-1]] == [["INPUT", "--in-interface", link.INTERFACE, "--source", peer, "--jump", "ACCEPT"]]
        assert "--protocol" not in accepted[0], "UDP too, in both directions"
        # Still nothing forwarded, and nothing else enters.
        assert rules[:-1] == link.firewall_rules(address)[:-1]


def test_cleanup_removes_the_rules_of_either_kind_of_link():
    for address in (link.GPU_ADDRESS, link.DEVKIT_ADDRESS):
        for open_link in (False, True):
            assert all(rule in link.ALL_FIREWALL_RULES for rule in link.firewall_rules(address, open_link))
    assert len(link.ALL_FIREWALL_RULES) == len({tuple(rule) for rule in link.ALL_FIREWALL_RULES})


@pytest.mark.parametrize("fail", [False, True])
def test_firewall_comes_first_and_a_failure_prevents_the_tunnel(monkeypatch, tmp_path, fail):
    calls = []

    def run(*argv, data=None, check=True):
        calls.append(argv)
        if argv[0] == "iptables" and fail:
            raise SystemExit("iptables failed")
        return "key"

    monkeypatch.setattr(link, "run", run)
    monkeypatch.setattr(link, "STATE", tmp_path)
    (tmp_path / "private.key").write_text("key")
    if fail:
        with pytest.raises(SystemExit):
            link.start(link.GPU_ADDRESS, KEY)
        assert ("wg-quick", "up") not in [call[:2] for call in calls]
    else:
        link.start(link.GPU_ADDRESS, KEY)
        names = [call[0] for call in calls]
        assert max(i for i, name in enumerate(names) if name == "iptables") < names.index("wg-quick")


def test_the_cleanup_timer_exists_before_the_key(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(link, "stop", lambda: None)
    monkeypatch.setattr(link, "STATE", tmp_path / "state")
    monkeypatch.setattr(link, "run", lambda *argv, **_: calls.append(argv[0]) or "key")
    link.prepare(45)
    assert calls == ["systemd-run", "wg", "wg"]
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("removable", [True, False])
def test_rules_and_timer_stay_until_the_tunnel_is_gone(monkeypatch, tmp_path, removable):
    calls = []
    state = tmp_path / "state"
    state.mkdir()
    (state / "vlink0.conf").write_text("key")
    monkeypatch.setattr(link, "STATE", state)
    monkeypatch.setattr(link, "run", lambda *argv, **_: calls.append(argv) or "")
    monkeypatch.setattr(link, "tunnel_exists", lambda: not removable)
    monkeypatch.setattr(link, "wireguard_processes", lambda: [])
    monkeypatch.setattr(link, "remove_firewall", lambda: calls.append(("remove rules",)))
    if removable:
        link.stop()
    else:
        with pytest.raises(SystemExit, match="could not be removed"):
            link.stop()
    assert (("remove rules",) in calls) == removable
    assert any(call[0] == "systemctl" for call in calls) == removable
    assert not state.exists(), "the keys are removed either way"


def test_anything_left_behind_fails_and_keeps_the_timer(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(link, "STATE", tmp_path / "none")
    monkeypatch.setattr(link, "run", lambda *argv, **_: calls.append(argv) or "-A INPUT -i vlink0 -j DROP")
    monkeypatch.setattr(link, "tunnel_exists", lambda: False)
    monkeypatch.setattr(link, "wireguard_processes", lambda: ["12"])
    monkeypatch.setattr(link, "remove_firewall", lambda: None)
    real_check = link.check
    monkeypatch.setattr(link, "check", lambda: real_check(0))
    with pytest.raises(SystemExit, match="wireguard-go process, its firewall rules"):
        link.stop()
    assert not any(call[0] == "systemctl" for call in calls)


def test_timer_tries_again_before_removing_the_rules(tmp_path):
    """Run the real shell command with stand-in tools; the first removal fails."""
    device, log = tmp_path / "vlink0", tmp_path / "log"
    device.touch()
    tools = {
        "ip": f'echo ip >>{log}; [ "$(grep -c ^ip {log})" -ge 2 ] && rm {device}',
        "sleep": f"echo sleep >>{log}",
        "iptables": f"echo iptables >>{log}",
    }
    for name, body in tools.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    command = link.cleanup_command().replace("/sys/class/net/vlink0", str(device)).replace(str(link.STATE), str(tmp_path / "state"))
    subprocess.run(["/bin/sh", "-c", command], env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, check=True, timeout=20)
    assert log.read_text().split() == ["ip", "sleep", "ip"] + ["iptables"] * len(link.ALL_FIREWALL_RULES)


# --- The caller's command


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(link, "server_ready", lambda: True)
    monkeypatch.setattr(link, "handshake_age", lambda: 1.0)
    monkeypatch.setattr(link, "STOP_SECONDS", 1)
    monkeypatch.setattr(link, "POLL_SECONDS", 0.2)
    monkeypatch.setattr(shutil, "which", lambda _: None)  # Never use sudo in a test.
    return monkeypatch


def gone(path):
    """The process whose number is in the file has ended."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(int(path.read_text()), 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def supervise(role, script, finished=False, minutes=1.0, ready=5.0, wait_for_server=True):
    return link.supervise(role, script, FakeGitHub(finished=finished), minutes, ready, wait_for_server)


@pytest.mark.parametrize(("script", "code"), [("true", 0), ("exit 7", 7), ("false | true", 1), ("kill -9 $$", 1)])
def test_the_gpu_command_decides_the_result(connected, script, code):
    assert supervise("gpu", script) == code


def test_the_devkit_serves_until_the_gpu_job_finishes(connected, tmp_path):
    pid = tmp_path / "pid"
    # It ignores the polite signal and has a child of its own.
    script = f"trap '' TERM; sleep 60 & echo $! >{pid}; wait; sleep 60"
    assert supervise("devkit", script, finished=lambda: pid.exists() and bool(pid.read_text())) == 0
    assert gone(pid)


def test_a_devkit_command_that_fails_early_fails_the_job(connected, capsys):
    assert supervise("devkit", "exit 3") == 3
    assert "while the GPU side still needed it" in capsys.readouterr().out


def test_a_devkit_command_may_end_before_the_gpu_side_without_an_error(connected, capsys, tmp_path):
    """The GPU side may still be saving its results, and would fail if the DevKit job ended now."""
    started = time.monotonic()
    assert supervise("devkit", f"touch {tmp_path}/ran", finished=lambda: time.monotonic() - started > 2) == 0
    assert (tmp_path / "ran").exists() and time.monotonic() - started > 2
    assert capsys.readouterr().out.count("ended without an error") == 1
    assert supervise("devkit", "true", minutes=0.02) == 1, "it must not wait longer than the time limit"


def test_a_paid_machine_does_not_wait_for_a_devkit_that_is_gone(connected, capsys):
    started = time.monotonic()
    assert supervise("gpu", "sleep 60", finished=True) == 1
    assert "The other job has finished" in capsys.readouterr().out and time.monotonic() - started < 10


@pytest.mark.parametrize(("role", "age", "minutes", "text"), [
    ("gpu", 300.0, 1.0, "connection to the other machine was lost"),
    ("devkit", 300.0, 1.0, "connection to the other machine was lost"),
    ("gpu", 1.0, 0.01, "time limit was reached"),
    ("devkit", 1.0, 0.01, "time limit was reached"),
])
def test_a_lost_connection_or_the_time_limit_ends_both_commands(connected, capsys, role, age, minutes, text):
    connected.setattr(link, "handshake_age", lambda: age)
    assert supervise(role, "sleep 60", minutes=minutes) == 1
    assert text in capsys.readouterr().out


def test_github_errors_do_not_end_a_command(connected):
    assert supervise("gpu", "sleep 1", finished=ConnectionError("down")) == 0


def test_the_gpu_command_waits_for_the_server(connected, capsys, tmp_path):
    answers = iter([False, True])
    connected.setattr(link, "server_ready", lambda: next(answers))
    assert supervise("gpu", f"touch {tmp_path}/ran") == 0 and (tmp_path / "ran").exists()
    connected.setattr(link, "server_ready", lambda: False)
    assert supervise("gpu", f"touch {tmp_path}/never", ready=0) == 1
    assert supervise("gpu", f"touch {tmp_path}/never", finished=True) == 1
    assert not (tmp_path / "never").exists()
    assert "did not answer on 10.78.0.2:8765" in capsys.readouterr().out


def test_over_an_open_link_the_gpu_command_does_not_wait_for_a_server(connected, tmp_path):
    connected.setattr(link, "server_ready", lambda: False)
    assert supervise("gpu", f"touch {tmp_path}/ran", ready=0, wait_for_server=False) == 0
    assert (tmp_path / "ran").exists()


def test_commands_get_the_address_and_not_the_token(connected, tmp_path):
    connected.setenv("GH_TOKEN", "secret")
    connected.setenv("LINK_COMMAND", "x")
    connected.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.test")
    connected.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "secret")
    assert supervise("gpu", f'env >{tmp_path}/env') == 0
    lines = (tmp_path / "env").read_text().splitlines()
    assert "POLICY_HOST=10.78.0.2" in lines and "POLICY_PORT=8765" in lines
    assert "GPU_HOST=10.78.0.1" in lines and "DEVKIT_HOST=10.78.0.2" in lines
    assert not [line for line in lines if line.startswith(("GH_TOKEN=", "LINK_COMMAND=", "ACTIONS_ID_TOKEN_"))]


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_cancelled_job_ends_the_whole_command_in_time(tmp_path, number):
    """GitHub sends SIGINT and kills the step 7.5 seconds later."""
    pid = tmp_path / "pid"
    program = textwrap.dedent(f"""
        import shutil, sys
        sys.path.insert(0, {str(ROOT / 'scripts')!r})
        import devkit_link as link
        link.server_ready, link.handshake_age = (lambda: True), (lambda: 1.0)
        shutil.which = lambda _: None
        class GitHub:
            peer_job = "x"
            def peer_finished(self): return False
        sys.exit(link.supervise("gpu", "trap '' TERM INT; sleep 60 & echo $! >{pid}; wait; sleep 60", GitHub(), 5, 5))
    """)
    process = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 10
    while not (pid.exists() and pid.read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    started = time.monotonic()
    process.send_signal(number)
    output, _ = process.communicate(timeout=20)
    assert time.monotonic() - started < 7.5
    assert process.returncode == 1 and "cancelled" in output and gone(pid)


# --- Workflow


def resolve(tmp_path, **changes):
    content = WORKFLOW.read_text()
    script = textwrap.dedent(content.split("python3 - <<'PY'\n", 1)[1].split("          PY\n", 1)[0])
    output = tmp_path / "output"
    output.unlink(missing_ok=True)
    values = {"NAME": "link", "VULCAN_ENV": "staging", "CAPACITY": "moderate",
              "DEVKIT_LABELS": '["modalix-som-16gig"]', "TIMEOUT_MINUTES": "30", "SETUP_MINUTES": "20", "SPEED_MBIT": "100", **changes}
    result = subprocess.run([sys.executable, "-c", script], env={**os.environ, **values, "GITHUB_OUTPUT": str(output)},
                            capture_output=True, text=True, check=False)
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
    return result, outputs


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_labels_select_both_machines_in_the_same_environment(tmp_path, environment):
    result, outputs = resolve(tmp_path, VULCAN_ENV=environment)
    assert result.returncode == 0, result.stderr
    assert json.loads(outputs["gpu"]) == ["self-hosted", "linux", "amd64", f"vulcan-{environment}", "gpu", "moderate",
                                          "runner-market-on-demand"]
    assert json.loads(outputs["devkit"]) == ["self-hosted", "Linux", "ARM64", "modalix", f"vulcan-{environment}",
                                             "modalix-som-16gig"]
    # The DevKit may wait 15 minutes for the GPU machine, then runs up to 10 minutes longer than it.
    assert int(outputs["cleanup_minutes"]) > 30 + 15 + 10
    # The job must outlast the longest run of everything in it.
    assert int(outputs["devkit_minutes"]) > 20 + 15 + 75 + 10
    assert int(outputs["prepare_seconds"]) == (20 + 15) * 60


@pytest.mark.parametrize("changes", [
    {"VULCAN_ENV": "dev"}, {"NAME": "Not valid"}, {"NAME": ""}, {"CAPACITY": "a b"}, {"DEVKIT_LABELS": "modalix"},
    {"DEVKIT_LABELS": '["a b"]'}, {"DEVKIT_LABELS": '{"a": 1}'}, {"TIMEOUT_MINUTES": "0"}, {"TIMEOUT_MINUTES": "76"},
    {"TIMEOUT_MINUTES": "nan"}, {"TIMEOUT_MINUTES": "2.5"}, {"SETUP_MINUTES": "0"}, {"SETUP_MINUTES": "61"},
    {"SPEED_MBIT": "0"}, {"SPEED_MBIT": "801"}, {"SPEED_MBIT": "99.5"}, {"SPEED_MBIT": "fast"},
])
def test_bad_inputs_fail_before_a_machine_is_requested(tmp_path, changes):
    result, outputs = resolve(tmp_path, **changes)
    assert result.returncode == 1 and not outputs and "Traceback" not in result.stderr


def test_workflow_keeps_tokens_and_inputs_contained():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    read_only = {"actions": "read", "contents": "read"}
    # The DevKit job gets what the caller grants, which may include `id-token: write` for its setup.
    assert "permissions" not in workflow and "permissions" not in workflow["jobs"]["devkit"]
    assert workflow["jobs"]["resolve"]["permissions"] == {}
    assert workflow["jobs"]["prepared"]["permissions"] == workflow["jobs"]["gpu"]["permissions"] == read_only
    for name in ("devkit", "prepared", "gpu"):
        steps = workflow["jobs"][name]["steps"]
        for step in steps:
            script = step.get("run", "")
            assert "${{" not in script, "an input inside a shell script could run as code"
            reads_run = "devkit_link.py wait" in script or "devkit_link.py run" in script or "SETUP_COMMAND" in script
            assert ("GH_TOKEN" in step.get("env", {})) == reads_run, step
            if "actions/checkout@" in step.get("uses", ""):
                assert step["with"]["persist-credentials"] is False
        if name != "prepared":
            assert steps[-1]["if"] == "always()" and steps[-1]["run"].endswith("devkit_link.py stop")


def test_each_side_waits_for_the_other_by_its_real_name():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert jobs["gpu"]["env"]["PEER_JOB"] == jobs["devkit"]["name"]
    assert jobs["devkit"]["env"]["PEER_JOB"] == jobs["gpu"]["name"]
    assert jobs["prepared"]["steps"][-1]["env"]["PEER_JOB"] == jobs["devkit"]["name"]


def test_outputs_are_the_names_that_were_uploaded():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    outputs = workflow[True]["workflow_call"]["outputs"]  # YAML reads the key `on` as true.
    names = set()
    for side, files in (("gpu", "artifact_path"), ("devkit", "devkit_artifact_path")):
        job = workflow["jobs"][side]
        (upload,) = [step for step in job["steps"] if step.get("id") == "artifact"]
        assert upload["if"] == f"always() && inputs.{files} != ''" and upload["with"]["path"] == f"${{{{ inputs.{files} }}}}"
        assert upload["with"]["name"] == "${{ env.RESULT }}" and "github.run_attempt" in job["env"]["RESULT"]
        assert job["outputs"]["artifact"] == "${{ steps.artifact.outputs.artifact-id && env.RESULT || '' }}"
        assert outputs[f"{side}_artifact"]["value"] == f"${{{{ jobs.{side}.outputs.artifact }}}}"
        names.add(job["env"]["RESULT"])
    assert len(names) == 2


def test_only_the_devkit_job_uses_the_callers_environment():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert {name: job["environment"] for name, job in jobs.items() if "environment" in job} == {
        "devkit": "${{ inputs.devkit_environment }}"}


def test_the_gpu_machine_starts_only_after_the_setup():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert "prepared" in jobs["gpu"]["needs"] and "if" not in jobs["gpu"]
    assert all(step["if"] == "inputs.devkit_setup != ''" for step in jobs["prepared"]["steps"])
    names = [step.get("name") for step in jobs["devkit"]["steps"]]
    # What the setup makes must be there for the command, so no checkout may come between them.
    assert names.index("Check that this DevKit can create a tunnel") < names.index("Prepare the DevKit")
    assert names.index("Prepare the DevKit") < names.index("Ask for a connection")
    after = jobs["devkit"]["steps"][names.index("Prepare the DevKit"):]
    assert not [step for step in after if "checkout" in step.get("uses", "")]
    assert jobs["devkit"]["steps"][names.index("Prepare the DevKit")]["timeout-minutes"] == "${{ inputs.setup_minutes }}"


def test_both_sides_and_the_gpu_command_get_the_same_open_link_setting():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    setting = dict(workflow[True]["workflow_call"]["inputs"]["open_link"])
    assert setting.pop("description") and setting == {"required": False, "default": False, "type": "boolean"}
    steps = {step.get("name"): step for job in ("devkit", "gpu") for step in workflow["jobs"][job]["steps"]}
    for name, command in (("Connect to the GPU machine", "connect"), ("Start the tunnel", "listen"),
                          ("Run the GPU command", "run --role gpu")):
        step = steps[name]
        assert step["env"]["OPEN_LINK"] == "${{ inputs.open_link }}"
        assert 'if [[ "${OPEN_LINK}" == true ]]; then open=(--open-link); fi' in step["run"]
        # Join continued lines, so that the whole command counts, and only that command.
        (line,) = [line for line in step["run"].replace("\\\n", " ").splitlines() if f"devkit_link.py {command}" in line]
        assert '"${open[@]}"' in line, name


@pytest.mark.parametrize("value,expected", [("true", ["--open-link"]), ("false", [])])
def test_the_open_link_flag_is_passed_only_when_on(tmp_path, value, expected):
    script = 'open=()\nif [[ "${OPEN_LINK}" == true ]]; then open=(--open-link); fi\nprintf "%s\\n" "${open[@]}"'
    result = subprocess.run(["bash", "-eo", "pipefail", "-c", script], env={"OPEN_LINK": value, "PATH": os.environ["PATH"]},
                            capture_output=True, text=True, check=True)
    assert [line for line in result.stdout.splitlines() if line] == expected


@pytest.mark.parametrize("value,expected", [("100", "100"), ("600", "600"), ("6e2", "600"), ("800", "800")])
def test_the_speed_is_a_whole_number_of_mbit(tmp_path, value, expected):
    result, outputs = resolve(tmp_path, SPEED_MBIT=value)
    assert result.returncode == 0 and outputs["speed_mbit"] == expected


def test_both_sides_get_the_checked_speed():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    setting = dict(workflow[True]["workflow_call"]["inputs"]["speed_mbit"])
    assert setting.pop("description") and setting == {"required": False, "default": link.SPEED_MBIT, "type": "number"}
    steps = {step.get("name"): step for job in ("devkit", "gpu") for step in workflow["jobs"][job]["steps"]}
    for name, command in (("Connect to the GPU machine", "connect"), ("Start the tunnel", "listen")):
        step = steps[name]
        assert step["env"]["SPEED_MBIT"] == "${{ needs.resolve.outputs.speed_mbit }}"
        (line,) = [line for line in step["run"].replace("\\\n", " ").splitlines() if f"devkit_link.py {command}" in line]
        assert '--speed-mbit "${SPEED_MBIT}"' in line, name
