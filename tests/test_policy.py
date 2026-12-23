"""Deterministic policy resolution tests."""

from collections.abc import Sequence
from itertools import permutations
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from airgap.policy import (
    PolicyRule,
    literal_pattern,
    matches_tool,
    resolve,
    strictest_rule,
)
from airgap.vocab import PolicyAction


def _policy(action: PolicyAction) -> PolicyRule:
    return PolicyRule(
        tool_pattern="*",
        min_dial=10,
        action=action,
        relay_gated=False,
    )


def test_auto_approve_with_auto_approve_stays_auto_approve() -> None:
    assert (
        resolve(PolicyAction.AUTO_APPROVE, _policy(PolicyAction.AUTO_APPROVE), dial=0)
        is PolicyAction.AUTO_APPROVE
    )


def test_auto_approve_with_escalate_escalates() -> None:
    assert (
        resolve(PolicyAction.AUTO_APPROVE, _policy(PolicyAction.ESCALATE), dial=0)
        is PolicyAction.ESCALATE
    )


def test_auto_approve_with_block_blocks() -> None:
    assert (
        resolve(PolicyAction.AUTO_APPROVE, _policy(PolicyAction.BLOCK), dial=0)
        is PolicyAction.BLOCK
    )


def test_escalate_with_auto_approve_stays_escalated() -> None:
    assert (
        resolve(PolicyAction.ESCALATE, _policy(PolicyAction.AUTO_APPROVE), dial=0)
        is PolicyAction.ESCALATE
    )


def test_escalate_with_escalate_stays_escalated() -> None:
    assert (
        resolve(PolicyAction.ESCALATE, _policy(PolicyAction.ESCALATE), dial=0)
        is PolicyAction.ESCALATE
    )


def test_escalate_with_block_blocks() -> None:
    assert (
        resolve(PolicyAction.ESCALATE, _policy(PolicyAction.BLOCK), dial=0)
        is PolicyAction.BLOCK
    )


def test_block_with_auto_approve_stays_blocked() -> None:
    assert (
        resolve(PolicyAction.BLOCK, _policy(PolicyAction.AUTO_APPROVE), dial=0)
        is PolicyAction.BLOCK
    )


def test_block_with_escalate_stays_blocked() -> None:
    assert (
        resolve(PolicyAction.BLOCK, _policy(PolicyAction.ESCALATE), dial=0)
        is PolicyAction.BLOCK
    )


def test_block_with_block_stays_blocked() -> None:
    assert (
        resolve(PolicyAction.BLOCK, _policy(PolicyAction.BLOCK), dial=0)
        is PolicyAction.BLOCK
    )


def test_unmatched_tool_defaults_policy_action_to_escalate() -> None:
    assert resolve(PolicyAction.AUTO_APPROVE, None, dial=0) is PolicyAction.ESCALATE


def test_unmatched_tool_does_not_widen_warden_block() -> None:
    assert resolve(PolicyAction.BLOCK, None, dial=0) is PolicyAction.BLOCK


def test_dial_below_minimum_preserves_auto_approve() -> None:
    policy = PolicyRule(
        tool_pattern="file.read",
        min_dial=7,
        action=PolicyAction.AUTO_APPROVE,
        relay_gated=False,
    )

    assert (
        resolve(PolicyAction.AUTO_APPROVE, policy, dial=6) is PolicyAction.AUTO_APPROVE
    )


def test_dial_at_minimum_escalates_auto_approve() -> None:
    policy = PolicyRule(
        tool_pattern="file.read",
        min_dial=7,
        action=PolicyAction.AUTO_APPROVE,
        relay_gated=False,
    )

    assert resolve(PolicyAction.AUTO_APPROVE, policy, dial=7) is PolicyAction.ESCALATE


def test_dial_does_not_widen_block() -> None:
    policy = PolicyRule(
        tool_pattern="db.drop_*",
        min_dial=7,
        action=PolicyAction.BLOCK,
        relay_gated=False,
    )

    assert resolve(PolicyAction.AUTO_APPROVE, policy, dial=7) is PolicyAction.BLOCK


def test_relay_gated_auto_approve_is_forced_to_escalate() -> None:
    policy = PolicyRule(
        tool_pattern="bench.energize",
        min_dial=10,
        action=PolicyAction.AUTO_APPROVE,
        relay_gated=True,
    )

    assert resolve(PolicyAction.AUTO_APPROVE, policy, dial=0) is PolicyAction.ESCALATE


def test_invalid_warden_action_cannot_fall_through_to_auto_approve() -> None:
    invalid_action = cast(PolicyAction, "allow")

    with pytest.raises(ValueError, match="allow"):
        resolve(invalid_action, _policy(PolicyAction.AUTO_APPROVE), dial=0)


def test_invalid_policy_action_cannot_fall_through_to_auto_approve() -> None:
    policy = PolicyRule(
        tool_pattern="*",
        min_dial=10,
        action=cast(PolicyAction, "allow"),
        relay_gated=False,
    )

    with pytest.raises(ValueError, match="allow"):
        resolve(PolicyAction.AUTO_APPROVE, policy, dial=0)


def test_policy_action_without_row_metadata_is_rejected() -> None:
    incomplete = cast(PolicyRule, PolicyAction.AUTO_APPROVE)

    with pytest.raises(TypeError, match="complete PolicyRule"):
        resolve(PolicyAction.AUTO_APPROVE, incomplete, dial=0)


def test_policy_rule_requires_relay_gated_metadata() -> None:
    with pytest.raises(TypeError, match="relay_gated"):
        PolicyRule(  # type: ignore[call-arg]
            tool_pattern="bench.energize",
            min_dial=10,
            action=PolicyAction.AUTO_APPROVE,
        )


@pytest.mark.parametrize(
    "relay_gated",
    [None, 0, 0.0, "", (), [], {}],
    ids=("none", "zero-int", "zero-float", "empty-str", "tuple", "list", "dict"),
)
def test_policy_rule_rejects_falsey_non_bool_relay_gated(
    relay_gated: object,
) -> None:
    with pytest.raises(TypeError, match="relay_gated must be bool"):
        PolicyRule(
            tool_pattern="bench.energize",
            min_dial=10,
            action=PolicyAction.AUTO_APPROVE,
            relay_gated=cast(bool, relay_gated),
        )


@pytest.mark.parametrize(
    "relay_gated",
    [1, 1.0, "false", (False,), [False], {"relay": False}],
    ids=("one-int", "one-float", "str", "tuple", "list", "dict"),
)
def test_policy_rule_rejects_truthy_non_bool_relay_gated(
    relay_gated: object,
) -> None:
    with pytest.raises(TypeError, match="relay_gated must be bool"):
        PolicyRule(
            tool_pattern="bench.energize",
            min_dial=10,
            action=PolicyAction.AUTO_APPROVE,
            relay_gated=cast(bool, relay_gated),
        )


def test_tool_pattern_uses_case_sensitive_glob_matching() -> None:
    assert matches_tool("db.drop_*", "db.drop_users")
    assert not matches_tool("db.drop_*", "DB.drop_users")
    assert not matches_tool("db.drop_*", "db.create_users")


ACTION_RANK = {
    PolicyAction.BLOCK: 0,
    PolicyAction.ESCALATE: 1,
    PolicyAction.AUTO_APPROVE: 2,
}
POLICY_ACTIONS = st.sampled_from(tuple(PolicyAction))
POLICY_RULES = st.builds(
    PolicyRule,
    tool_pattern=st.text(),
    min_dial=st.integers(min_value=-32_768, max_value=32_767),
    action=POLICY_ACTIONS,
    relay_gated=st.booleans(),
)


@given(
    warden_verdict=POLICY_ACTIONS,
    policy=st.one_of(st.none(), POLICY_RULES),
    dial=st.integers(min_value=-32_768, max_value=32_767),
)
def test_resolution_never_widens_warden_verdict(
    warden_verdict: PolicyAction,
    policy: PolicyRule | None,
    dial: int,
) -> None:
    result = resolve(warden_verdict, policy, dial)

    assert ACTION_RANK[result] <= ACTION_RANK[warden_verdict]


@given(
    warden_verdict=POLICY_ACTIONS,
    policy=POLICY_RULES,
    first_dial=st.integers(min_value=-32_768, max_value=32_767),
    second_dial=st.integers(min_value=-32_768, max_value=32_767),
)
def test_turning_dial_up_never_makes_outcome_more_permissive(
    warden_verdict: PolicyAction,
    policy: PolicyRule,
    first_dial: int,
    second_dial: int,
) -> None:
    lower_dial, higher_dial = sorted((first_dial, second_dial))

    lower_result = resolve(warden_verdict, policy, lower_dial)
    higher_result = resolve(warden_verdict, policy, higher_dial)

    assert ACTION_RANK[higher_result] <= ACTION_RANK[lower_result]


def _row(
    pattern: str, action: PolicyAction, *, relay_gated: bool = False
) -> PolicyRule:
    return PolicyRule(
        tool_pattern=pattern,
        min_dial=10,
        action=action,
        relay_gated=relay_gated,
    )


def _first_match(tool_name: str, rules: Sequence[PolicyRule]) -> PolicyRule | None:
    return next(
        (rule for rule in rules if matches_tool(rule.tool_pattern, tool_name)), None
    )


def _strictest_outcome(
    warden_verdict: PolicyAction,
    tool_name: str,
    rules: Sequence[PolicyRule],
    dial: int,
) -> PolicyAction:
    """The strictest outcome any single matching row would give on its own."""
    matched = [rule for rule in rules if matches_tool(rule.tool_pattern, tool_name)]
    if not matched:
        return resolve(warden_verdict, None, dial)
    return min(
        (resolve(warden_verdict, rule, dial) for rule in matched),
        key=ACTION_RANK.__getitem__,
    )


def _spec_policy_action(
    tool_name: str, rules: Sequence[PolicyRule], dial: int
) -> PolicyAction | None:
    """spec/05 E-3, read off the text: every matching row narrows."""
    matched = [rule for rule in rules if matches_tool(rule.tool_pattern, tool_name)]
    if not matched:
        return None
    if any(rule.action is PolicyAction.BLOCK for rule in matched):
        return PolicyAction.BLOCK
    if any(
        rule.action is PolicyAction.ESCALATE
        or rule.relay_gated
        or dial >= rule.min_dial
        for rule in matched
    ):
        return PolicyAction.ESCALATE
    return PolicyAction.AUTO_APPROVE


@pytest.mark.parametrize("ahead", tuple(PolicyAction))
def test_a_block_behind_a_broader_row_governs(ahead: PolicyAction) -> None:
    """E-3: an earlier broader row used to shadow a NEVER block for the tool."""
    block = _row("db.drop_table", PolicyAction.BLOCK)
    rules = (_row("db.*", ahead, relay_gated=True), block)

    rule = strictest_rule("db.drop_table", rules)

    assert rule is not None
    assert rule.action is PolicyAction.BLOCK
    assert rule.tool_pattern == (
        rules[0].tool_pattern if ahead is PolicyAction.BLOCK else block.tool_pattern
    )
    for warden_verdict in PolicyAction:
        for dial in (0, 10):
            assert resolve(warden_verdict, rule, dial) is PolicyAction.BLOCK


def test_without_a_matching_block_every_matching_row_still_narrows() -> None:
    """First match took `db.*` alone and dropped the relay gate of `db.drop_*`."""
    rules = (
        _row("db.read", PolicyAction.BLOCK),
        _row("db.*", PolicyAction.ESCALATE),
        _row("db.drop_*", PolicyAction.AUTO_APPROVE, relay_gated=True),
    )

    rule = strictest_rule("db.drop_table", rules)

    assert rule is not None
    assert (rule.action, rule.relay_gated) == (PolicyAction.ESCALATE, True)


def test_no_matching_row_governs_nothing() -> None:
    rules = (_row("db.*", PolicyAction.BLOCK),)

    assert strictest_rule("file.read", rules) is None
    assert strictest_rule("DB.drop_table", rules) is None


def test_a_broad_auto_approve_ahead_cannot_skip_a_relay_gated_exact_row() -> None:
    """E-3: `lamp.*` ahead of a gated `lamp.on` returned APPROVED with no cycle."""
    rules = (
        PolicyRule(
            tool_pattern="lamp.*",
            min_dial=11,
            action=PolicyAction.AUTO_APPROVE,
            relay_gated=False,
            dwell_s=60,
        ),
        PolicyRule(
            tool_pattern="lamp.on",
            min_dial=11,
            action=PolicyAction.ESCALATE,
            relay_gated=True,
            dwell_s=45,
        ),
    )

    for order in (rules, rules[::-1]):
        rule = strictest_rule("lamp.on", order)
        assert rule is not None
        assert (rule.action, rule.relay_gated, rule.dwell_s) == (
            PolicyAction.ESCALATE,
            True,
            45,
        )
        assert resolve(PolicyAction.AUTO_APPROVE, rule, 0) is PolicyAction.ESCALATE
    lamp_off = strictest_rule("lamp.off", rules)
    assert lamp_off is not None
    assert resolve(PolicyAction.AUTO_APPROVE, lamp_off, 0) is PolicyAction.AUTO_APPROVE


def test_a_matching_gated_auto_approve_row_gates_a_non_gated_escalate() -> None:
    """E-3 "Yes": any matching relay_gated row runs the relay cycle."""
    rules = (
        _row("pump.*", PolicyAction.ESCALATE),
        _row("pump.start", PolicyAction.AUTO_APPROVE, relay_gated=True),
    )

    for order in (rules, rules[::-1]):
        rule = strictest_rule("pump.start", order)
        assert rule is not None
        assert (rule.action, rule.relay_gated) == (PolicyAction.ESCALATE, True)


def test_an_auto_approve_row_cannot_carve_an_exception_out_of_an_escalate() -> None:
    """The carve-out worked only through list order, which the table lacks."""
    rules = (
        _row("db.read", PolicyAction.AUTO_APPROVE),
        _row("db.*", PolicyAction.ESCALATE),
    )

    for order in (rules, rules[::-1]):
        rule = strictest_rule("db.read", order)
        assert rule is not None
        assert resolve(PolicyAction.AUTO_APPROVE, rule, 0) is PolicyAction.ESCALATE


def test_the_dial_escalates_once_it_reaches_any_matching_rows_min_dial() -> None:
    rules = (
        _row("fs.*", PolicyAction.AUTO_APPROVE),
        PolicyRule(
            tool_pattern="fs.read",
            min_dial=4,
            action=PolicyAction.AUTO_APPROVE,
            relay_gated=False,
        ),
    )

    for order in (rules, rules[::-1]):
        rule = strictest_rule("fs.read", order)
        assert resolve(PolicyAction.AUTO_APPROVE, rule, 3) is PolicyAction.AUTO_APPROVE
        assert resolve(PolicyAction.AUTO_APPROVE, rule, 4) is PolicyAction.ESCALATE


def test_a_relay_gated_request_takes_the_shortest_dwell_of_its_gated_rows() -> None:
    def row(pattern: str, dwell_s: int, *, relay_gated: bool = True) -> PolicyRule:
        return PolicyRule(
            tool_pattern=pattern,
            min_dial=10,
            action=PolicyAction.ESCALATE,
            relay_gated=relay_gated,
            dwell_s=dwell_s,
        )

    rules = (
        row("*", 5, relay_gated=False),
        row("pump.*", 90),
        row("pump.start", 30),
    )

    for order in permutations(rules):
        rule = strictest_rule("pump.start", order)
        assert rule is not None
        assert (rule.relay_gated, rule.dwell_s) == (True, 30)


def test_an_unknown_action_on_any_matching_row_raises_instead_of_widening() -> None:
    rules = (
        _row("db.*", PolicyAction.ESCALATE),
        PolicyRule(
            tool_pattern="db.read",
            min_dial=10,
            action=cast(PolicyAction, "allow"),
            relay_gated=False,
        ),
    )

    for order in (rules, rules[::-1]):
        with pytest.raises(ValueError, match="allow"):
            strictest_rule("db.read", order)


GLOB_PATTERNS = st.sampled_from(
    ("*", "db.*", "db.drop_*", "db.drop_table", "x[y]", "?*", "lamp.*", "lamp.on")
)
GLOB_TOOLS = st.sampled_from(
    ("db.drop_table", "db.drop_*", "db.read", "x[y]", "xy", "lamp.on", "lamp.off")
)
GLOB_RULES = st.builds(
    PolicyRule,
    tool_pattern=GLOB_PATTERNS,
    min_dial=st.integers(min_value=0, max_value=11),
    action=POLICY_ACTIONS,
    relay_gated=st.booleans(),
    dwell_s=st.integers(min_value=1, max_value=120),
)


@given(
    rules=st.lists(GLOB_RULES, max_size=6),
    tool_name=GLOB_TOOLS,
    warden_verdict=POLICY_ACTIONS,
    dial=st.integers(min_value=0, max_value=11),
)
def test_strictest_rule_is_never_more_permissive_than_the_first_match(
    rules: list[PolicyRule],
    tool_name: str,
    warden_verdict: PolicyAction,
    dial: int,
) -> None:
    governed = resolve(warden_verdict, strictest_rule(tool_name, rules), dial)
    first = resolve(warden_verdict, _first_match(tool_name, rules), dial)

    assert ACTION_RANK[governed] <= ACTION_RANK[first]


@given(
    rules=st.lists(GLOB_RULES, min_size=1, max_size=6),
    tool_name=GLOB_TOOLS,
    warden_verdict=POLICY_ACTIONS,
    dial=st.integers(min_value=0, max_value=11),
    data=st.data(),
)
def test_any_matching_block_blocks_whatever_the_row_order(
    rules: list[PolicyRule],
    tool_name: str,
    warden_verdict: PolicyAction,
    dial: int,
    data: st.DataObject,
) -> None:
    blocked = any(
        rule.action is PolicyAction.BLOCK and matches_tool(rule.tool_pattern, tool_name)
        for rule in rules
    )
    shuffled = data.draw(st.permutations(rules))

    for order in (rules, shuffled):
        result = resolve(warden_verdict, strictest_rule(tool_name, order), dial)
        assert (result is PolicyAction.BLOCK) is (
            blocked or warden_verdict is PolicyAction.BLOCK
        )


@given(
    rules=st.lists(GLOB_RULES, max_size=5),
    tool_name=GLOB_TOOLS,
    warden_verdict=POLICY_ACTIONS,
    dial=st.integers(min_value=0, max_value=11),
)
def test_no_row_order_changes_the_rule_or_the_outcome(
    rules: list[PolicyRule],
    tool_name: str,
    warden_verdict: PolicyAction,
    dial: int,
) -> None:
    """spec/05 E-3: the table has no order column; every load order agrees."""
    expected = strictest_rule(tool_name, rules)

    for order in permutations(rules):
        rule = strictest_rule(tool_name, order)
        assert rule == expected
        assert resolve(warden_verdict, rule, dial) is resolve(
            warden_verdict, expected, dial
        )


@given(
    rules=st.lists(GLOB_RULES, max_size=6),
    tool_name=GLOB_TOOLS,
    warden_verdict=POLICY_ACTIONS,
    dial=st.integers(min_value=0, max_value=11),
)
def test_no_combination_is_more_permissive_than_the_strictest_matching_row(
    rules: list[PolicyRule],
    tool_name: str,
    warden_verdict: PolicyAction,
    dial: int,
) -> None:
    outcome = resolve(warden_verdict, strictest_rule(tool_name, rules), dial)

    for rule in rules:
        if matches_tool(rule.tool_pattern, tool_name):
            alone = resolve(warden_verdict, rule, dial)
            assert ACTION_RANK[outcome] <= ACTION_RANK[alone], (rule, outcome)
    assert outcome is _strictest_outcome(warden_verdict, tool_name, rules, dial)


@given(
    rules=st.lists(GLOB_RULES, max_size=6),
    tool_name=GLOB_TOOLS,
    warden_verdict=POLICY_ACTIONS,
    dial=st.integers(min_value=0, max_value=11),
)
def test_strictest_rule_resolves_exactly_as_spec_05_words_it(
    rules: list[PolicyRule],
    tool_name: str,
    warden_verdict: PolicyAction,
    dial: int,
) -> None:
    policy_action = _spec_policy_action(tool_name, rules, dial)
    if policy_action is None:
        expected = resolve(warden_verdict, None, dial)
    else:
        expected = min((warden_verdict, policy_action), key=ACTION_RANK.__getitem__)

    assert resolve(warden_verdict, strictest_rule(tool_name, rules), dial) is expected


@given(rules=st.lists(GLOB_RULES, max_size=6), tool_name=GLOB_TOOLS)
def test_relay_gated_if_any_match_is_with_the_shortest_gated_dwell(
    rules: list[PolicyRule], tool_name: str
) -> None:
    matched = [rule for rule in rules if matches_tool(rule.tool_pattern, tool_name)]
    gated = [rule for rule in matched if rule.relay_gated]

    rule = strictest_rule(tool_name, rules)

    if not matched:
        assert rule is None
        return
    assert rule is not None
    assert rule.relay_gated is bool(gated)
    if gated:
        assert rule.dwell_s == min(row.dwell_s for row in gated)
        assert resolve(PolicyAction.AUTO_APPROVE, rule, -1) is not (
            PolicyAction.AUTO_APPROVE
        )
    assert any(row.tool_pattern == rule.tool_pattern for row in matched)


@pytest.mark.parametrize(
    ("tool_name", "pattern"),
    [
        ("db.drop_table", "db.drop_table"),
        ("db.drop_*", "db.drop_[*]"),
        ("*", "[*]"),
        ("x?", "x[?]"),
        ("?*[", "[?][*][[]"),
        ("x[y]", "x[[]y]"),
        ("a[!b]c", "a[[]!b]c"),
    ],
)
def test_literal_pattern_escapes_every_glob_metacharacter(
    tool_name: str, pattern: str
) -> None:
    assert literal_pattern(tool_name) == pattern
    assert matches_tool(literal_pattern(tool_name), tool_name)


@pytest.mark.parametrize(
    ("tool_name", "others"),
    [
        ("*", ("", "a", "db.drop_table", "**", "[*]")),
        ("db.drop_*", ("db.drop_table", "db.drop_", "db.drop_**")),
        ("x?", ("xa", "x", "x??", "x[?]")),
        ("x[ab]", ("xa", "xb", "x[a]")),
    ],
)
def test_a_glob_shaped_tool_name_blocks_only_itself(
    tool_name: str, others: tuple[str, ...]
) -> None:
    """Kept as written, NEVER on a tool named `*` blocked every tool, durably."""
    pattern = literal_pattern(tool_name)

    assert matches_tool(pattern, tool_name)
    for other in others:
        assert not matches_tool(pattern, other), (tool_name, other)


@given(tool_name=st.text(), other=st.text())
def test_literal_pattern_matches_its_own_tool_and_no_other(
    tool_name: str, other: str
) -> None:
    pattern = literal_pattern(tool_name)

    assert matches_tool(pattern, tool_name)
    if other != tool_name:
        assert not matches_tool(pattern, other)


@given(
    tool_name=st.text(alphabet=st.sampled_from("*?[]!ab-^\\"), max_size=12),
    other=st.text(alphabet=st.sampled_from("*?[]!ab-^\\"), max_size=12),
)
def test_literal_pattern_holds_on_metacharacter_dense_names(
    tool_name: str, other: str
) -> None:
    pattern = literal_pattern(tool_name)

    assert matches_tool(pattern, tool_name)
    if other != tool_name:
        assert not matches_tool(pattern, other)
