#!/usr/bin/env python3
"""Report the PCIe card's eLxr build and the host's driver. Reads only.

Runs on the PCIe host. It logs in to the card with the key core CI installed
there (pcie_host/scripts/pcie-setup.sh) and holds no password, so a newly flashed
card needs that setup once before this can read it.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

PACKAGES = ('simaai-pcie-host', 'simaai-mla-drv-dkms')
DEVICE = '/dev/sima_mla_c0'
LIBRARY = Path('/usr/lib/libsimaaipcie.so')
KEY = Path.home() / '.ssh/sima_neat_pcie_ed25519'


def package_version(name, run=subprocess.run):
    found = run(['dpkg-query', '-W', '-f=${db:Status-Status} ${Version}', name],
                capture_output=True, text=True)
    status, _, version = found.stdout.strip().partition(' ')
    return version if found.returncode == 0 and status == 'installed' else None


def sima_modules(sys=Path('/sys')):
    """Loaded kernel modules with SiMa's name; built-in ones have no initstate."""
    return sorted(path.name for path in (sys / 'module').glob('sima*') if (path / 'initstate').exists())


def driver_module(device=DEVICE, sys=Path('/sys')):
    """Name of the loaded kernel module behind the PCIe device, or None.

    The device leads to its driver whatever the module is called and however it
    was installed. Some drivers do not link the two; then the one loaded module
    with SiMa's name is used.
    """
    try:
        number = os.stat(device).st_rdev
        link = sys / f'dev/char/{os.major(number)}:{os.minor(number)}/device/driver/module'
        if link.exists():
            return link.resolve().name
    except OSError:
        pass
    names = sima_modules(sys)
    return names[0] if len(names) == 1 else None


def driver(name, sys=Path('/sys'), run=subprocess.run):
    """What is loaded, and the source fingerprint of the module file that would load next."""
    if name is None:
        return None

    def loaded(field):
        path = sys / 'module' / name / field
        return path.read_text().strip() or None if path.is_file() else None
    try:
        found = run(['/usr/sbin/modinfo', '-F', 'srcversion', name], capture_output=True, text=True)
        installed = found.stdout.strip() or None if found.returncode == 0 else None
    except OSError:
        installed = None
    return {'module': name, 'version': loaded('version'), 'srcversion': loaded('srcversion'),
            'installed_srcversion': installed}


def card_build(host, user, key, run=subprocess.run):
    """(build, error) from the card's own build files."""
    command = ['ssh', '-i', str(key), '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
               '-o', 'ConnectTimeout=10',
               # A flashed card has a new host key. Only a key login is tried, and nothing is written.
               '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=/dev/null', '-o', 'LogLevel=ERROR',
               f'{user}@{host}',
               # The echo keeps the files apart when the first has no final newline.
               'for file in /etc/build /etc/buildinfo; do cat "$file" 2>/dev/null; echo; done']
    try:
        answer = run(command, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, 'The card did not answer over SSH'
    if answer.returncode:
        reason = (answer.stderr.strip().splitlines() or ['no reason given'])[-1]
        if 'Permission denied' in reason:
            return None, f'The card refused the login: {reason}. Run core pcie-setup.sh on the host'
        return None, f'Could not reach the card: {reason}'
    builds = set(re.findall(r'^\s*SIMA_BUILD_VERSION\s*=\s*([\w.+-]+)\s*$', answer.stdout, re.MULTILINE))
    if len(builds) != 1:
        return None, 'The card has no build version, or two that disagree'
    return builds.pop(), None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--card-host', default='10.0.0.2')
    parser.add_argument('--card-user', default='sima')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build, error = card_build(args.card_host, args.card_user, KEY)
    result = {'host': os.environ.get('RUNNER_NAME', ''), 'card_build': build, 'card_error': error,
              'device_present': Path(DEVICE).exists(), 'driver': driver(driver_module()), 'sima_modules': sima_modules(),
              'library_sha256': hashlib.sha256(LIBRARY.read_bytes()).hexdigest() if LIBRARY.is_file() else None,
              'host_packages': {name: package_version(name) for name in PACKAGES}}
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
