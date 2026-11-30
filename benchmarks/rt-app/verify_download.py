#!/usr/bin/env python3
"""Frozen validation and derived Experiment 1 reports; raw artifacts are never changed."""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
# The downloader launches Python with -I. Only this frozen directory supplies
# project imports, regardless of the laptop's checkout, cwd, or PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from artifacts import digest, read, require
from kernel_series import kernels
from protocol import identity, schedule_jobs, verify_planned_copy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('schedule', 'run', 'boot', 'experiment1'))
    parser.add_argument('plan', type=Path)
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--relative')
    parser.add_argument('--checksum')
    parser.add_argument('--context', type=Path)
    args = parser.parse_args()
    plan = read(args.plan)
    expected = {job['path']: job for job in schedule_jobs(plan)}
    if args.mode == 'experiment1':
        from experiment1_spec import analyze_dataset
        result = analyze_dataset(args.plan.parent, allow_partial=True, write=True)
    elif args.mode == 'schedule':
        result = list(expected)
    elif args.mode == 'run':
        require(args.relative in expected, 'Unexpected run')
        require(digest(args.directory / 'complete.json') == args.checksum,
                'Completion record differs from published checksum')
        job = expected[args.relative]
        if job['kind'] == 'diagnostic':
            from trace_analysis import verify_trace
            result = dict(verify_trace(args.directory, plan, job['variant'], job['case']), kind='diagnostic')
        else:
            result = verify_planned_copy(args.directory, plan, job['variant'], job['repeat'], job['case'])
            if plan.get('experiment') == 'experiment1':
                from experiment1_spec import analyze_wakeup_run
                result = dict(result, wu_lat=analyze_wakeup_run(args.directory / 'measured'))
        require(identity(read(args.directory / 'context.json')) == plan['identity'], 'Run identity differs from plan')
        require(read(args.directory / 'state.json')['status'] == 'complete', 'Downloaded run is unfinished')
    else:
        ctx = read(args.context)
        require(ctx['kernel'] in kernels(plan.get('series', '6.6')), 'Wrong kernel series')
        marker = args.directory / 'complete.json'
        require(digest(marker) == args.checksum, 'Boot check checksum mismatch')
        record = read(marker)
        if plan.get('trace_preflight_required'):
            from trace_preflight import validate_preflight
            validate_preflight(args.directory / 'trace-preflight', record['trace_preflight'],
                               plan['tracing']['tools'], ctx['boot_id'])
        require(record['context']['boot_id'] == ctx['boot_id']
                and record['context']['kernel'] == ctx['kernel']
                and identity(record['context']) == plan['identity'], 'Boot identity differs from run')
        require(digest(args.directory / 'smoke.json') == record['smoke_sha256']
                and read(args.directory / 'smoke.json')['pass'], 'Smoke check failed or changed')
        result = {'verified': True}
    print(json.dumps(result))


if __name__ == '__main__':
    main()
