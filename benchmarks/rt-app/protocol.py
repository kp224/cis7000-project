"""Shared sweep ordering, measurement identity, validation, and admission timing."""
from kernel_series import SERIES, kernel_release, kernels, grub_entry

import json
from pathlib import Path
import random
import time

from sweep import make_config, timeout_seconds, verify_copy


def schedule(plan):
    for repeat in range(1, plan['repeats'] + 1):
        order = ['eevdf', 'cfs'] if repeat % 2 else ['cfs', 'eevdf']
        rest = list(plan['cases'])
        random.Random(plan['seed'] + repeat).shuffle(rest)
        # Start with the existing isolated workload as an immediate sanity check.
        anchor = next((c for c in rest if (c['work_us'], c['period_us'], c['workers']) == (1000, 10000, 0)), None)
        ordered = ([anchor] if anchor else []) + [c for c in rest if c != anchor]
        for variant in order:
            for case in ordered:
                yield variant, repeat, case


def schedule_jobs(plan):
    """Attach one trace per selected case/kernel after its final performance block."""
    tracing = plan.get('tracing')
    selected = [case for case in plan['cases']
                if tracing and case['id'] in tracing['case_ids']]

    def diagnostics(variant):
        for case in selected:
            yield dict(kind='diagnostic', variant=variant, repeat=1, case=case,
                       path=f"diagnostic/{variant}/{case['id']}/run-1")

    if tracing and tracing.get('only', False):
        for variant in ('eevdf', 'cfs'):
            yield from diagnostics(variant)
        return
    measurements = list(schedule(plan))
    last = {variant: i for i, (variant, _, _) in enumerate(measurements)}
    for i, (variant, repeat, case) in enumerate(measurements):
        yield dict(kind='performance', variant=variant, repeat=repeat, case=case,
                   path=f"{variant}/{case['id']}/run-{repeat}")
        if i == last[variant]:
            yield from diagnostics(variant)


def job_plan(plan, job):
    if job['kind'] == 'diagnostic':
        return dict(plan, min_seconds=plan['tracing']['seconds'], min_jobs=1, diagnostic=True)
    return plan


def identity(context):
    result = {k: context[k] for k in ('hostname', 'settings', 'rt_app_commit',
                                     'binary_sha256', 'harness_sha256',
                                     'normalized_kernel_config_sha256')}
    result['settings'] = dict(result['settings'])
    # Linux removes an offline CPU from its sibling's topology mask. This
    # field records which siblings context() discovered on this invocation,
    # not the realized configuration. Compare online mask and affinity below
    # unchanged; those still detect an accidentally re-enabled sibling.
    result['settings'].pop('offline_siblings', None)
    return result


class PlanMismatch(RuntimeError):
    """An intact result belongs to a different experiment or scheduled case."""


def verify_planned_copy(directory, plan, variant, repeat, case):
    result = verify_copy(directory)
    directory = Path(directory)
    complete = json.loads((directory / 'complete.json').read_text())
    context = json.loads((directory / 'context.json').read_text())
    if complete.get('kind', 'performance') != 'performance' or context.get('kind', 'performance') != 'performance':
        raise PlanMismatch('Diagnostic artifacts cannot be used as performance measurements')
    common = dict(kernel=kernel_release(plan.get('series', '6.6'), variant), variant=variant,
                  hostname=plan['hostname'], harness_sha256=plan['harness_sha256'])
    expected = [('context.json', common)]
    for name, warmup in (('warmup', True), ('measured', False)):
        expected.append((name + '/metadata.json', dict(
            common, case=case, repeat=repeat, warmup=warmup,
            **{key: plan[key] for key in ('calibration', 'min_seconds', 'min_jobs')})))
    for name, fields in expected:
        observed = json.loads((directory / name).read_text())
        if observed.get('experiment', 'sweep') != plan.get('experiment', 'sweep'):
            raise PlanMismatch('Experiment protocol differs from saved plan')
        if observed.get('kind', 'performance') != 'performance' or observed.get('instrumented', False) is not False:
            raise PlanMismatch('Instrumented artifacts cannot be used as performance measurements')
        for key, value in fields.items():
            if observed.get(key) != value:
                raise PlanMismatch(f'{directory}/{name}: {key} differs from saved plan')
    return result


def launch_fits(plan, case):
    budget = sum(timeout_seconds(make_config(case, plan['calibration'], warmup=warmup,
                 min_seconds=plan['min_seconds'], min_jobs=plan['min_jobs'],
                 experiment=plan.get('experiment')))
                 for warmup in (True, False)) + 900
    return time.time() + budget < plan['deadline']
