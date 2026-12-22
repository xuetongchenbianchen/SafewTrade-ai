"""Group sizing consent. Never read a multiplier from a signal or a model."""
import secrets

from .easicoin import validate_multiplier


def with_multiplier(grant, value):
    """Keep the original 1x grant format and all unrelated permissions intact."""
    updated = dict(grant)
    if validate_multiplier(value) == 1:
        updated.pop("follow_multiplier", None)
    else:
        updated["follow_multiplier"] = value
    return updated


def multiplier_session(value):
    # A new revision also invalidates a stale page after stop/re-arm or restart.
    return dict(follow_multiplier=validate_multiplier(value), multiplier_revision=secrets.token_hex(16))


def multiplier_status(arm):
    arm = arm or {}
    return dict(follow_multiplier=arm.get("follow_multiplier", 1),
                multiplier_revision=arm.get("multiplier_revision"))


def received_multiplier(arm, first_seq):
    """Messages already in the store may still be waiting for the AI queue."""
    if not arm:
        return 1
    for cursor, previous in arm.get("multiplier_changes", ()):
        if first_seq <= cursor:
            return previous
    return arm.get("follow_multiplier", 1)
