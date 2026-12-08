"""Named edits for the internal offline Worker; never executes arbitrary edit code."""
import argparse
import json
from pathlib import Path

PLANS = {
    'toy-update': {'answer.txt': '42\n', 'created.txt': '新增\n', 'obsolete.txt': None},
    'partial': {'answer.txt': 'incomplete\n'},
    'no-change': {},
    # Candidate text for the delivery gate. The Worker never imports or executes it.
    'risky-code': {'candidate.py': '''import subprocess
from pathlib import Path


def read_with_shell(name):
    return subprocess.run("echo " + name, shell=True)


def choose_path(base, name):
    return Path(base) / name
'''},
    # The prefix and suffix form an entirely synthetic credential in the candidate.
    'leaked-secret': {'settings.txt': 'demo_key=sk-demo-' + '0' * 24 + '\n'},
}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('plan', choices=PLANS)
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.request.read_bytes())
    for name, text in PLANS[args.plan].items():
        target = Path(request['workspace']) / name
        if text is None:
            target.unlink()
        else:
            target.write_bytes(text.encode('utf-8'))
    result = request['result']
    result['template_payload']['changed_files'] = sorted(PLANS[args.plan])
    args.output.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    raise SystemExit(7 if args.plan == 'partial' else 0)
