"""Validate the repository-pinned Perfetto binaries before a diagnostic run."""
from pathlib import Path
import subprocess

from artifacts import digest, read, require

TOOL_NAMES = ('tracebox', 'trace_processor_shell')


def portable_tools(manifest):
    return dict(schema_version=manifest['schema_version'], version=manifest['version'],
                platform=manifest['platform'], tools={name: {
                    key: manifest['tools'][name][key] for key in ('url', 'sha256', 'version')
                } for name in TOOL_NAMES})


def load_tools(root, manifest_path=None):
    root = Path(root)
    pins = read(root / 'configs/perfetto-source.json')
    manifest = read(manifest_path or root / 'work/perfetto/tools.json')
    require(pins['schema_version'] == manifest['schema_version'] == 1, 'Unsupported Perfetto manifest')
    require(all(manifest[key] == pins[key] for key in ('version', 'platform')),
            'Installed Perfetto version/platform differs from repository pins')
    require(set(manifest['tools']) == set(TOOL_NAMES), 'Unexpected Perfetto tool set')
    install_root = (root / 'work/perfetto').resolve()
    for name in TOOL_NAMES:
        tool, pin = manifest['tools'][name], pins['tools'][name]
        path = Path(tool['path'])
        require(path.is_absolute() and path.is_file() and not path.is_symlink()
                and install_root in path.resolve().parents, 'Invalid installed Perfetto path')
        require(tool['url'] == pin['url'] and tool['sha256'] == pin['sha256'] == digest(path),
                f'Installed {name} differs from repository checksum')
        version = subprocess.check_output([str(path), '--version'], text=True, timeout=15).strip()
        require(version == tool['version'] and bool(version), f'Installed {name} version changed')
    return manifest
