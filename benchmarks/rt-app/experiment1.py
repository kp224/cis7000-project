#!/usr/bin/env python3
"""Experiment 1: period versus nonzero rt-app wu_lat, with separate traces."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from artifacts import read, require
from experiment1_spec import cases, analyze_dataset
from protocol import job_plan, schedule_jobs
from sweep import code_hash, make_config, nominal_seconds, timeout_seconds


def preview(arguments):
    parser = argparse.ArgumentParser(prog='experiment1.py preview', description='Preview the fixed matrix and runtime budget')
    parser.add_argument('--calibration', type=int, required=True)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--min-seconds', type=float, default=30)
    parser.add_argument('--min-jobs', type=int, default=1000)
    parser.add_argument('--case-ids', nargs='+', metavar='CASE', choices=[c['id'] for c in cases()])
    parser.add_argument('--workers', type=int, nargs='+', choices=(0, 2, 4, 8))
    parser.add_argument('--trace-seconds', type=float, default=8)
    parser.add_argument('--no-traces', action='store_true')
    parser.add_argument('--trace-only', action='store_true')
    args = parser.parse_args(arguments)
    require(min(args.calibration, args.repeats, args.min_seconds, args.min_jobs) > 0, 'Parameters must be positive')
    require(0 < args.trace_seconds <= 60, 'Trace seconds must be positive and at most 60')
    require(not (args.no_traces and args.trace_only), 'Trace-only conflicts with no-traces')
    require(not args.case_ids or len(set(args.case_ids)) == len(args.case_ids), 'Case IDs must be distinct')
    selected = [case for case in cases() if (args.case_ids is None or case['id'] in args.case_ids)
                and (args.workers is None or case['workers'] in args.workers)]
    require(selected, 'Selected matrix is empty')
    plan = dict(experiment='experiment1', cases=selected, calibration=args.calibration,
                repeats=args.repeats, min_seconds=args.min_seconds, min_jobs=args.min_jobs, seed=7000)
    if not args.no_traces:
        plan['tracing'] = dict(case_ids=[case['id'] for case in selected], seconds=args.trace_seconds, only=args.trace_only)
    jobs = list(schedule_jobs(plan))
    nominal = bounded = 0
    for job in jobs:
        parameters = job_plan(plan, job)
        for warmup in (True, False):
            config = make_config(job['case'], args.calibration, warmup=warmup,
                                 min_seconds=parameters['min_seconds'], min_jobs=parameters['min_jobs'],
                                 experiment='experiment1')
            nominal += nominal_seconds(config)
            bounded += timeout_seconds(config)
        bounded += 360 if job['kind'] == 'diagnostic' else 120
    report = dict(experiment='experiment1', case_count=len(selected), cases=selected,
                  performance_runs=sum(job['kind'] == 'performance' for job in jobs),
                  diagnostic_runs=sum(job['kind'] == 'diagnostic' for job in jobs),
                  nominal_work_hours=nominal / 3600, worker_timeout_budget_hours=bounded / 3600,
                  note='Includes finite background tails and warmups. Nominal fixed-work duration is not measured wall time; boots and transfers add time.')
    print(json.dumps(report, indent=2))
    return report


def analyze(arguments, *, frozen=False):
    parser = argparse.ArgumentParser(prog='experiment1.py analyze')
    parser.add_argument('dataset', type=Path)
    parser.add_argument('--allow-partial', action='store_true')
    args = parser.parse_args(arguments)
    root = args.dataset.resolve()
    plan = read(root / 'plan.json')
    require(plan.get('experiment') == 'experiment1', 'Dataset is not Experiment 1')
    if frozen:
        report = analyze_dataset(root, allow_partial=args.allow_partial)
        print(f"Experiment 1: {report['analyzed_runs']}/{report['expected_runs']} untraced runs; "
              f"{report['excluded_diagnostic_jobs']} diagnostic jobs excluded. Reports: {root}")
        return 0
    harness = root / 'harness'
    require(code_hash(harness) == plan['harness_sha256'], 'Saved harness checksum differs')
    command = [sys.executable, '-I', '-B', str(harness / 'experiment1.py'), '_analyze_frozen', str(root)]
    if args.allow_partial:
        command.append('--allow-partial')
    return subprocess.run(command, check=True).returncode


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == '_analyze_frozen':
        return analyze(argv[1:], frozen=True)
    parser = argparse.ArgumentParser(description=__doc__, epilog='Use init --help for collection options. Traces default to every selected case on both kernels.')
    parser.add_argument('command', choices=('preview', 'init', 'run', 'status', 'install-service', 'resume', 'analyze'))
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command == 'preview':
        preview(args.arguments)
        return 0
    if args.command == 'analyze':
        return analyze(args.arguments)
    import node_sweep
    if args.command == 'init':
        require(not any(value == '--experiment' or value.startswith('--experiment=') for value in args.arguments),
                'experiment1.py always uses the Experiment 1 protocol')
        return node_sweep.main(['init', *args.arguments, '--experiment', 'experiment1'])
    if not any(value in ('--help', '-h') for value in args.arguments):
        check = argparse.ArgumentParser(prog=f'experiment1.py {args.command}', add_help=False)
        check.add_argument('dataset')
        if args.command == 'resume':
            check.add_argument('--deadline')
        selected = check.parse_args(args.arguments)
        require(read(node_sweep.output_path(selected.dataset) / 'plan.json').get('experiment') == 'experiment1',
                'Dataset is not Experiment 1')
    return node_sweep.main([args.command, *args.arguments])


if __name__ == '__main__':
    raise SystemExit(main())
