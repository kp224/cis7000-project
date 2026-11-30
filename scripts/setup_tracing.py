#!/usr/bin/env python3
"""Install checksum-pinned Perfetto tools for future x86-64 Linux test nodes."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ('tracebox', 'trace_processor_shell')
ORIGIN = 'https://commondatastorage.googleapis.com/perfetto-luci-artifacts'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def digest(path):
    with Path(path).open('rb') as source:
        result = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def load_pins(path):
    raw = Path(path).read_bytes()
    pins = json.loads(raw)
    require(pins['schema_version'] == 1 and pins['platform'] == 'linux-amd64', 'Unsupported Perfetto pin schema/platform')
    require(re.fullmatch(r'v\d+\.\d+(?:\.\d+)?', pins['version']), 'Perfetto version must be a fixed release')
    require(set(pins['tools']) == set(TOOLS), 'Pin exactly tracebox and trace_processor_shell')
    for name, spec in pins['tools'].items():
        expected_url = f"{ORIGIN}/{pins['version']}/{pins['platform']}/{name}"
        require(spec['url'] == expected_url, f'{name}: expected a versioned official artifact URL')
        require(re.fullmatch(r'[0-9a-f]{64}', spec['sha256']), f'{name}: invalid SHA-256 pin')
        require(type(spec['size_bytes']) is int and 0 < spec['size_bytes'] <= 128 * 1024 ** 2,
                f'{name}: invalid binary size')
    return pins, hashlib.sha256(raw).hexdigest()


def download(url, destination, expected_size):
    request = urllib.request.Request(url, headers={'User-Agent': 'cis7000-perfetto-setup/1'})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open('wb') as output:
        require(response.geturl().startswith('https://'), 'Artifact download redirected away from HTTPS')
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            require(total <= expected_size, 'Artifact is larger than its pinned size')
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    require(total == expected_size, 'Artifact download is incomplete')


def check_binary(path, spec):
    require(path.is_file() and not path.is_symlink(), f'{path}: expected a regular binary')
    require(path.stat().st_size == spec['size_bytes'] and digest(path) == spec['sha256'],
            f'{path}: checksum/size mismatch; preserved the file for inspection')


def check_version(path, expected):
    response = subprocess.run([str(path), '--version'], capture_output=True, text=True,
                              check=True, timeout=15)
    version = response.stdout.strip() or response.stderr.strip()
    token = expected.removeprefix('v')
    require(re.search(r'(?<![\d.])v?' + re.escape(token) + r'(?![\d.])', version),
            f'{path.name}: version does not match {expected}: {version}')
    return version


def atomic_json(path, value):
    require(not path.is_symlink(), 'Refusing to replace a symlinked tools manifest')
    fd, temporary_name = tempfile.mkstemp(prefix='.tools-', suffix='.json', dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        parent = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)


def install(manifest, output, *, offline=False):
    require(platform.system() == 'Linux' and platform.machine() in ('x86_64', 'amd64'),
            'Run setup-tracing.sh on the x86-64 Linux test node; viewing needs only a Mac browser')
    pins, manifest_sha256 = load_pins(manifest)
    output = Path(output).absolute()
    require(not output.is_symlink(), 'Perfetto output directory must not be a symlink')
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / '.install.lock'
    require(not lock_path.is_symlink(), 'Installation lock must not be a symlink')
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        version_root = output / pins['version']
        directory = version_root / pins['platform']
        require(not version_root.is_symlink() and not directory.is_symlink(), 'Tool cache must not contain symlinked directories')
        directory.mkdir(parents=True, exist_ok=True)
        installed = {}
        for name in TOOLS:
            spec = pins['tools'][name]
            path = directory / name
            if not path.exists() and not path.is_symlink():
                require(not offline, f'{name} is not cached; run setup with network access or seed the pinned binary')
                fd, temporary_name = tempfile.mkstemp(prefix=f'.{name}-', dir=directory)
                os.close(fd)
                temporary = Path(temporary_name)
                try:
                    download(spec['url'], temporary, spec['size_bytes'])
                    check_binary(temporary, spec)
                    temporary.chmod(0o755)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
            check_binary(path, spec)
            path.chmod(0o755)
            version = check_version(path, pins['version'])
            installed[name] = dict(path=str(path.resolve()), url=spec['url'], sha256=spec['sha256'],
                                   size_bytes=spec['size_bytes'], version=version)
        data = dict(schema_version=1, version=pins['version'], platform=pins['platform'],
                    source_manifest_sha256=manifest_sha256, tools=installed)
        atomic_json(output / 'tools.json', data)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=ROOT / 'configs/perfetto-source.json')
    parser.add_argument('--output', type=Path, default=ROOT / 'work/perfetto')
    parser.add_argument('--offline', action='store_true', help='Only verify existing pinned binaries; do not download')
    args = parser.parse_args()
    data = install(args.manifest, args.output, offline=args.offline)
    print(f"Verified Perfetto {data['version']}: {args.output.absolute() / 'tools.json'}")


if __name__ == '__main__':
    main()
