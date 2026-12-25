"""Append-only delivery ledger. No CLI, Adapter, scanner or process launcher.

The controller supplies archived check receipts, not Worker JSON. Delivery seal rehashes,
selected source/HEAD/index observations, and filesystem/Git work normally happen before
BEGIN IMMEDIATE. Team consent also rechecks the pinned archives and source under the
writer lock. The delivery service handles failed observations by
appending invalidated (which atomically fails a DELIVERED Run).
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import base64
import binascii
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re

from .db import connect, transaction
from .delivery_artifact import SealedDelivery, verify_delivery
from . import delegate_workspace as dw
from .delivery_protocol import validator
from .delivery_protocol.validator import PROTOCOL_REVISION, compute_input_digest
from .ledger import DESKTOP_APPROVAL_EVIDENCE, LedgerError, SHA256, dump, event, timestamp, valid_id

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,127}")
TREE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
CORE = {'integrity', 'paths', 'scope', 'size', 'secret_patterns'}
COMMON = {'schema_version', 'receipt_sha256'}
RESTART = {'previous_check_id', 'interrupted_launch_sha256'}
DECISION_APPLY = {'expires_at'}
DECISION_REPORT = {'report_sha256', 'acceptance_sha256'}
JOINT_ONLY = '共同開發交付請改用 mah joint apply 或 mah joint reject'
TEAM_ONLY = '團隊 Run 只能透過團隊授權驗收及決定整合交付'
TERMINAL_EVIDENCE = 'interactive_terminal_confirmation'
JOINT_ACCEPTANCE_MINUTES = 30
_joint_execution = ContextVar('joint_execution', default=None)
FIELDS = {
    'sealed': {'patch_sha256', 'source_manifest_sha256', 'base_manifest_sha256',
               'candidate_manifest_sha256', 'source_head', 'base_tree', 'candidate_tree',
               'task_sha256', 'card_sha256', 'grant_id', 'adapter', 'model_requested',
               'permission_profile_sha256', 'policy_sha256', 'modules'},
    'check_started': {'check_id', 'predecessor_seq', 'input_digests', 'policy_sha256',
                      'source_manifest_sha256', 'base_tree'},
    'check_finished': {'check_id', 'predecessor_seq', 'input_digests', 'policy_sha256',
                       'core_receipt_sha256', 'check_receipt_sha256', 'core_checks', 'checker_exited', 'result'},
    'override': {'check_id', 'patch_sha256', 'input_digests', 'report_sha256s', 'policy_sha256',
                 'finding_ids', 'reason', 'approved_via', 'decision_ref', 'decision_sha256',
                 'source_manifest_sha256', 'base_tree'},
    'verified': {'check_id', 'override_seq', 'verification_receipt_sha256', 'review_sha256',
                 'apply_sha256', 'tests_sha256', 'actual_manifest_sha256', 'actual_tree', 'verified_at'},
    'decision': {'decision', 'reason', 'approved_via', 'decision_ref', 'decision_sha256',
                 'verification_receipt_sha256'},
    'invalidated': {'reason', 'observation_sha256'},
    'discarded': {'reason', 'observation_sha256'},
}
ACTORS = {'sealed': {'mah'}, 'check_started': {'mah'}, 'check_finished': {'mah'},
          'override': {'user'}, 'verified': {'controller'}, 'decision': {'user'},
          'invalidated': {'mah'}, 'discarded': {'mah', 'user'}}


def _require(condition, reason):
    if not condition:
        raise LedgerError(20, reason)


def joint_expiry(verified_at):
    return timestamp(datetime.fromisoformat(verified_at) + timedelta(minutes=JOINT_ACCEPTANCE_MINUTES))


def _latest_joint_report(db, run_id):
    row = db.execute("SELECT detail_json FROM run_events WHERE run_id=? AND to_state='JOINT_REPORTED' "
                     "ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()
    return json.loads(row[0]) if row else None


CLOCK_ERROR = "系統時間早於驗收或報告時間，請先校正時間再試"
ENDED = "任務已結束，專案沒有改變，不需要再拒絕"
USED_REF = "這個決定代號已經用過，請核對原決定或使用新代號"
SOURCE_CHANGED = "專案檔案、HEAD 或 index 已變動，無法採納。作者仍可拒絕（reject）"


def current_report(pin, verification_sha):
    if pin and pin["verification_receipt_sha256"] == verification_sha:
        return pin


def require_unused_ref(db, ref):
    # The writer transaction serializes decisions across tasks. Older ledgers
    # may contain duplicates, so do not impose a unique index on their history.
    used = db.execute("""SELECT 1 FROM delivery_events WHERE kind='decision'
                         AND json_extract(payload_json,'$.decision_ref')=?
                         UNION ALL
                         SELECT 1 FROM run_events WHERE actor='user'
                         AND json_extract(detail_json,'$.decision.decision_ref')=? LIMIT 1""",
                      (ref, ref)).fetchone()
    from .relay_ledger import used_ref
    _require(not used and not used_ref(db, ref), USED_REF)


def previous_decision(db, run_id, action, ref, reason, report_sha, *, conflict_code=10):
    rows = db.execute("""SELECT payload_json FROM deliveries JOIN delivery_events USING(delivery_id)
                         WHERE run_id=? AND kind='decision'""", (run_id,)).fetchall()
    if not rows:
        return False
    _require(len(rows) == 1, "任務的最終決定紀錄不一致，請核對帳本")
    saved = json.loads(rows[0][0])
    if (saved["decision"], saved["decision_ref"], saved["reason"], saved.get("report_sha256")) != (
            action, ref, reason, report_sha):
        raise LedgerError(conflict_code, USED_REF if saved["decision_ref"] == ref else "任務已有最終決定，請核對原決定")
    return True


def _original_joint_grant(db, joint):
    original = db.execute(
        'SELECT g.*, c.status AS card_status FROM grants g JOIN cards c USING(card_id) '
        'WHERE g.grant_id=? AND g.card_id=? AND c.content_sha256=?',
        (joint.get('joint_grant_id'), joint.get('joint_card_id'), joint.get('joint_card_sha256'))).fetchone()
    _require(original is not None, '整合卡與原共同開發授權不符，請重新出卡')
    return original


@dataclass(frozen=True)
class JointConfirmation:
    """Passed by the joint flow, never parsed from a caller's decision file."""
    run_id: str
    decision: str
    approved_via: str
    approval_evidence: str
    report_sha256: str | None
    acceptance_sha256: str | None
    verification_sha256: str | None = field(default=None, kw_only=True)


@contextmanager
def bind_joint_verification(run_id, executed):
    """Bind this joint acceptance to the evidence just executed, including on local renewal."""
    token = _joint_execution.set((run_id, sha256(executed).hexdigest()))
    try:
        yield
    finally:
        _joint_execution.reset(token)


def _require_joint_execution(run_id, evidence_sha256):
    _require(_joint_execution.get() == (run_id, evidence_sha256),
             '共同開發驗收須使用本輪執行結果，請先查 mah joint status')


def _managed_joint(joint):
    # The joint command freezes a plan on the Worker card and links the two
    # grants on the integration card. Standalone collaboration lacks both.
    managed = {'integration_acceptance_plan', 'joint_card_id', 'joint_card_sha256', 'joint_grant_id'}
    return joint.get('version') == 2 or bool(managed.intersection(joint))


def _decision_grant(db, run_id):
    grant = db.execute('SELECT g.card_id, g.approved_via, g.dispatch_scope_json, g.approval_evidence, c.content_json '
                       'FROM grants g JOIN cards c USING(card_id) JOIN runs r USING(grant_id) WHERE r.run_id=?',
                       (run_id,)).fetchone()
    _require(grant is not None, 'Missing delivery grant')
    scope = json.loads(grant['dispatch_scope_json'] or '{}').get('delivery_scope', {})
    joint = scope.get('joint_task', {})
    original = json.loads(grant['content_json']).get('delivery_scope', {}).get('joint_task', {})
    if original.get('version') == 2 or (grant['approval_evidence'] or '').startswith('derived:'):
        _require(joint == original and joint.get('version') == 2, TEAM_ONLY)
    return grant, joint if _managed_joint(joint) else None


def require_manual_discard(db, run):
    if run['state'] == 'DELIVERED':
        _, joint = _decision_grant(db, run['run_id'])
        if joint and joint.get('version') == 2:
            raise LedgerError(20, '已交付的團隊 Run 不能標記失敗。拒絕整合請用 mah team reject，'
                                  f'放棄整個任務請用 mah grant close {joint["joint_grant_id"]}')


def _manual_required(db, grant, joint):
    if joint and joint.get('version') == 2:
        _require(joint.get('kind') == 'integration' and joint.get('integrated') is True, TEAM_ONLY)
    _require(joint and joint.get('integrated') is True, JOINT_ONLY)
    original = _original_joint_grant(db, joint)
    return any(g['approved_via'] != 'codex_prompt' for g in (original, grant))


def _require_joint_approval(db, grant, joint, payload):
    manual = _manual_required(db, grant, joint)
    via, evidence = payload.get('approved_via'), payload.get('approval_evidence')
    _require((via == 'manual_cli' and evidence == TERMINAL_EVIDENCE)
             or (not manual and via == 'codex_prompt' and evidence == DESKTOP_APPROVAL_EVIDENCE),
             '共同開發決定缺少必要的核准或終端確認紀錄，請重新出卡')


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 2048


def _hashes(value, *, nonempty=True):
    return (isinstance(value, dict) and (bool(value) or not nonempty)
            and all(_text(k) and valid_id(SHA256, v) for k, v in value.items()))


def _modules(modules):
    _require(isinstance(modules, list), 'Configured modules must be a list')
    for item in modules:
        _require(isinstance(item, dict) and item.keys() == {'name', 'version', 'ruleset_sha256', 'config_sha256'}
                 and all(_text(item.get(k)) for k in ('name', 'version'))
                 and all(valid_id(SHA256, item.get(k)) for k in ('ruleset_sha256', 'config_sha256')),
                 'Invalid configured module identity')
    _require(len({m['name'] for m in modules}) == len(modules), 'Duplicate module name')


def _typed_payload(kind, actor, payload):
    _require(kind in FIELDS and actor in ACTORS[kind], 'Unknown event kind or actor')
    try:
        payload = json.loads(json.dumps(payload, allow_nan=False))
    except (ValueError, TypeError, RecursionError) as exc:
        raise LedgerError(20, 'Invalid event JSON') from exc
    required = COMMON | FIELDS[kind]
    if kind == 'check_started' and isinstance(payload, dict) and RESTART & payload.keys():
        required |= RESTART
    if kind == 'verified' and isinstance(payload, dict) and 'previous_verification_sha256' in payload:
        required |= {'previous_verification_sha256'}
    if kind == 'decision' and isinstance(payload, dict) and payload.get('decision') == 'accept_and_apply':
        required |= DECISION_APPLY
        if DECISION_REPORT & payload.keys():
            required |= DECISION_REPORT
    _require(isinstance(payload, dict) and payload.keys() == required
             and type(payload['schema_version']) is int and payload['schema_version'] == 1,
             'Event payload does not match its versioned whitelist')
    for key, value in payload.items():
        if key.endswith('_sha256'):
            _require((kind == 'decision' and key == 'verification_receipt_sha256' and value is None)
                     or valid_id(SHA256, value), 'Invalid event hash: ' + key)
        if key in {'source_head', 'base_tree', 'candidate_tree', 'actual_tree'}:
            _require(valid_id(TREE, value), 'Invalid Git tree/head')
    for key in ('check_id', 'previous_check_id'):
        if key in payload:
            _require(valid_id(ID, payload[key]), 'Invalid check ID')
    if 'predecessor_seq' in payload:
        _require(type(payload['predecessor_seq']) is int and payload['predecessor_seq'] > 0,
                 'Invalid check predecessor')
    if 'input_digests' in payload:
        _require(_hashes(payload['input_digests']) and payload['input_digests'].keys() <= {'diff', 'worktree'},
                 'Invalid input digests')
    if kind == 'sealed':
        _modules(payload['modules'])
    if kind in {'override', 'decision'}:
        _require(all(_text(payload[k]) for k in ('reason', 'decision_ref'))
                 and payload['approved_via'] in {'codex_prompt', 'manual_cli', 'windows_gui'}
                 and not payload['decision_ref'].lower().startswith(('card:', 'grant:')),
                 'An explicit delivery decision is required; card approval is not a decision')
    if kind == 'override':
        ids = payload['finding_ids']
        _require(isinstance(ids, list) and ids and all(_text(i) for i in ids)
                 and len(set(ids)) == len(ids) and _hashes(payload['report_sha256s']), 'Invalid finding/report binding')
    if kind == 'check_finished':
        checks = payload['core_checks']
        _require(isinstance(checks, dict) and checks.keys() == CORE and all(type(v) is bool for v in checks.values())
                 and payload['checker_exited'] is True, 'Completed core and checker exit evidence required')
        for module in payload['result'].get('modules', []):
            if 'report_base64' in module:
                try:
                    raw = base64.b64decode(module.pop('report_base64'), validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise LedgerError(20, 'Invalid raw report encoding') from exc
                _require(sha256(raw).hexdigest() == module.get('report_sha256'), 'Raw report hash mismatch')
    if kind == 'verified':
        _require(payload['override_seq'] is None or (type(payload['override_seq']) is int and payload['override_seq'] > 0),
                 'Invalid override sequence')
        try:
            verified_at = datetime.fromisoformat(payload['verified_at'])
            _require(verified_at.utcoffset() is not None and verified_at.utcoffset().total_seconds() == 0,
                     'Verification timestamp must be UTC')
        except (ValueError, TypeError) as exc:
            raise LedgerError(20, 'Invalid verification timestamp') from exc
    if kind == 'decision':
        _require(payload['decision'] in {'accept', 'accept_and_apply', 'reject'}, 'Invalid decision')
        if payload['decision'] == 'accept_and_apply':
            try:
                expires_at = datetime.fromisoformat(payload['expires_at'])
                _require(expires_at.utcoffset() is not None and expires_at.utcoffset().total_seconds() == 0,
                         'Decision expiry timestamp must be UTC')
            except (ValueError, TypeError) as exc:
                raise LedgerError(20, 'Invalid decision expiry timestamp') from exc
    if kind in {'invalidated', 'discarded'}:
        _require(_text(payload['reason']), 'An invalidation/discard reason is required')
    return payload


def _payload(kind, actor, payload):
    try:
        return _typed_payload(kind, actor, payload)
    except (TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise LedgerError(20, 'Malformed typed event payload') from exc


def _events(db, delivery_id):
    return [dict(row) | {'payload': json.loads(row['payload_json'])} for row in db.execute(
        'SELECT * FROM delivery_events WHERE delivery_id=? ORDER BY seq', (delivery_id,))]


def project(events):
    """Pure projection; no persistent delivery state or projection cache."""
    out = dict(seq=0, validity='valid', gate='pending', accepted='pending', override_applied=False,
               override_seq=None, verified=False, check_id=None, verified_at=None)
    for item in events:
        kind, p = item['kind'], item['payload']
        out['seq'] = item['seq']
        if kind == 'check_started':
            out.update(gate='pending', check_id=p['check_id'], override_applied=False, override_seq=None)
        elif kind == 'check_finished':
            out['gate'] = p['result']['verdict'].lower()
        elif kind == 'override':
            out.update(gate='ready', override_applied=True, override_seq=item['seq'])
        elif kind == 'verified':
            out.update(verified=True, verified_at=p['verified_at'])
        elif kind == 'decision':
            out['accepted'] = 'accepted' if p['decision'] in {'accept', 'accept_and_apply'} else 'rejected'
        elif kind in {'invalidated', 'discarded'}:
            out['validity'] = ('discarded' if kind == 'discarded' else
                               'stale' if p['reason'] == 'stale' else 'invalid')
    if out['validity'] != 'valid':
        out.update(gate='blocked', override_applied=False, override_seq=None)
    return out


def _gate(result, sealed):
    """Validate the check runner shape and recompute override eligibility, never trust pass strings."""
    allowed = {'verdict', 'category', 'modules', 'protocol_revision', 'schema_sha256s', 'policy_sha256',
               'coverage', 'notice', 'reason'}
    _require(isinstance(result, dict) and result.keys() <= allowed and result.get('verdict') in {'READY', 'BLOCKED'}
             and isinstance(result.get('modules'), list) and result.get('protocol_revision') == PROTOCOL_REVISION,
             'Invalid checker result')
    _require('policy_sha256' not in result or result['policy_sha256'] == sealed['policy_sha256'], 'Result policy changed')
    category = result.get('category')
    _require(category in {None, 'finding_high', 'artifact_invalid', 'stale', 'core_failed', 'checker_error'},
             'Unknown gate error category')
    configured = {m['name']: m for m in sealed['modules']}
    complete, reports, findings, seen = True, {}, set(), set()
    for module in result['modules']:
        allowed_module = {'name', 'version', 'ruleset_sha256', 'config_sha256', 'verdict', 'material_sha256s',
                          'report_sha256', 'report_base64', 'coverages', 'findings', 'failed', 'diagnostics', 'reason', 'category'}
        _require(isinstance(module, dict) and module.keys() <= allowed_module, 'Invalid checker module result')
        name = module.get('name')
        _require(name in configured and name not in seen and
                 all(module.get(k) == v for k, v in configured[name].items()), 'Module identity/policy changed')
        seen.add(name)
        module_ok = (module.get('failed') is False and 'reason' not in module
                     and module.get('category') in {None, 'finding_high'}
                     and valid_id(SHA256, module.get('report_sha256'))
                     and isinstance(module.get('findings'), list)
                     and isinstance(module.get('coverages'), list) and bool(module['coverages'])
                     and set(module['coverages']) <= {'diff', 'worktree'}
                     and _hashes(module.get('material_sha256s')))
        complete &= module_ok
        if not module_ok:
            continue
        reports[name] = module['report_sha256']
        high = False
        for finding in module['findings']:
            _require(isinstance(finding, dict) and _text(finding.get('id')) and finding.get('module') == name
                     and finding.get('severity') in {'critical', 'high', 'medium', 'low', 'info'}, 'Invalid checker finding')
            if finding['severity'] in {'high', 'critical'}:
                _require(finding['id'].startswith(module['report_sha256'] + ':'), 'Finding/report hash mismatch')
                _require(finding['id'] not in findings, 'Duplicate blocking finding')
                findings.add(finding['id'])
                high = True
        _require(module.get('verdict') == ('BLOCKED' if high else 'READY') and
                 module.get('category') == ('finding_high' if high else None), 'Module verdict contradicts findings')
    complete &= seen == configured.keys()
    if category not in {'artifact_invalid', 'stale', 'core_failed', 'checker_error'}:
        _require(complete and result.get('policy_sha256') == sealed['policy_sha256']
                 and _hashes(result.get('schema_sha256s')), 'Gate is missing complete bound module/schema evidence')
        _require(category == ('finding_high' if findings else None) and
                 result['verdict'] == ('BLOCKED' if findings else 'READY'), 'Gate verdict contradicts findings')
        if not configured:
            _require(result.get('coverage') == 'core-only' and not result['modules'], 'Invalid core-only coverage')
        else:
            _require(isinstance(result.get('coverage'), list) and
                     set(result['coverage']) == {c for m in result['modules'] for c in m['coverages']},
                     'Gate coverage contradicts modules')
    else:
        _require(result['verdict'] == 'BLOCKED', 'Errors cannot be READY')
    return complete and category == 'finding_high' and bool(findings), reports, findings


def require_run_evidence(db, run, state, evidence):
    """Pure SQL guard shared by *all* Run transition entry points."""
    _require(run['template'] == 'delegate-implement' and isinstance(evidence, dict), 'Delivery evidence required')
    row = db.execute('SELECT * FROM deliveries WHERE run_id=?', (run['run_id'],)).fetchone()
    _require(row is not None, 'A sealed delivery is required')
    history = _events(db, row['delivery_id'])
    view = project(history)
    _require(history and evidence == {'delivery_id': row['delivery_id'], 'delivery_seq': history[-1]['seq'],
                                     'receipt_sha256': row['receipt_sha256']}, 'Stale or missing delivery evidence')
    if state == 'DELIVERED':
        p = history[-1]['payload']
        _require(run['state'] == 'COLLECTING' and history[-1]['kind'] == 'check_finished'
                 and view['validity'] == 'valid' and view['gate'] in {'ready', 'blocked'}
                 and p['checker_exited'] is True and all(p['core_checks'].values())
                 and p['result'].get('category') in {None, 'finding_high', 'checker_error'}, 'First complete gate is required')
    elif state == 'SUCCEEDED':
        _require(run['state'] == 'DELIVERED' and history[-1]['kind'] == 'verified'
                 and view['validity'] == 'valid' and view['gate'] == 'ready', 'Bound verification event required')
    else:
        _require(history[-1]['kind'] in {'invalidated', 'discarded'}
                 or (history[-1]['kind'] == 'decision' and history[-1]['payload']['decision'] == 'reject'),
                 'A failure must bind an invalidation, discard or rejection')


class SourceChanged(LedgerError):
    """A completed comparison found a different source."""
    changed_files = ()


class DeliveryLedger:
    def __init__(self, ledger, runs_root):
        self.ledger, self.database = ledger, ledger.database
        self.root = Path(runs_root).resolve()

    def _seal(self, row):
        # The collector publishes exactly this path. No arbitrary paths are persisted in SQL.
        return SealedDelivery(row['run_id'], self.root / row['run_id'] / 'delivery' / row['run_id'], row['receipt_sha256'])

    def _check_evidence(self, sealed, payload):
        """Read service-owned control archives, never Worker paths or arbitrary DB paths.

        checks/<check_id>/ contains policy.json, core.receipt.json (the common
        binding plus checks), check.receipt.json (event payload minus its own
        check_receipt_sha256), and reports/<raw-sha256>.sarif. The delivery service publishes these
        bytes before append; the ledger only verifies them, and never runs a checker.
        """
        folder = self.root / sealed.run_id / 'checks' / payload['check_id']
        def read(name):
            raw = dw._read(folder, name, 32 * 1024 * 1024, check_streams=True)
            _require(raw is not None, 'Missing archived check evidence: ' + name)
            return raw
        core = read('core.receipt.json')
        expected_core = {k: payload[k] for k in ('schema_version', 'receipt_sha256', 'check_id', 'input_digests', 'policy_sha256')}
        expected_core['checks'] = payload['core_checks']
        check = read('check.receipt.json')
        _require(sha256(core).hexdigest() == payload['core_receipt_sha256']
                 and core == dw.canonical(expected_core)
                 and sha256(check).hexdigest() == payload['check_receipt_sha256']
                 and check == dw.canonical({k: v for k, v in payload.items() if k != 'check_receipt_sha256'})
                 and sha256(read('policy.json')).hexdigest() == payload['policy_sha256'], 'Archived check receipt binding mismatch')
        result = payload['result']
        if 'schema_sha256s' in result:
            _require(result['schema_sha256s'] == {p.name: sha256(p.read_bytes()).hexdigest()
                     for p in validator.SCHEMA_DIR.glob('*.json')}, 'Delivery protocol schema binding mismatch')
        for module in result['modules']:
            if 'report_sha256' not in module:
                continue
            _require(valid_id(SHA256, module['report_sha256']), 'Invalid raw report hash')
            raw = read('reports/' + module['report_sha256'] + '.sarif')
            _require(sha256(raw).hexdigest() == module['report_sha256'], 'Archived raw report hash mismatch')
            if module.get('category') == 'checker_error':
                continue  # Preserve malformed/error reports, but they can never authorize an override.
            matches = False
            for kind, digest in payload['input_digests'].items():
                request = dict(schema_version='1.0', scan_id=payload['check_id'],
                    artifact=dict(kind=kind, path=str(sealed.path / ('artifact.patch' if kind == 'diff' else 'candidate'))),
                    base_manifest_path=str(sealed.path / 'base.manifest.json'),
                    candidate_manifest_path=str(sealed.path / 'candidate.manifest.json'), input_digest=digest,
                    policy=dict(id='delivery-v1', config_path=str(folder / 'policy.json')))
                try:
                    scan = validator.validate_input(request, sealed.path / 'artifact.patch')
                    report = validator.validate_report(raw, scan, (module['name'], module['version'], module['ruleset_sha256']))
                    matches |= all(json.loads(json.dumps(value)) == module.get(key) for key, value in asdict(report).items())
                except validator.ProtocolError:
                    continue
            _require(matches, 'Checker module projection does not match its archived SARIF bytes')

    @staticmethod
    def _source_binding(sealed):
        snapshot = validator.decode_json(dw._read(sealed.path, 'snapshot.receipt.json', 32 * 1024 * 1024, check_streams=True))
        source = validator.decode_json(dw._read(sealed.path, 'source.manifest.json', 32 * 1024 * 1024, check_streams=True))
        repo = Path(snapshot['repo_path'])
        if dw._identity(dw._directory(repo)) != snapshot['repo_identity']:
            raise SourceChanged(20, 'Source identity changed; invalidate')
        observed = dw._source(repo, snapshot['read_scope'], snapshot['write_scope'],
                              dw._limits(snapshot['limits']), source['excluded'], portable=source.get('portable_ignore'))[0]
        if observed != source:
            error = SourceChanged(20, 'Selected source or HEAD/index changed; invalidate')
            error.changed_files = sorted(path for path, entry in source["files"].items()
                                         if observed["files"].get(path) != entry)
            raise error

    def show(self, delivery_id):
        with closing(connect(self.database)) as db:
            row = db.execute('SELECT * FROM deliveries WHERE delivery_id=?', (delivery_id,)).fetchone()
            _require(row is not None, 'Delivery does not exist')
            return dict(row) | project(_events(db, delivery_id))

    def latest_joint_report(self, run_id):
        with closing(connect(self.database)) as db:
            return _latest_joint_report(db, run_id)

    def joint_requires_manual(self, run_id):
        with closing(connect(self.database)) as db:
            return _manual_required(db, *_decision_grant(db, run_id))

    def require_joint_approval(self, run_id, payload):
        with closing(connect(self.database)) as db:
            _require_joint_approval(db, *_decision_grant(db, run_id), payload)

    def check_joint_source(self, sealed):
        try:
            self._source_binding(sealed)
        except (LedgerError, OSError, ValueError) as exc:
            raise LedgerError(20, SOURCE_CHANGED) from exc

    @staticmethod
    def require_direct_decision(db, run_id):
        _, joint = _decision_grant(db, run_id)
        _require(not joint or joint.get('version') != 2, TEAM_ONLY)
        _require(joint is None, JOINT_ONLY)

    def record_joint_report(self, view, report):
        """Pin the presented revision in the same database that consumes the decision."""
        with transaction(self.database) as db:
            history = _events(db, view['delivery_id'])
            latest = history[-1]
            receipt = report['receipt']
            acceptance = receipt['acceptance']
            _, joint = _decision_grant(db, view['run_id'])
            _require(receipt.get("imports") == (joint or {}).get("imports"), "報告與授權的匯入參考不符")
            team = joint and joint.get('version') == 2
            previous = _latest_joint_report(db, view['run_id'])
            reopening = bool(previous and previous['report_sha256'] == report['report_sha256'])
            if team:
                from .team_delivery import require_team_report
                require_team_report(db, self, view, report, reopening=reopening)
            else:
                _require(receipt.get('format') != 'team-report-v1', TEAM_ONLY)
            now = timestamp(self.ledger.clock())
            _require(latest['seq'] == view['seq'] and latest['kind'] == 'verified'
                     and latest['payload']['verification_receipt_sha256'] == acceptance['verification_receipt_sha256']
                     and latest['payload']['verified_at'] == acceptance['verified_at']
                     and now < joint_expiry(latest['payload']['verified_at']) == acceptance['expires_at'],
                     'Joint verification changed or expired before publication')
            _require(now >= acceptance['verified_at'], CLOCK_ERROR)
            if reopening:
                return
            # An older hash must never become current again, even if the clock repeats.
            reused = db.execute("""SELECT 1 FROM run_events WHERE run_id=? AND to_state='JOINT_REPORTED'
                                   AND json_extract(detail_json,'$.report_sha256')=? LIMIT 1""",
                                (view['run_id'], report['report_sha256'])).fetchone()
            _require(not reused, "報告版本已被取代，請先校正時間再試")
            pin = {key: receipt[key] for key in ('acceptance_sha256', 'subject_sha256', 'plan_sha256', 'gate_sha256')}
            pin.update(report_sha256=report['report_sha256'],
                       verification_receipt_sha256=latest['payload']['verification_receipt_sha256'])
            if team:
                pin['discussion_head'] = receipt['summary']['discussion']['head']
            event(db, view['run_id'], now, 'SUCCEEDED', 'JOINT_REPORTED', pin)

    @staticmethod
    def _replay(db, delivery_id, operation_id, kind, actor, payload):
        row = db.execute('SELECT * FROM delivery_events WHERE operation_id=?', (operation_id,)).fetchone()
        if row is not None:
            _require((row['delivery_id'], row['kind'], row['actor'], row['payload_json']) ==
                     (delivery_id, kind, actor, dump(payload)), 'Operation ID already has different content')
            return dict(row)

    @staticmethod
    def _insert(db, delivery_id, seq, operation_id, kind, actor, now, payload):
        db.execute('INSERT INTO delivery_events VALUES (?,?,?,?,?,?,?)',
                   (delivery_id, seq, operation_id, kind, actor, now, dump(payload)))
        return dict(db.execute('SELECT * FROM delivery_events WHERE operation_id=?', (operation_id,)).fetchone())

    def seal(self, sealed, *, delivery_id, operation_id, policy_sha256, modules=(), expected_seq=0):
        _require(isinstance(sealed, SealedDelivery) and valid_id(ID, delivery_id) and valid_id(ID, operation_id)
                 and type(expected_seq) is int and expected_seq == 0, 'Invalid seal operation')
        _require(sealed.path == self._seal({'run_id': sealed.run_id, 'receipt_sha256': sealed.receipt_sha256}).path,
                 'Delivery archive must use its derived Run path')
        receipt = verify_delivery(sealed)  # potentially expensive: OUTSIDE the transaction
        _require(isinstance(receipt, dict) and FIELDS['sealed'] - {'policy_sha256', 'modules'} <= receipt.keys(),
                 'Malformed delivery receipt fields')
        payload = _payload('sealed', 'mah', {k: receipt[k] for k in FIELDS['sealed'] - {'policy_sha256', 'modules'}} |
                           dict(schema_version=1, receipt_sha256=sealed.receipt_sha256,
                                policy_sha256=policy_sha256, modules=list(modules)))
        with transaction(self.database) as db:
            replay = self._replay(db, delivery_id, operation_id, 'sealed', 'mah', payload)
            if replay is not None:
                return replay
            run = db.execute('SELECT * FROM runs WHERE run_id=?', (sealed.run_id,)).fetchone()
            _require(run is not None and run['state'] == 'COLLECTING' and run['template'] == 'delegate-implement'
                     and run['workspace_kind'] == 'disposable_worktree', 'A collecting directory-v1 delegate Run is required')
            grant = db.execute('SELECT * FROM grants JOIN cards USING(card_id) WHERE grant_id=?', (run['grant_id'],)).fetchone()
            _require(grant is not None and payload['card_sha256'] == grant['content_sha256']
                     and all(payload[k] == run[k] for k in ('task_sha256', 'grant_id', 'adapter', 'model_requested')),
                     'Delivery authorization does not match this Run/Grant/card')
            _require(not db.execute('SELECT 1 FROM deliveries WHERE run_id=? OR delivery_id=?',
                                    (sealed.run_id, delivery_id)).fetchone(), 'Each Run has exactly one immutable delivery')
            now = timestamp(self.ledger.clock())
            db.execute('INSERT INTO deliveries VALUES (?,?,?,?)', (delivery_id, sealed.run_id, now, sealed.receipt_sha256))
            db.execute('UPDATE runs SET result_sha256=? WHERE run_id=?', (receipt['result_sha256'], sealed.run_id))
            return self._insert(db, delivery_id, 1, operation_id, 'sealed', 'mah', now, payload)

    def append(self, delivery_id, *, expected_seq, operation_id, kind, payload, actor='mah', joint_confirmation=None):
        _require(valid_id(ID, delivery_id) and valid_id(ID, operation_id) and type(expected_seq) is int
                 and expected_seq > 0 and kind != 'sealed', 'Invalid append operation')
        payload = _payload(kind, actor, payload)
        # Only the in-memory confirmation can add these fields to a whitelisted decision.
        if joint_confirmation is not None:
            consent = joint_confirmation
            _require(kind == 'decision' and isinstance(consent, JointConfirmation)
                     and consent.decision == payload['decision'] and consent.approved_via == payload['approved_via'],
                     '共同開發決定與確認內容不符')
            payload['approval_evidence'] = consent.approval_evidence
            if consent.decision == 'reject' and consent.report_sha256 is not None:
                payload.update(report_sha256=consent.report_sha256, acceptance_sha256=consent.acceptance_sha256)
            _require(all(payload.get(k) == getattr(consent, k) for k in DECISION_REPORT),
                     '請重新查看最新報告，再確認共同開發決定')
        with closing(connect(self.database)) as db:
            replay = self._replay(db, delivery_id, operation_id, kind, actor, payload)
            if replay is not None:
                return replay
            row = db.execute('SELECT * FROM deliveries WHERE delivery_id=?', (delivery_id,)).fetchone()
            _require(row is not None, 'Delivery does not exist')
            sealed = self._seal(row)
        if kind not in {'invalidated', 'discarded'} and not (kind == 'decision' and payload['decision'] == 'reject'):
            verify_delivery(sealed)  # Team decisions additionally recheck the seal under the writer lock.
            if not (kind == 'decision' and payload['decision'] in {'accept', 'accept_and_apply'}):
                self._source_binding(sealed)
        if kind == 'check_finished':
            self._check_evidence(sealed, payload)
        if kind == 'check_started' and 'previous_check_id' in payload:
            staging = self.root / sealed.run_id / 'checks' / (payload['previous_check_id'] + '.pending')
            raw = dw._read(staging, 'LAUNCHED', check_streams=True)
            _require(raw is not None and sha256(raw).hexdigest() == payload['interrupted_launch_sha256'],
                     'Interrupted launch record hash mismatch')
            try:
                record = validator.decode_json(raw)
            except ValueError as exc:
                raise LedgerError(20, 'Invalid interrupted launch record') from exc
            binding = dict(delivery_id=delivery_id, check_id=payload['previous_check_id'],
                           receipt_sha256=sealed.receipt_sha256, input_digests=payload['input_digests'],
                           policy_sha256=payload['policy_sha256'])
            _require(isinstance(record, dict) and type(record.get('version')) is int and record['version'] == 1
                     and record.get('binding') == binding, 'Invalid launch record for pending check')
        with transaction(self.database) as db:
            replay = self._replay(db, delivery_id, operation_id, kind, actor, payload)
            if replay is not None:
                return replay
            history = _events(db, delivery_id)
            view = project(history)
            _require(view['seq'] == expected_seq, 'Delivery CAS conflict; reread its projection')
            _require(payload['receipt_sha256'] == row['receipt_sha256'], 'Delivery receipt mismatch')
            run = db.execute('SELECT * FROM runs WHERE run_id=?', (row['run_id'],)).fetchone()
            if joint_confirmation is not None:
                _require(joint_confirmation.run_id == run['run_id'], '共同開發確認屬於另一項交付')
            now, seq = timestamp(self.ledger.clock()), expected_seq + 1
            try:
                self._validate(db, run, history, view, kind, payload, now=now, consent=joint_confirmation)
                if kind == 'decision' and joint_confirmation is not None:
                    _, joint = _decision_grant(db, run['run_id'])
                    if joint and joint.get('version') == 2:
                        now = timestamp(self.ledger.clock())
                        _require(not view['verified'] or now >= view['verified_at'], CLOCK_ERROR)
                        if payload['decision'] != 'reject':
                            _require(view['verified_at'] <= now < joint_expiry(view['verified_at']),
                                     '團隊驗收已過期，請重新驗收')
            except (TypeError, KeyError, AttributeError) as exc:
                raise LedgerError(20, 'Malformed delivery evidence') from exc
            saved = self._insert(db, delivery_id, seq, operation_id, kind, actor, now, payload)
            evidence = dict(delivery_id=delivery_id, delivery_seq=seq, receipt_sha256=row['receipt_sha256'])
            if kind == 'check_finished':
                bad = (not all(payload['core_checks'].values()) or
                       payload['result'].get('category') in {'artifact_invalid', 'stale', 'core_failed'})
                if bad:
                    reason = 'stale' if payload['result'].get('category') == 'stale' else 'core_failed'
                    invalid = dict(schema_version=1, receipt_sha256=row['receipt_sha256'], reason=reason,
                                   observation_sha256=payload['check_receipt_sha256'])
                    invalid_id = 'invalidated:' + sha256(operation_id.encode()).hexdigest()
                    self._insert(db, delivery_id, seq + 1, invalid_id, 'invalidated', 'mah', now, invalid)
                    evidence['delivery_seq'] = seq + 1
                    self.ledger._transition(db, run, 'FAILED', reason=reason, evidence=evidence)
                elif run['state'] == 'COLLECTING':
                    self.ledger._transition(db, run, 'DELIVERED', reason='delivery_gate_complete', evidence=evidence)
                if not bad and payload['result']['verdict'] != 'READY':
                    self.ledger._cancel_inactive_teams(db, now, failed_grant=run['grant_id'])
            elif kind == 'verified' and not view['verified']:
                self.ledger._transition(db, run, 'SUCCEEDED', reason='delivery_verified', evidence=evidence)
            elif kind in {'invalidated', 'discarded'} and run['state'] in {'COLLECTING', 'DELIVERED'}:
                self.ledger._transition(db, run, 'FAILED', reason=payload['reason'], evidence=evidence)
            elif kind == 'decision':
                accepted = payload['decision'] in {'accept', 'accept_and_apply'}
                if not accepted:
                    discarded = dict(schema_version=1, receipt_sha256=row['receipt_sha256'], reason='user_rejected',
                                     observation_sha256=payload['decision_sha256'])
                    self._insert(db, delivery_id, seq + 1, 'discarded:' + sha256(operation_id.encode()).hexdigest(),
                                 'discarded', 'user', now, discarded)
                    evidence['delivery_seq'] = seq + 1
                if not accepted and run['state'] in {'COLLECTING', 'DELIVERED'}:
                    self.ledger._transition(db, run, 'FAILED', reason='delivery_rejected', evidence=evidence)
                db.execute('UPDATE runs SET acceptance_status=?, acceptance_reason=? WHERE run_id=?',
                           ('ACCEPTED' if accepted else 'REJECTED', payload['reason'], run['run_id']))
                if payload['decision'] == 'accept_and_apply' and 'approval_evidence' in payload:
                    # A crash before the writer starts must still be visible to the next controller.
                    evidence['joint_writeback_pending'] = True
                event(db, run['run_id'], now, run['state'], 'ACCEPTED' if accepted else 'REJECTED', evidence, actor='user')
            return saved

    @staticmethod
    def _relay_task(db, run):
        row = db.execute('SELECT dispatch_scope_json FROM grants WHERE grant_id=?', (run['grant_id'],)).fetchone()
        return json.loads(row[0] or '{}').get('delivery_scope', {}).get('relay_task') if row else None

    def _validate(self, db, run, history, view, kind, p, *, now=None, consent=None):
        sealed = history[0]['payload']
        if kind in {'verified', 'decision', 'override'}:
            relay = self._relay_task(db, run)
            if relay:
                from .relay_ledger import require_turn
                require_turn(db, run['run_id'], relay['task_id'])
        if kind in {'discarded', 'invalidated'} and p['reason'] == 'verification_failed':
            _, joint = _decision_grant(db, run['run_id'])
            if joint is not None:
                _require_joint_execution(run['run_id'], p['observation_sha256'])
        elif kind == 'discarded':
            # A pending delivery may have become DELIVERED since resolve inspected it.
            require_manual_discard(db, run)
        if kind == 'invalidated':
            return  # never rewrite success/acceptance history, but block future access
        _require(view['validity'] == 'valid' or (kind == 'decision' and p['decision'] == 'reject'),
                 'Invalidated/discarded deliveries cannot be revived')
        if kind == 'decision':
            _require(run['acceptance_status'] == 'PENDING', 'A decision is already final')
            grant, joint = _decision_grant(db, run['run_id'])
            require_unused_ref(db, p['decision_ref'])
            if joint:
                _require(not view['verified'] or now >= view['verified_at'], CLOCK_ERROR)
            if joint and joint.get('version') == 2:
                from .team_delivery import require_team_decision
                require_team_decision(db, self, run, p, consent)
            _require(p['decision_ref'] not in {run['grant_id'], grant['card_id'], sealed['card_sha256']},
                     'Card approval cannot be reused as a final decision')
            if p['decision'] in {'accept', 'accept_and_apply'}:
                verified = next((e['payload'] for e in reversed(history) if e['kind'] == 'verified'), None)
                _require(run['state'] == 'SUCCEEDED' and view['verified'] and view['gate'] == 'ready'
                         and verified['verification_receipt_sha256'] == p['verification_receipt_sha256'], 'Verified receipt required')
                if p['decision'] == 'accept_and_apply':
                    _require(now is not None and datetime.fromisoformat(now) < datetime.fromisoformat(p['expires_at']),
                             'Decision or verification has expired')
                    if joint is not None:
                        pin = _latest_joint_report(db, run['run_id'])
                        _require(pin and all(p.get(k) == pin[k] for k in (*DECISION_REPORT, 'verification_receipt_sha256'))
                                 and p['expires_at'] == joint_expiry(verified['verified_at']),
                                 'Latest joint report and verification required')
            else:
                _require(p['verification_receipt_sha256'] is None, 'Rejection must not claim a verification receipt')
            if joint is not None:
                _require('approval_evidence' in p and p['decision'] in {'accept_and_apply', 'reject'}, JOINT_ONLY)
                _require_joint_approval(db, grant, joint, p)
                if p['decision'] == 'reject':
                    pin = _latest_joint_report(db, run['run_id'])
                    verified = next((e['payload'] for e in reversed(history) if e['kind'] == 'verified'), None)
                    verification = verified and verified['verification_receipt_sha256']
                    _require(consent and consent.verification_sha256 == verification, '確認期間驗收已更新，請重新確認')
                    if joint.get('version') != 2:
                        original = _original_joint_grant(db, joint)
                        _require(original['status'] not in ('CLOSED', 'SUPERSEDED') and not original['superseded_by']
                                 and not any(e['kind'] in ('discarded', 'invalidated') and
                                             e['payload']['reason'] == 'verification_failed' for e in history), ENDED)
                    pin = current_report(pin, verification)
                    _require((not pin and not DECISION_REPORT.intersection(p))
                             or (pin and all(p.get(k) == pin[k] for k in DECISION_REPORT)),
                             '請重新查看最新報告，再確認拒絕')
            else:
                _require('approval_evidence' not in p, '共同開發確認屬於另一項交付')
            return
        renewal = kind == 'verified' and 'previous_verification_sha256' in p
        if kind == 'verified':
            grant = db.execute('SELECT dispatch_scope_json FROM grants WHERE grant_id=?', (run['grant_id'],)).fetchone()
            scope = json.loads(grant[0] or '{}').get('delivery_scope', {})
            joint = scope.get('joint_task', {})
            if joint.get('version') == 2:
                # First verification also checks the complete team binding in _transition.
                # The Git tree binds paths, blobs and executable bits, including mode-only changes.
                _require(p['actual_tree'] == sealed['candidate_tree']
                         and p['actual_manifest_sha256'] == sealed['candidate_manifest_sha256'],
                         '團隊驗收的檔案與模式必須符合封存交付')
                _require(not renewal or joint.get('kind') == 'integration', TEAM_ONLY)
                if joint.get('kind') == 'integration':
                    from .team_delivery import require_team_verification
                    require_team_verification(db, self, run, renewal)
            elif 'joint_card_id' in joint or 'joint_grant_id' in joint:
                original = _original_joint_grant(db, joint)
                # Check the original approval under the same writer lock as the new event.
                expired = original['expires_at'] <= now
                _require(original['card_status'] == 'APPROVED' and original['status'] in ('ACTIVE', 'EXHAUSTED')
                         and (not expired or (renewal and original['status'] == 'EXHAUSTED'
                                              and original['used_dispatches'] == original['max_dispatches'] == 1)),
                         'Joint approval expired or closed')
            if _managed_joint(joint):
                _require_joint_execution(run['run_id'], p['review_sha256'])
        if renewal:
            previous = history[-1]['payload']
            if relay:
                _require_joint_execution(run['run_id'], p['review_sha256'])
            _require((relay or (joint.get('integrated') is True and 'joint_card_id' in joint))
                     and scope['acceptance_plan']
                     and run['state'] == 'SUCCEEDED' and run['acceptance_status'] == 'PENDING'
                     and history[-1]['kind'] == 'verified' and view['accepted'] == 'pending'
                     and previous['verification_receipt_sha256'] == p['previous_verification_sha256']
                     and joint_expiry(previous['verified_at']) <= p['verified_at'] <= now
                     and all(p[k] == previous[k] for k in ('actual_tree', 'actual_manifest_sha256', 'apply_sha256'))
                     and p['actual_tree'] == sealed['candidate_tree']
                     and p['actual_manifest_sha256'] == sealed['candidate_manifest_sha256']
                     and all(e['payload']['review_sha256'] != p['review_sha256']
                             and e['payload']['tests_sha256'] != p['tests_sha256']
                             for e in history if e['kind'] == 'verified'),
                     'Renewal requires expired pending joint verification of the same candidate')
        else:
            _require(run['state'] in {'COLLECTING', 'DELIVERED'}, 'Run no longer permits delivery work')
        if kind == 'discarded':
            return
        started = next((e for e in reversed(history) if e['kind'] == 'check_started'), None)
        finished = next((e for e in reversed(history) if e['kind'] == 'check_finished'), None)
        pending = started is not None and (finished is None or started['seq'] > finished['seq'])
        if kind == 'check_started':
            # A replacement closes the prior attempt and becomes pending in one append.
            previous = started['payload']['check_id'] if pending else None
            _require(p['predecessor_seq'] == view['seq'] and
                     p.get('previous_check_id') == previous and
                     (not pending or all(p[k] == started['payload'][k] for k in ('input_digests', 'policy_sha256'))) and
                     not any(e['kind'] == 'check_started' and e['payload']['check_id'] == p['check_id'] for e in history),
                     'A check is already pending or its ID/predecessor was reused')
        elif kind == 'check_finished':
            _require(pending and p['predecessor_seq'] == started['seq'] and
                     all(p[k] == started['payload'][k] for k in ('check_id', 'input_digests', 'policy_sha256')),
                     'Finished result is not for the latest pending check')
            _gate(p['result'], sealed)
        elif kind in {'override', 'verified'}:
            _require(not pending and finished is not None and p['check_id'] == view['check_id'], 'Latest completed check required')
            if kind == 'override':
                eligible, reports, ids = _gate(finished['payload']['result'], sealed)
                _require(view['gate'] == 'blocked' and all(finished['payload']['core_checks'].values()) and eligible
                         and set(p['finding_ids']) == ids and p['report_sha256s'] == reports
                         and p['input_digests'] == finished['payload']['input_digests']
                         and p['patch_sha256'] == sealed['patch_sha256'], 'Only all current high/critical findings may be overridden')
                grant = db.execute('SELECT card_id FROM grants WHERE grant_id=?', (run['grant_id'],)).fetchone()
                _require(p['decision_ref'] not in {run['grant_id'], grant['card_id'], sealed['card_sha256']}, 'Card approval cannot be reused')
            else:
                _require((run['state'] == 'DELIVERED' or renewal) and view['gate'] == 'ready'
                         and p['override_seq'] == view['override_seq'], 'Verification must bind the effective latest gate')
        if 'policy_sha256' in p:
            _require(p['policy_sha256'] == sealed['policy_sha256'], 'Bound policy cannot change')
        if 'input_digests' in p:
            _require(all(digest == compute_input_digest(kind, sealed['patch_sha256'],
                sealed['base_manifest_sha256'], sealed['candidate_manifest_sha256'])
                for kind, digest in p['input_digests'].items()), 'Check inputs do not bind the delivery artifact')
        if 'source_manifest_sha256' in p:
            _require(p['source_manifest_sha256'] == sealed['source_manifest_sha256'] and
                     p['base_tree'] == sealed['base_tree'], 'Source/base changed; invalidate instead')
