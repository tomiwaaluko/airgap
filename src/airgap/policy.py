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
    """The pattern a NEVER row stores: it matches `tool_name` and no other name.

    Written as the bare name, `x[y]` was a glob for `xy`, so the pressed tool
    kept escalating. Kept as written whenever it matched itself, a tool named
    `*` stored a row that blocked every tool, durably, and `x?` blocked `xa`.
    Each `*`, `?` and `[` is written as a one-character set; nothing else is
    special to `fnmatchcase`.
    """
    return "".join(f"[{char}]" if char in "*?[" else char for char in tool_name)


_STRICTNESS = {
    PolicyAction.BLOCK: 0,
    PolicyAction.ESCALATE: 1,
    PolicyAction.AUTO_APPROVE: 2,
}


def _named_first(rule: PolicyRule) -> tuple[int, bool, int, int, str]:
    return (
        _STRICTNESS[PolicyAction(rule.action)],
        not rule.relay_gated,
        rule.min_dial,
        rule.dwell_s,
        rule.tool_pattern,
    )


def strictest_rule(tool_name: str, rules: Sequence[PolicyRule]) -> PolicyRule | None:
    """Every matching row narrows, so no row order can change the outcome.

    First match let an earlier, broader row shadow a NEVER block written for
    the exact tool, and let a non-gated `lamp.*` ahead of a relay-gated
    `lamp.on` return APPROVED with no relay cycle; the policies table returns
    its rows in no fixed order (spec/05, E-3). The result is the one rule
    `resolve` takes: the strictest action of any match, relay-gated if any
    match is, and the lowest `min_dial`, so the dial escalates once it reaches
    any matching row's. Its dwell is the shortest among the relay-gated
    matches. `tool_pattern` names the strictest matching row, for display;
    nothing matches against it.
    """
    matched = [rule for rule in rules if matches_tool(rule.tool_pattern, tool_name)]
    if not matched:
        return None
    gated = [rule for rule in matched if rule.relay_gated]
    return PolicyRule(
        tool_pattern=min(matched, key=_named_first).tool_pattern,
        min_dial=min(rule.min_dial for rule in matched),
        action=min(
            (PolicyAction(rule.action) for rule in matched),
            key=_STRICTNESS.__getitem__,
        ),
        relay_gated=bool(gated),
        dwell_s=min(rule.dwell_s for rule in gated or matched),
    )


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
