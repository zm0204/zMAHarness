"""Pin completed controller edits at transfer, then compare the actual sealed review."""
from contextlib import contextmanager
from contextvars import ContextVar

from . import delegate_workspace as dw
from .handoff_packet import require

_review = ContextVar("joint_controller_review", default=None)


@contextmanager
def bind(task_id, result):
    """Keep the command's checked version across any synchronous service callback."""
    run = result["integration"]
    token = _review.set((task_id, result.get("controller_checkpoint"), run and run["run_id"]))
    try:
        yield
    finally:
        _review.reset(token)


def expected(task_id, existing_run):
    bound = _review.get()
    if bound is None:
        return None
    task, changes, run_id = bound
    require(task == task_id and run_id == existing_run, "Integration target changed")
    return changes


def capture(pair):
    from . import collaboration

    receipt, files, changed = collaboration._collect(pair.controller, require_changes=False)
    current = {p: files[p]["sha256"] for p in receipt["write_scope"]}
    return {"controller_changes": {p: current[p] for p in changed}, "controller_files": current}


def review(status, packet, head):
    """Only previously completed files need confirmation. Old packets have no such list."""
    changes = status.get("controller_changes")
    if changes is None or status["integration"]:
        return {}
    before = packet.get("controller_changes")
    current = status["controller_files"]
    sealed = status.get("sealed_controller_changes")
    if sealed is not None and sealed != changes:
        paths = sorted(sealed.keys() | changes.keys())
        return dict(controller_diff=[dict(path=p, before_sha256=sealed.get(p), after_sha256=current[p])
                                     for p in paths if sealed.get(p) != changes.get(p)],
                    sealed_controller_changed=True)
    if before is None:
        # Unknown history: show and confirm every current edit, including on re-transfer.
        before = dict.fromkeys(changes)
    require(before.keys() <= current.keys(), "Controller scope changed")
    diff = [dict(path=p, before_sha256=old, after_sha256=current[p])
            for p, old in sorted(before.items()) if old != current[p]]
    if not diff:
        return {}
    pin = dw._digest(dict(packet_sha256=head.packet_sha256, diff=diff, changes=changes))
    return dict(controller_diff=diff, controller_review_sha256=pin)


def confirm(review, supplied):
    require(not review.get("sealed_controller_changed"), "Restore the controller files to the sealed review")
    require(review.get("controller_review_sha256") == supplied,
            "Controller files changed. Review joint takeover and use --confirm-controller-sha256")


def sealed_changes(receipt):
    return {p: c["after_sha256"] for p, c in receipt["controller"]["changes"].items()}


def verify_seal(receipt, expected):
    if expected is not None:
        require(sealed_changes(receipt) == expected, "Controller changed during integration. Review joint takeover")
