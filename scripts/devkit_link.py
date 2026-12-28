#!/usr/bin/env python3
"""Connect a GPU runner to a DevKit with WireGuard for the length of one workflow run.

Used by .github/workflows/vulcan-devkit-link.yml; see docs/vulcan-devkit-link.md. The two
jobs exchange one message each, as artifacts of their run. Private keys never leave the
machine that made them.

  DevKit job: request -> upload request                  -> wait for offer -> connect -> run -> stop
  GPU job:    wait for request -> listen -> upload offer -> handshake                 -> run -> stop

In a public repository others can download artifacts, so the offer is encrypted for the
DevKit: it holds the GPU machine's address. `request`, `listen`, `connect`, `handshake` and
`stop` need root. Standard library only, because a DevKit has no extra packages.
"""

from __future__ import annotations

import argparse
import base64
import io
import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

INTERFACE = "vlink0"
PORT = 51820
# Separate from the addresses that Kerrigan's SDK connection uses on a DevKit.
GPU_ADDRESS = "10.78.0.1"
DEVKIT_ADDRESS = "10.78.0.2"
POLICY_PORT = 8765
SPEED_MBIT = 100  # Protects the lab's uplink, which an appliance's DevKits share. A caller may ask for more.
STATE = Path("/run/vulcan-devkit-link")
CLEANUP_UNIT = "vulcan-devkit-link-cleanup"
LINK_LOST_SECONDS = 240  # WireGuard renews a live connection about every two minutes.
POLL_SECONDS = 10
STOP_SECONDS = 5  # A cancelled step is killed after 7.5 seconds.
RSA = ("-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256")


def run(*argv: str, data: str | None = None, check: bool = True) -> str:
    result = subprocess.run(argv, input=data, text=True, capture_output=True, check=False)
    if check and result.returncode:
        # Name the command only: its input may be a private key.
        raise SystemExit(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed: {result.stderr.strip()}")
    return result.stdout.strip()


# --- Messages -------------------------------------------------------------------------


def public_key(value: object) -> str:
    """Reject anything that could add lines to the WireGuard configuration."""
    try:
        if isinstance(value, str) and len(value) == 44 and len(base64.b64decode(value, validate=True)) == 32:
            return value
    except ValueError:
        pass
    raise SystemExit("The other side sent an invalid WireGuard public key")


def endpoint(value: object) -> str:
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise SystemExit("The other side sent an invalid address") from None
    if not address.is_global:
        raise SystemExit("The other side's address is not public")  # Never print it: the log may be public.
    return f"{address}:{PORT}"


def encrypt(text: str, encryption_key: object, folder: Path) -> str:
    """Encrypt for the DevKit's one-time RSA key. `text` is at most 190 bytes."""
    key = folder / "devkit.pub"
    key.write_text(encryption_key if isinstance(encryption_key, str) else "")
    result = subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", str(key), *RSA],
                            input=text.encode(), capture_output=True, check=False)
    if result.returncode:
        raise SystemExit("The offer could not be encrypted with the DevKit's key")
    return base64.b64encode(result.stdout).decode()


def decrypt(value: object, key: Path) -> str:
    try:
        data = base64.b64decode(value if isinstance(value, str) else "", validate=True)
    except ValueError:
        data = b""
    result = subprocess.run(["openssl", "pkeyutl", "-decrypt", "-inkey", str(key), *RSA],
                            input=data, capture_output=True, check=False)
    if result.returncode:
        raise SystemExit("The GPU side's offer could not be decrypted")
    return result.stdout.decode()


def instance_address() -> str:
    """This EC2 instance's public address."""
    base = "http://169.254.169.254/latest"
    token = urllib.request.Request(
        f"{base}/api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}
    )
    with urllib.request.urlopen(token, timeout=5) as response:
        headers = {"X-aws-ec2-metadata-token": response.read().decode()}
    request = urllib.request.Request(f"{base}/meta-data/public-ipv4", headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read().decode()


# --- Tunnel ---------------------------------------------------------------------------


def render_config(address: str, private_key: str, peer_key: str, peer_endpoint: str | None = None,
                  speed_mbit: int = SPEED_MBIT) -> str:
    lines = ["[Interface]", f"Address = {address}/30", f"PrivateKey = {private_key}", "MTU = 1420"]
    if peer_endpoint is None:
        lines.append(f"ListenPort = {PORT}")
    lines += [
        f"PostUp = tc qdisc replace dev %i root tbf rate {speed_mbit}mbit burst 1mb latency 50ms || true",
        "",
        "[Peer]",
        f"PublicKey = {public_key(peer_key)}",
        f"AllowedIPs = {DEVKIT_ADDRESS if address == GPU_ADDRESS else GPU_ADDRESS}/32",
    ]
    if peer_endpoint is not None:
        lines += [f"Endpoint = {peer_endpoint}", "PersistentKeepalive = 25"]
    return "\n".join(lines) + "\n"


def firewall_rules(address: str, open_link: bool = False) -> list[list[str]]:
    """What may enter from the tunnel. By default: requests to the policy on the DevKit,
    and their replies on the GPU machine. With an open link: anything from the other
    machine, TCP or UDP, in both directions. Never anything forwarded through it."""
    peer = GPU_ADDRESS if address == DEVKIT_ADDRESS else DEVKIT_ADDRESS
    if open_link:
        allowed = ["--source", peer]
    elif address == DEVKIT_ADDRESS:
        allowed = ["--protocol", "tcp", "--source", peer, "--destination-port", str(POLICY_PORT)]
    else:
        allowed = ["--protocol", "tcp", "--source", peer, "--source-port", str(POLICY_PORT), "!", "--syn"]
    return [
        ["FORWARD", "--out-interface", INTERFACE, "--jump", "DROP"],
        ["FORWARD", "--in-interface", INTERFACE, "--jump", "DROP"],
        ["INPUT", "--in-interface", INTERFACE, "--jump", "DROP"],
        # Added last, so it comes before the rule that drops the rest.
        ["INPUT", "--in-interface", INTERFACE, *allowed, "--jump", "ACCEPT"],
    ]


# Cleanup removes every rule either side may have added, open or not.
ALL_FIREWALL_RULES = list(map(list, dict.fromkeys(
    tuple(rule) for address in (GPU_ADDRESS, DEVKIT_ADDRESS) for open_link in (False, True)
    for rule in firewall_rules(address, open_link))))


def remove_firewall() -> None:
    for rule in ALL_FIREWALL_RULES:
        while subprocess.run(["iptables", "--wait", "--delete", *rule], capture_output=True, check=False).returncode == 0:
            pass


def tunnel_exists() -> bool:
    return Path(f"/sys/class/net/{INTERFACE}").exists()


def wireguard_processes() -> list[str]:
    """`wireguard-go` serving this tunnel. The DevKit kernel has no WireGuard of its own."""
    found = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = path.read_bytes().decode(errors="replace").split("\0")
        except OSError:
            continue  # The process ended.
        if Path(argv[0]).name == "wireguard-go" and INTERFACE in argv[1:]:
            found.append(path.parent.name)
    return found


def leftovers() -> list[str]:
    """What is still on this machine from a tunnel. Needs root."""
    found = {
        "the tunnel": tunnel_exists(),
        "its wireguard-go process": bool(wireguard_processes()),
        "its private key": STATE.exists(),
        "its firewall rules": INTERFACE in run("iptables", "--wait", "--list-rules"),
    }
    return [name for name, left in found.items() if left]


def check(timeout: float = 5) -> None:
    """Fail unless everything is gone. `wireguard-go` ends just after its tunnel."""
    deadline = time.monotonic() + timeout
    while left := leftovers():
        if time.monotonic() >= deadline:
            raise SystemExit(f"Still on this machine: {', '.join(left)}")
        time.sleep(1)


def stop() -> None:
    """Remove the tunnel and its keys. Safe to repeat.

    The firewall rules and the cleanup timer stay until the tunnel is gone, so a tunnel
    that cannot be removed is still restricted and is tried again later.
    """
    config = STATE / f"{INTERFACE}.conf"
    if config.exists():
        run("wg-quick", "down", str(config), check=False)
    run("ip", "link", "delete", INTERFACE, check=False)
    shutil.rmtree(STATE, ignore_errors=True)
    if tunnel_exists():
        raise SystemExit(f"{INTERFACE} could not be removed. Its firewall rules stay, and the cleanup timer will try again.")
    remove_firewall()
    check()
    for kind in ("timer", "service"):  # The service too: it may be trying again right now.
        run("systemctl", "stop", f"{CLEANUP_UNIT}.{kind}", check=False)


def cleanup_command() -> str:
    """Try until the tunnel is gone, and only then remove the rules that restrict it."""
    rules = "".join(f"iptables --wait --delete {' '.join(rule)}; " for rule in ALL_FIREWALL_RULES)
    return (
        f"rm -rf {STATE}; "
        f"while [ -e /sys/class/net/{INTERFACE} ]; do ip link delete {INTERFACE} || sleep 30; done; "
        f"{rules}true"
    )


def prepare(minutes: int) -> str:
    """Create this machine's key and return its public half."""
    stop()  # A killed job may have left a tunnel behind.
    STATE.mkdir(mode=0o700)
    # Remove everything even if the job is killed before its cleanup step.
    run("systemd-run", f"--unit={CLEANUP_UNIT}", f"--on-active={minutes}m", "--collect", "/bin/sh", "-c", cleanup_command())
    private_key = run("wg", "genkey")
    (STATE / "private.key").write_text(private_key)  # The folder is readable by root only.
    return run("wg", "pubkey", data=private_key + "\n")


def start(address: str, peer_key: str, peer_endpoint: str | None = None, open_link: bool = False,
          speed_mbit: int = SPEED_MBIT) -> None:
    config = STATE / f"{INTERFACE}.conf"
    config.touch(mode=0o600)
    config.write_text(render_config(address, (STATE / "private.key").read_text(), peer_key, peer_endpoint, speed_mbit))
    # Before the tunnel exists, so that it is never open. A failure here ends the job.
    for rule in firewall_rules(address, open_link):
        run("iptables", "--wait", "--insert", *rule)
    run("wg-quick", "up", str(config))


def request(minutes: int) -> dict[str, str]:
    """DevKit: what the GPU side needs to let this machine in and to encrypt its answer."""
    own_key = prepare(minutes)
    run("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(STATE / "offer.key"))
    return {"public_key": own_key, "encryption_key": run("openssl", "pkey", "-in", str(STATE / "offer.key"), "-pubout") + "\n"}


def listen(message: dict[str, str], minutes: int, open_link: bool = False, speed_mbit: int = SPEED_MBIT) -> dict[str, str]:
    """GPU: start the tunnel for the DevKit in the request, and say where it is."""
    peer_key = public_key(message.get("public_key"))
    address = instance_address()
    own_key = prepare(minutes)
    offer = encrypt(json.dumps({"public_key": own_key, "address": address}), message.get("encryption_key"), STATE)
    start(GPU_ADDRESS, peer_key, None, open_link, speed_mbit)
    return {"offer": offer}


def connect(message: dict[str, str], open_link: bool = False, speed_mbit: int = SPEED_MBIT) -> None:
    """DevKit: connect to the GPU machine in the offer."""
    offer = json.loads(decrypt(message.get("offer"), STATE / "offer.key"))
    start(DEVKIT_ADDRESS, public_key(offer.get("public_key")), endpoint(offer.get("address")), open_link, speed_mbit)


def handshake_age() -> float | None:
    """Seconds since the last handshake, or None before the first one."""
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    fields = run(*sudo, "wg", "show", INTERFACE, "latest-handshakes", check=False).split()
    latest = int(fields[-1]) if fields else 0
    return time.time() - latest if latest else None


def wait_for_handshake(timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while handshake_age() is None:
        if time.monotonic() >= deadline:
            raise SystemExit(f"The DevKit did not connect within {timeout:.0f} seconds. Check that both networks allow UDP {PORT}.")
        time.sleep(1)
    print("The DevKit is connected")


# --- The other job --------------------------------------------------------------------


class GitHub:
    """Reads this workflow run. Needs `actions: read` and GH_TOKEN."""

    def __init__(self, peer_job: str) -> None:
        self.run = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        self.attempt = os.environ["GITHUB_RUN_ATTEMPT"]
        self.token = os.environ["GH_TOKEN"]
        self.peer_job = peer_job

    def get(self, url: str) -> bytes:
        # curl drops the token when GitHub redirects a download to storage. The
        # token goes through stdin so that it is not visible in the process list.
        header = f'header = "Authorization: Bearer {self.token}"\n'
        result = subprocess.run(
            ["curl", "-fsSL", "--retry", "3", "--max-time", "30", "--config", "-", url],
            input=header.encode(), capture_output=True, check=False,
        )
        if result.returncode:
            raise ConnectionError(result.stderr.decode().strip())
        return result.stdout

    def artifact(self, name: str) -> dict[str, str] | None:
        listing = json.loads(self.get(f"{self.run}/artifacts?name={urllib.parse.quote(name)}"))
        found = [item for item in listing["artifacts"] if not item["expired"]]
        if not found:
            return None
        with zipfile.ZipFile(io.BytesIO(self.get(found[0]["archive_download_url"]))) as archive:
            return json.loads(archive.read(archive.namelist()[0]))

    def peer_finished(self) -> bool:
        """GitHub puts the names of the calling jobs in front: `caller / GPU side (name)`."""
        page = 1
        while True:
            jobs = json.loads(self.get(f"{self.run}/attempts/{self.attempt}/jobs?per_page=100&page={page}"))["jobs"]
            for job in jobs:
                if job["name"].split(" / ")[-1] == self.peer_job:
                    return job["status"] == "completed"
            if len(jobs) < 100:
                return False
            page += 1


def wait_for(github: GitHub, name: str, timeout: float, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Wait for the other job's message. Stop early if that job has ended."""
    deadline = clock() + timeout
    while clock() < deadline:
        try:
            finished = github.peer_finished()
            if (message := github.artifact(name)) is not None:
                return message
            if finished:
                raise SystemExit(f"The job '{github.peer_job}' ended without connecting")
        except ConnectionError as error:
            print(f"GitHub did not answer, trying again: {error}", file=sys.stderr)
        sleep(5)
    raise SystemExit(f"The job '{github.peer_job}' did not connect within {timeout:.0f} seconds")


# --- The caller's command -------------------------------------------------------------

# Credentials are for the caller's setup only.
HIDDEN = ("GH_TOKEN", "LINK_COMMAND", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")


class Command:
    """The caller's command in its own process group, so that all of it can be ended."""

    def __init__(self, script: str) -> None:
        environment = {key: value for key, value in os.environ.items() if key not in HIDDEN}
        environment.update(POLICY_HOST=DEVKIT_ADDRESS, POLICY_PORT=str(POLICY_PORT),
                           GPU_HOST=GPU_ADDRESS, DEVKIT_HOST=DEVKIT_ADDRESS)
        self.process = subprocess.Popen(["bash", "-eo", "pipefail", "-c", script], env=environment, start_new_session=True)

    def alive(self) -> bool:
        self.process.poll()  # Collect the shell, or its group would always count as alive.
        try:
            os.killpg(self.process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass  # Only processes of another user are left, such as ones started with sudo.
        return True

    def signal(self, number: signal.Signals) -> None:
        try:
            os.killpg(self.process.pid, number)
        except (ProcessLookupError, PermissionError):
            pass
        if self.alive() and os.geteuid() and shutil.which("sudo"):  # Also reach processes started with sudo.
            run("sudo", "-n", "kill", f"-{number.name[3:]}", "--", f"-{self.process.pid}", check=False)

    def stop(self) -> None:
        self.signal(signal.SIGTERM)
        deadline = time.monotonic() + STOP_SECONDS
        while self.alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        if self.alive():
            self.signal(signal.SIGKILL)


def server_ready() -> bool:
    try:
        socket.create_connection((DEVKIT_ADDRESS, POLICY_PORT), timeout=5).close()
        return True
    except OSError:
        return False


class Watch:
    """Says when a command must end: the other job ended, the tunnel is lost or time is up."""

    def __init__(self, github: GitHub, minutes: float) -> None:
        self.github, self.started, self.limit = github, time.monotonic(), minutes * 60
        self.next_check = 0.0

    def reason(self) -> str | None:
        now = time.monotonic()
        if now - self.started > self.limit:
            return "time"
        if now < self.next_check:
            return None
        self.next_check = now + POLL_SECONDS
        try:
            if self.github.peer_finished():
                return "finished"
        except ConnectionError as error:
            print(f"GitHub did not answer, trying again: {error}", file=sys.stderr, flush=True)
        age = handshake_age()
        if (now - self.started if age is None else age) > LINK_LOST_SECONDS:
            return "lost"
        return None


REASONS = {
    "finished": "The other job has finished",
    "lost": "The connection to the other machine was lost",
    "time": "The time limit was reached",
}


def supervise(role: str, script: str, github: GitHub, minutes: float, ready_seconds: float,
              wait_for_server: bool = True) -> int:
    """Run the caller's command and end it when there is nothing left for it to do.

    The GPU side decides the result: its command must succeed. The DevKit side serves
    until the GPU job finishes. Its command may end before that only without an error.
    Over an open link the GPU command starts at once: the two commands find each other.
    """
    watch = Watch(github, minutes)
    if role == "gpu" and wait_for_server:
        while not server_ready():
            if reason := watch.reason():
                print(f"::error::{REASONS[reason]} before the policy server answered", flush=True)
                return 1
            if time.monotonic() - watch.started > ready_seconds:
                print(f"::error::The policy server did not answer on {DEVKIT_ADDRESS}:{POLICY_PORT} within {ready_seconds:.0f} seconds", flush=True)
                return 1
            time.sleep(1)
        print("The policy server is ready", flush=True)

    def interrupted(number: int, _frame: object) -> None:
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, interrupted) for number in (signal.SIGINT, signal.SIGTERM)}
    command = Command(script)
    try:
        ended = False
        while (code := command.process.poll()) is None or (role == "devkit" and code == 0):
            if code == 0 and not ended:
                ended = True
                print("The DevKit command ended without an error. Keeping the connection until the GPU side ends.", flush=True)
            if reason := watch.reason():
                expected = role == "devkit" and reason == "finished"
                print(f"{'' if expected else '::error::'}{REASONS[reason]}. Stopping the command.", flush=True)
                return 0 if expected else 1
            time.sleep(0.5)
        if role == "gpu":
            return code if code >= 0 else 1
        try:
            if github.peer_finished():  # It noticed the end itself.
                return 0
        except ConnectionError:
            pass
        print(f"::error::The DevKit command ended with code {code} while the GPU side still needed it", flush=True)
        return code if code > 0 else 1
    except KeyboardInterrupt:
        print("The job was cancelled. Stopping the command.", flush=True)
        return 1
    finally:
        command.stop()
        for number, handler in previous.items():
            signal.signal(number, handler)


# --- Command line ---------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("request", help="DevKit: create keys and print the request")
    serve = commands.add_parser("listen", help="GPU: start the tunnel and print the offer")
    serve.add_argument("request", type=Path)
    for command in (ask, serve):
        command.add_argument("--max-minutes", type=int, required=True, help="remove the tunnel after this long")
    join = commands.add_parser("connect", help="DevKit: connect to the offer")
    join.add_argument("offer", type=Path)
    shake = commands.add_parser("handshake", help="GPU: wait until the DevKit is connected")
    shake.add_argument("--timeout", type=float, default=180)
    wait = commands.add_parser("wait", help="wait for the other job's message and print it")
    wait.add_argument("--artifact", required=True)
    wait.add_argument("--timeout", type=float, default=900)
    execute = commands.add_parser("run", help="run LINK_COMMAND until it ends or is no longer needed")
    execute.add_argument("--role", choices=("gpu", "devkit"), required=True)
    execute.add_argument("--max-minutes", type=float, required=True)
    execute.add_argument("--ready-seconds", type=float, default=300)
    for command in (serve, join, execute):
        command.add_argument("--open-link", action="store_true", help="let all traffic between the two machines through")
    for command in (serve, join):
        command.add_argument("--speed-mbit", type=int, default=SPEED_MBIT, help="limit what this machine sends, in Mbit/s")
    for command in (wait, execute):
        command.add_argument("--peer-job", required=True)
    commands.add_parser("stop", help="remove the tunnel and its keys")
    args = parser.parse_args()

    if args.command == "request":
        print(json.dumps(request(args.max_minutes)))
    elif args.command == "listen":
        print(json.dumps(listen(json.loads(args.request.read_text()), args.max_minutes, args.open_link, args.speed_mbit)))
    elif args.command == "connect":
        connect(json.loads(args.offer.read_text()), args.open_link, args.speed_mbit)
    elif args.command == "handshake":
        wait_for_handshake(args.timeout)
    elif args.command == "wait":
        print(json.dumps(wait_for(GitHub(args.peer_job), args.artifact, args.timeout)))
    elif args.command == "run":
        return supervise(args.role, os.environ["LINK_COMMAND"], GitHub(args.peer_job), args.max_minutes, args.ready_seconds,
                         wait_for_server=not args.open_link)
    else:
        stop()
        print("Nothing from the tunnel is left on this machine.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
