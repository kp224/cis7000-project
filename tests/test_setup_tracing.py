"""Installer integrity and offline/idempotent setup checks; no network or sudo."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('setup_tracing', ROOT / 'scripts/setup_tracing.py')
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class SetupTracingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'perfetto'
        self.manifest = self.root / 'pins.json'
        self.payloads = {name: ('fake-' + name).encode() for name in setup.TOOLS}
        self.pins = dict(schema_version=1, version='v99.1', platform='linux-amd64', tools={
            name: dict(url=f'{setup.ORIGIN}/v99.1/linux-amd64/{name}',
                       sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload))
            for name, payload in self.payloads.items()})
        self.manifest.write_text(json.dumps(self.pins))
        for attribute, value in (('system', 'Linux'), ('machine', 'x86_64')):
            replacement = patch.object(setup.platform, attribute, return_value=value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def download(self, url, destination, expected_size):
        payload = self.payloads[url.rsplit('/', 1)[1]]
        self.assertEqual(len(payload), expected_size)
        destination.write_bytes(payload)

    def execute(self, args, **kwargs):
        self.assertEqual(args[1:], ['--version'])
        return subprocess.CompletedProcess(args, 0, stdout='Perfetto v99.1-test\n', stderr='')

    def test_first_install_then_offline_rerun_does_not_download_or_change_manifest(self):
        with patch.object(setup, 'download', side_effect=self.download) as download, \
             patch.object(setup.subprocess, 'run', side_effect=self.execute):
            first = setup.install(self.manifest, self.output)
            before = (self.output / 'tools.json').read_bytes()
            second = setup.install(self.manifest, self.output, offline=True)
        self.assertEqual(download.call_count, 2)
        self.assertEqual(first, second)
        self.assertEqual((self.output / 'tools.json').read_bytes(), before)
        for name in setup.TOOLS:
            path = Path(first['tools'][name]['path'])
            self.assertTrue(path.is_absolute())
            self.assertEqual(path.read_bytes(), self.payloads[name])

    def test_wrong_download_is_not_executed_or_published(self):
        def corrupt(url, destination, expected_size):
            destination.write_bytes(b'incorrect')
        with patch.object(setup, 'download', side_effect=corrupt), \
             patch.object(setup.subprocess, 'run') as execute:
            with self.assertRaisesRegex(RuntimeError, 'checksum/size mismatch'):
                setup.install(self.manifest, self.output)
        execute.assert_not_called()
        self.assertFalse((self.output / 'tools.json').exists())
        self.assertEqual(list((self.output / 'v99.1/linux-amd64').iterdir()), [])

    def test_tampered_cache_is_preserved_and_rejected(self):
        with patch.object(setup, 'download', side_effect=self.download), \
             patch.object(setup.subprocess, 'run', side_effect=self.execute):
            installed = setup.install(self.manifest, self.output)
        before = (self.output / 'tools.json').read_bytes()
        binary = Path(installed['tools']['tracebox']['path'])
        binary.write_bytes(b'tampered')
        with patch.object(setup, 'download') as download, patch.object(setup.subprocess, 'run') as execute:
            with self.assertRaisesRegex(RuntimeError, 'checksum/size mismatch'):
                setup.install(self.manifest, self.output)
        download.assert_not_called()
        execute.assert_not_called()
        self.assertEqual(binary.read_bytes(), b'tampered')
        self.assertEqual((self.output / 'tools.json').read_bytes(), before)

    def test_partial_pair_never_publishes_tools_manifest(self):
        def interrupted(url, destination, expected_size):
            if url.endswith('/trace_processor_shell'):
                raise OSError('interrupted transfer')
            self.download(url, destination, expected_size)
        with patch.object(setup, 'download', side_effect=interrupted), \
             patch.object(setup.subprocess, 'run', side_effect=self.execute):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                setup.install(self.manifest, self.output)
        self.assertTrue((self.output / 'v99.1/linux-amd64/tracebox').exists())
        self.assertFalse((self.output / 'tools.json').exists())
        self.assertFalse(list(self.output.rglob('.trace_processor_shell-*')))

    def test_version_output_must_match_the_pin(self):
        wrong = subprocess.CompletedProcess([], 0, stdout='Perfetto v99.10\n', stderr='')
        with patch.object(setup, 'download', side_effect=self.download), \
             patch.object(setup.subprocess, 'run', return_value=wrong):
            with self.assertRaisesRegex(RuntimeError, 'version does not match'):
                setup.install(self.manifest, self.output)
        self.assertFalse((self.output / 'tools.json').exists())

    def test_floating_url_and_wrong_platform_are_rejected_before_installing(self):
        self.pins['tools']['tracebox']['url'] = 'https://get.perfetto.dev/tracebox'
        self.manifest.write_text(json.dumps(self.pins))
        with self.assertRaisesRegex(RuntimeError, 'versioned official'):
            setup.install(self.manifest, self.output)
        self.assertFalse(self.output.exists())
        with patch.object(setup.platform, 'system', return_value='Darwin'), \
             self.assertRaisesRegex(RuntimeError, 'Linux test node'):
            setup.install(self.manifest, self.output)

    def test_missing_offline_binary_and_symlinked_cache_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'not cached'):
            setup.install(self.manifest, self.output, offline=True)
        destination = self.output / 'v99.1/linux-amd64/tracebox'
        destination.symlink_to(self.manifest)
        with self.assertRaisesRegex(RuntimeError, 'regular binary'):
            setup.install(self.manifest, self.output)


if __name__ == '__main__':
    unittest.main()
