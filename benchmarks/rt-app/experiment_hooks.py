"""Per-stage environment evidence for explicitly selected experiment protocols."""
from contextlib import contextmanager

from artifacts import save


@contextmanager
def stage_environment(directory, metadata):
    if metadata.get('experiment') != 'experiment1':
        yield
        return
    from experiment1_environment import capture_environment, timer_slack, validate_environment
    before = capture_environment(cpu=2, variant=metadata['variant'])
    save(directory / 'environment-before.json', before)
    try:
        with timer_slack(1) as evidence:
            metadata['timer_slack'] = evidence
            yield
    finally:
        try:
            after = capture_environment(cpu=2, variant=metadata['variant'])
            save(directory / 'environment-after.json', after)
            metadata['environment_validation'] = validate_environment(before, after)
        finally:
            # The mutable timer-slack evidence now includes restoration status.
            save(directory / 'metadata.json', metadata)


def verify_stage_threads(pid, metadata):
    if metadata.get('experiment') == 'experiment1':
        from experiment1_environment import verify_thread_timer_slack
        metadata['timer_slack_threads'] = verify_thread_timer_slack(pid, metadata['threads'], expected_ns=1)
