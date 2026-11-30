#!/usr/bin/env python3
"""Download immutable, completed node-sweep runs without controlling the node."""
import argparse
import fcntl
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

sys.dont_write_bytecode = True
from artifacts import dataset_name, digest, read, require, save
from sweep import code_hash

ROOT = Path(__file__).resolve().parents[2]
SSH_OPTIONS = ['-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
               '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15',
               '-o', 'ServerAliveCountMax=3']


def remote_json(host, path):
    response = subprocess.run(['ssh', *SSH_OPTIONS, host, 'taskset -c 0 cat ' + shlex.quote(str(path))],
                              capture_output=True, text=True, check=True, timeout=30)
    return json.loads(response.stdout)


def copy_directory(host, source, destination, transfer_lock):
    destination.mkdir(parents=True, exist_ok=True)
    subprocess.run(['rsync', '-rtz', '--checksum', '--partial', '--no-perms', '--no-owner', '--no-group',
                    '--rsync-path=' + shlex.join(['flock', '-w', '300', str(transfer_lock),
                                                 'taskset', '-c', '0', 'rsync']),
                    '-e', shlex.join(['ssh', *SSH_OPTIONS]),
                    f'{host}:{source}/', str(destination) + '/'], check=True, timeout=600)


def frozen_verify(output, mode, *arguments):
    response = subprocess.run([sys.executable, '-I', '-B',
        str(output / 'harness/verify_download.py'), mode, str(output / 'plan.json'), *map(str, arguments)],
        capture_output=True, text=True, timeout=300)
    require(response.returncode == 0, 'Frozen-harness validation failed: ' + response.stderr.strip())
    return json.loads(response.stdout)


def verify(output, directory, relative, checksum):
    return frozen_verify(output, 'run', '--directory', directory, '--relative', relative, '--checksum', checksum)


def fetch_boot(host, remote, output, context_path, published):
    context = read(context_path)
    boot = context['boot_id']
    require(re.fullmatch(r'[A-Za-z0-9-]+', boot) and boot in published,
            'Run has no published boot checks')
    destination = output / 'boots' / boot
    require(not destination.is_symlink(), 'Boot check path must not be a symlink')
    staging = output / '.downloads/boots' / boot
    folder = destination if destination.exists() else staging
    if not destination.exists():
        copy_directory(host, remote / 'boots' / boot, staging, remote / '.transfer.lock')
    frozen_verify(output, 'boot', '--directory', folder, '--context', context_path, '--checksum', published[boot])
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(destination)


def fetch(host, remote_root, dataset, output):
    require(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@:-]*', host), 'Invalid SSH host')
    require(re.fullmatch(r'/[A-Za-z0-9_./-]+', str(remote_root)) and '..' not in remote_root.parts,
            'Remote repository must be an absolute path without spaces or ..')
    dataset_name(dataset)
    remote = remote_root / 'results' / dataset
    plan = remote_json(host, remote / 'plan.json')
    require(plan.get('controller') == 'node_sweep' and plan.get('schema_version') in (1, 2),
            'Not a supported node-controlled dataset')
    require(plan['dataset'] == dataset and plan['output'] == str(remote), 'Remote dataset location mismatch')
    # One atomic index snapshot: later runs are picked up on the next invocation.
    published = remote_json(host, remote / 'completed.json')
    published_boots = remote_json(host, remote / 'boots.json')
    for relative, checksum in published.items():
        require(not Path(relative).is_absolute() and '..' not in Path(relative).parts,
                'Unsafe published path')
        require(re.fullmatch(r'[0-9a-f]{64}', checksum), 'Invalid published checksum')
    require(not output.is_symlink(), 'Local output must not be a symlink')
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.download.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        local_plan = output / 'plan.json'
        if local_plan.exists():
            require(read(local_plan) == plan, 'Local directory belongs to a different plan')
        else:
            require(set(p.name for p in output.iterdir()) <= {'.download.lock'},
                    'Local output is not empty; choose a fresh destination')
            save(local_plan, plan)
        harness = output / 'harness'
        if not harness.exists():
            staging = output / '.harness-download'
            copy_directory(host, remote / 'harness', staging, remote / '.transfer.lock')
            require(code_hash(staging) == plan['harness_sha256'], 'Downloaded harness checksum mismatch')
            staging.rename(harness)
        require(code_hash(harness) == plan['harness_sha256'], 'Saved harness changed')
        require(digest(harness / 'tests/smoke_scheduler.py') == plan['smoke_sha256'],
                'Saved smoke source changed')
        if plan.get('tracing'):
            require(digest(harness / 'tool-pins/perfetto-source.json') == plan['tracing']['pin_sha256'],
                    'Saved Perfetto pins changed')
        expected = frozen_verify(output, 'schedule')
        require(set(published) <= set(expected), 'Published index contains unexpected runs')
        previous = read(output / 'completed.json') if (output / 'completed.json').exists() else {}
        require(all(published.get(key) == value for key, value in previous.items()),
                'Previously downloaded runs disappeared or changed on the node')
        metrics, downloaded = [], 0
        for relative in expected:
            if relative not in published:
                continue
            destination = output / relative
            require(not destination.is_symlink(), 'Result path must not be a symlink')
            if not destination.exists():
                staging = output / '.downloads' / relative
                copy_directory(host, remote / relative, staging, remote / '.transfer.lock')
                verify(output, staging, relative, published[relative])
                destination.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(destination)
                downloaded += 1
            result = verify(output, destination, relative, published[relative])
            fetch_boot(host, remote, output, destination / 'context.json', published_boots)
            metrics.append(dict(result, path=relative))
            # Keep a resumable local index even if a later copy is interrupted.
            previous[relative] = published[relative]
            save(output / 'completed.json', previous)
            local_boots = read(output / 'boots.json') if (output / 'boots.json').exists() else {}
            boot = read(destination / 'context.json')['boot_id']
            local_boots[boot] = published_boots[boot]
            save(output / 'boots.json', local_boots)
        complete = len(metrics) == len(expected)
        performance = [r for r in metrics if r.get('kind', 'performance') == 'performance']
        diagnostics = [r for r in metrics if r.get('kind') == 'diagnostic']
        summary = dict(complete=complete, expected=sum(not p.startswith('diagnostic/') for p in expected), runs=performance,
                       identity=plan['identity'], downloaded_unix=time.time())
        save(output / ('summary.json' if complete else 'summary.partial.json'), summary)
        if plan.get('tracing'):
            save(output / ('traces.json' if complete else 'traces.partial.json'), dict(
                complete=complete, diagnostic=True, expected=sum(p.startswith('diagnostic/') for p in expected),
                traces=diagnostics, identity=plan['identity'], downloaded_unix=time.time()))
        if plan.get('experiment') == 'experiment1' and summary['expected']:
            frozen_verify(output, 'experiment1')
        save(output / 'remote-progress.json', remote_json(host, remote / 'progress.json'))
        print(f'{downloaded} new runs downloaded; {len(metrics)}/{len(expected)} verified locally in {output}')
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', help='CloudLab SSH destination, e.g. kp224@msXXXX.utah.cloudlab.us')
    parser.add_argument('dataset', type=dataset_name)
    parser.add_argument('--remote-root', type=Path, default=Path('/users/kp224/cis7000-project'))
    parser.add_argument('--output', type=Path, help='Default: this repository/results/DATASET')
    args = parser.parse_args()
    output = args.output or ROOT / 'results' / args.dataset
    require(not (ROOT / 'results').is_symlink(), 'Local results must not point to the external drive')
    fetch(args.host, args.remote_root, args.dataset, output.absolute())


if __name__ == '__main__':
    main()
