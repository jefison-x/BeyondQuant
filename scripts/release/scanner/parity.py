"""Require identical package, license, relationship and file evidence."""
import json
import sys
from pathlib import Path


def evidence(report):
    packages = report['artifacts']
    by_name = {package['name']: package for package in packages}
    for name in ('byq-first', 'byq-second'):
        if not by_name[name]['licenses'] or not by_name[name]['locations']:
            raise ValueError(f'missing license evidence for {name}')
    if not report['files']:
        raise ValueError('missing file evidence')
    return {key: sorted(json.dumps(row, sort_keys=True) for row in report[key])
            for key in ('artifacts', 'artifactRelationships', 'files')}


if __name__ == '__main__':
    original, optimized = (evidence(json.loads(Path(path).read_text())) for path in sys.argv[1:])
    if original != optimized:
        raise SystemExit('scanner parity failed')
    print('Scanner parity passed, including same-name directories and linked license')
