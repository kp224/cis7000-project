"""Synthetic raw logs for validation and controller tests; never benchmark inputs."""
import hashlib
import json

from sweep import FIELDS, analyze_run, file_hashes, make_config


class SyntheticLogs:
    def write_run(self, path, workers, *, warmup=False, work=250, period=2000):
        path.mkdir()
        case = dict(id='synthetic', work_us=work, period_us=period, workers=workers, families=['test'])
        config = make_config(case, 19, warmup=warmup, min_seconds=.02, min_jobs=12)
        raw = json.dumps(config).encode()
        (path / 'workload.json').write_bytes(raw)
        n = config['tasks']['periodic']['loop']
        header = '# ' + ' '.join(FIELDS) + '\n'
        lines = [header]
        for i in range(n):
            start = 500000 + i * period
            lines.append(f'{i} {work // 19} {work} {period} {start} {start + period} {i * period} '
                         f'{period - work} {work} {period} 0\n')
        (path / 'rt-app-periodic-0.log').write_text(''.join(lines))
        names = ['periodic-0'] + [f'background-{i}' for i in range(1, workers + 1)]
        if workers:
            count = config['tasks']['background']['loop']
            # Synthetic valid coverage independent of the benchmark's actual CPU rate.
            step = max(1000, (500000 + n * period) // count + 1)
            background = header + ''.join(
                f'{i} 52 1000 {step} {i * step} {(i + 1) * step} {i * step} 0 1000 0 0\n'
                for i in range(count))
            for name in names[1:]:
                (path / f'rt-app-{name}.log').write_text(background)
        meta = dict(returncode=0, kernel='6.6.0-cis7000-eevdf', variant='eevdf',
                    config_sha256=hashlib.sha256(raw).hexdigest(), calibration=19,
                    case=case, repeat=1, warmup=warmup, min_seconds=.02, min_jobs=12,
                    threads=[dict(name=name, affinity=[2], policy=0, nice=0,
                                  cgroup='same', autogroup='same') for name in names])
        (path / 'metadata.json').write_text(json.dumps(meta))
        (path / 'console.log').write_text('pLoad = 19ns\n')
        return config

    def write_completed_case(self, path, *, variant='eevdf', swapped_stages=False):
        path.mkdir(parents=True)
        common = dict(kernel='6.6.0-cis7000-' + variant, variant=variant,
                      hostname='node', harness_sha256='saved-code', settings={},
                      rt_app_commit='rt-app', binary_sha256='binary',
                      normalized_kernel_config_sha256='config')
        (path / 'context.json').write_text(json.dumps(common))
        results = {}
        for name in ('warmup', 'measured'):
            self.write_run(path / name, 0, warmup=(name == 'warmup') != swapped_stages)
            metadata = path / name / 'metadata.json'
            meta = dict(json.loads(metadata.read_text()), **common)
            metadata.write_text(json.dumps(meta))
            results[name] = analyze_run(path / name)
        results['sha256'] = file_hashes(path)
        (path / 'complete.json').write_text(json.dumps(results))
        return results['measured']['case']


def plan_for(case, *, deadline=9999999999):
    return dict(hostname='node', deadline=deadline, calibration=19,
                min_seconds=.02, min_jobs=12, harness_sha256='saved-code',
                cases=[case], repeats=1, seed=7000)
