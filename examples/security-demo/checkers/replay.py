"""Replay the demo's prerecorded SARIF using the standard checker interface."""

import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description='回放預錄的 SARIF 報告')
    parser.add_argument('--template', type=Path, default=Path(__file__).with_name('risky-code.sarif'))
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()

    report = json.loads(args.template.read_bytes())
    request = json.loads(args.request.read_bytes())
    report['runs'][0]['properties'].update(
        scan_id=request['scan_id'],
        input_digest=request['input_digest'],
    )
    args.output.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
