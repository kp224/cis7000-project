"""Series selection and artifact compatibility without booting a machine."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import node_sweep as node
from kernel_series import kernel_release, grub_entry
from protocol import verify_planned_copy, PlanMismatch
from sweep import analyze_run, file_hashes
from test_fixtures import SyntheticLogs, plan_for


class SeriesTests(unittest.TestCase):
    def test_reboot_names(self):
        for series in ('6.6', '6.12'):
            for variant in ('eevdf', 'cfs'):
                with tempfile.TemporaryDirectory() as tmp, patch.object(node, 'boot_id', return_value='old'), patch.object(node.os, 'sync', create=True), patch.object(node.subprocess, 'run') as run:
                    progress = {}
                    node.request_reboot(Path(tmp), progress, variant, series)
                    self.assertEqual(progress['pending_reboot']['kernel'], kernel_release(series, variant))
                    self.assertEqual(run.call_args_list[0].args[0][-1], grub_entry(series, variant))
                    self.assertEqual(grub_entry(series, variant), 'cis7000-' + variant + ('-6.12' if series == '6.12' else ''))

    def test_artifacts_and_legacy_plan(self):
        for series in ('6.6', '6.12'):
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp) / 'run'
                case = SyntheticLogs().write_completed_case(folder)
                plan = plan_for(case)
                if series == '6.12':
                    plan['series'] = series
                    for name in ('context.json', 'warmup/metadata.json', 'measured/metadata.json'):
                        path = folder / name
                        data = json.loads(path.read_text())
                        data.update(series=series, kernel=kernel_release(series, 'eevdf'))
                        path.write_text(json.dumps(data))
                    complete = {stage: analyze_run(folder / stage) for stage in ('warmup', 'measured')}
                    complete['sha256'] = file_hashes(folder)
                    (folder / 'complete.json').write_text(json.dumps(complete))
                verify_planned_copy(folder, plan, 'eevdf', 1, case)
                plan['series'] = '6.12' if series == '6.6' else '6.6'
                with self.assertRaises(PlanMismatch):
                    verify_planned_copy(folder, plan, 'eevdf', 1, case)

    def test_controller_rejects_other_series(self):
        with patch.object(node, 'live_context', return_value={'kernel': kernel_release('6.6', 'eevdf')}):
            with self.assertRaisesRegex(RuntimeError, 'Wrong kernel series'):
                node.check_context({'series': '6.12'})

    def test_trace_rejects_other_series(self):
        from test_trace_analysis import write_valid_diagnostic
        from trace_analysis import verify_trace
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / 'trace'
            plan, case, _ = write_valid_diagnostic(folder)
            verify_trace(folder, plan, 'eevdf', case)
            plan['series'] = '6.12'
            with self.assertRaisesRegex(RuntimeError, 'identity|kernel'):
                verify_trace(folder, plan, 'eevdf', case)
