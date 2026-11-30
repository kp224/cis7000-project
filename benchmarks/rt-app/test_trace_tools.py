"""Runtime pin checks reject corrupt or substituted recorder installations."""
import json
from pathlib import Path
import tempfile
import unittest

from artifacts import digest
from trace_tools import load_tools, portable_tools, TOOL_NAMES


class TraceToolsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'configs').mkdir()
        cache = self.root / 'work/perfetto/test'
        cache.mkdir(parents=True)
        self.pins = dict(schema_version=1, version='test', platform='linux-amd64', tools={})
        self.manifest = dict(schema_version=1, version='test', platform='linux-amd64', tools={})
        for name in TOOL_NAMES:
            tool = cache / name
            tool.write_text("#!/bin/sh\nprintf 'Perfetto test\\nRPC API 14\\n'\n")
            tool.chmod(0o755)
            self.pins['tools'][name] = dict(url='https://example.invalid/' + name, sha256=digest(tool))
            self.manifest['tools'][name] = dict(self.pins['tools'][name], path=str(tool),
                                               version='Perfetto test\nRPC API 14')
        self.write()

    def write(self):
        (self.root / 'configs/perfetto-source.json').write_text(json.dumps(self.pins))
        (self.root / 'work/perfetto/tools.json').write_text(json.dumps(self.manifest))

    def test_verified_portable_manifest_keeps_multiline_version_without_paths(self):
        tools = portable_tools(load_tools(self.root))
        self.assertEqual(tools['tools']['trace_processor_shell']['version'], 'Perfetto test\nRPC API 14')
        self.assertTrue(all('path' not in tool for tool in tools['tools'].values()))

    def test_corrupt_binary_is_rejected(self):
        Path(self.manifest['tools']['tracebox']['path']).write_text('corrupt')
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            load_tools(self.root)

    def test_manifest_cannot_override_the_repository_pin(self):
        self.manifest['tools']['tracebox']['sha256'] = '0' * 64
        self.write()
        with self.assertRaisesRegex(RuntimeError, 'checksum'):
            load_tools(self.root)

    def test_recorded_version_must_match_binary_output(self):
        self.manifest['tools']['tracebox']['version'] = 'other'
        self.write()
        with self.assertRaisesRegex(RuntimeError, 'version changed'):
            load_tools(self.root)


if __name__ == '__main__':
    unittest.main()
