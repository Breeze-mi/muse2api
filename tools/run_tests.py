"""Run each regression script in a separate process and temporary data directory."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tests', nargs='*', help='Test filenames; defaults to all test_*.py/mjs')
    parser.add_argument('--jobs', type=int, choices=range(1, 9), default=3)
    parser.add_argument('--timeout', type=int, default=150)
    parser.add_argument('--logs', type=Path, default=ROOT / 'downloads' / 'review' / 'tests')
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error('--timeout must be positive')
    tests = sorted((ROOT / 'tests').glob('test_*.py')) + sorted((ROOT / 'tests').glob('test_*.mjs'))
    if args.tests:
        names = set(args.tests)
        missing = names - {path.name for path in tests}
        if missing:
            parser.error('Unknown tests: ' + ', '.join(sorted(missing)))
        tests = [path for path in tests if path.name in names]
    args.logs.mkdir(parents=True, exist_ok=True)

    def run(path):
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix='muse-regression-', ignore_cleanup_errors=True) as home:
            env = dict(os.environ, MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                       MUSE2API_KEY='offline-regression', MUSE2API_AUTO_UPDATE='0',
                       PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
            command = ([sys.executable, '-X', 'utf8', str(path)] if path.suffix == '.py'
                       else ['node', str(path)])
            if path.name == 'test_vm_wait.py':
                command += [str(ROOT / 'engine.py'), '--assert']
            try:
                result = subprocess.run(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, timeout=args.timeout,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                code, output = result.returncode, result.stdout
            except subprocess.TimeoutExpired as exc:
                code, output = 'timeout', exc.stdout or b''
            except OSError as exc:
                code, output = 'launch_error', str(exc).encode('utf-8')
            log = args.logs / (path.name + '.log')
            log.write_text(output.decode('utf-8', errors='replace'), encoding='utf-8')
            status = {'test': path.name, 'code': code, 'seconds': round(time.monotonic()-started, 1)}
            print(('PASS' if code == 0 else 'FAIL') + ' ' + path.name, flush=True)
            return status

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(run, tests))
    (args.logs / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
    failed = [item for item in results if item['code'] != 0]
    print(f'{len(results)-len(failed)}/{len(results)} passed; logs: {args.logs}')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
