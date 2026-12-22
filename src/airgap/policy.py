"""Pure deterministic policy boundary."""

from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase

from airgap.vocab import PolicyAction


@dataclass(frozen=True, slots=True, kw_only=True)
class PolicyRule:
    """Keep the pure resolver independent from persistence-layer models."""

    tool_pattern: str
    min_dial: int
    action: PolicyAction
    relay_gated: bool
    dwell_s: int = 60

    def __post_init__(self) -> None:
        if type(self.relay_gated) is not bool:
            raise TypeError("relay_gated must be bool")


type PolicyInput = PolicyRule | None


def matches_tool(tool_pattern: str, tool_name: str) -> bool:
    """Keep identifier matching case-sensitive on every host platform."""
    return fnmatchcase(tool_name, tool_pattern)


def literal_pattern(tool_name: str) -> str:
    """A pattern that always matches `tool_name`, for the row NEVER writes.

    A NEVER row written as the bare name of a tool such as `x[y]` is a glob
    for `xy` instead, so the pressed tool kept escalating. Such a name, one
    that does not match itself, has each `*`, `?` and `[` escaped as a
    one-character set, and then matches that name and no other. A name that
    already matches itself is kept as written, so a literal `db.drop_*` still
    edits the row that bears that pattern; it also matches other names
    (`db.drop_users`, or `xa` for `x?`), which only blocks more.
    """
    if matches_tool(tool_name, tool_name):
        return tool_name
    return "".join(f"[{char}]" if char in "*?[" else char for char in tool_name)


def governing_rule(tool_name: str, rules: Sequence[PolicyRule]) -> PolicyRule | None:
    """A matching block row governs wherever it sits; otherwise the first match.

    First match alone let an earlier, broader row shadow a block written for
    the exact tool, so a NEVER press could leave its tool escalating, and the
    policies table returns its rows in no fixed order. A block can only
    narrow, so letting any matching one govern never widens a verdict.
    """
    first: PolicyRule | None = None
    for rule in rules:
        if not matches_tool(rule.tool_pattern, tool_name):
            continue
        if PolicyAction(rule.action) is PolicyAction.BLOCK:
            return rule
        if first is None:
            first = rule
    return first


def resolve(
    warden_verdict: PolicyAction,
    policy_action: PolicyInput,
    dial: int,
) -> PolicyAction:
    """Order both inputs by restrictiveness so no branch can widen the Warden."""
    effective_warden = PolicyAction(warden_verdict)
    if policy_action is None:
        effective_policy = PolicyAction.ESCALATE
    else:
        if not isinstance(policy_action, PolicyRule):
            raise TypeError("policy_action must be a complete PolicyRule or None")
        effective_policy = PolicyAction(policy_action.action)
        must_escalate = policy_action.relay_gated or dial >= policy_action.min_dial
        if effective_policy is PolicyAction.AUTO_APPROVE and must_escalate:
            effective_policy = PolicyAction.ESCALATE

    if effective_warden is PolicyAction.BLOCK or effective_policy is PolicyAction.BLOCK:
        return PolicyAction.BLOCK
    if (
        effective_warden is PolicyAction.ESCALATE
        or effective_policy is PolicyAction.ESCALATE
    ):
        return PolicyAction.ESCALATE
    return PolicyAction.AUTO_APPROVE
