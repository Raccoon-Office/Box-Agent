import json
from pathlib import Path

import pytest

import tally as T


def _finding(**overrides):
    values = dict(
        id="F1", file="box_agent/core.py", line=10, category="correctness", severity="P1",
        title="Cancellation leaks the task", trigger="cancel during stream", impact="task leak",
        evidence="box_agent/core.py:10", suggestion="await the task", lenses=["correctness"],
    )
    values.update(overrides)
    return T.Finding(**values)


def _vote(verdict, severity="P1", voter="v1", evidence=True):
    return T.Vote(
        finding_id="F1", voter=voter, verdict=verdict, severity=severity,
        evidence=({"file": "box_agent/core.py", "line": 10, "note": ""},) if evidence else (),
        reason="",
    )


@pytest.mark.parametrize("voters, required", [(1, 1), (3, 2), (5, 4)])
def test_required_confirmations_is_two_thirds_rounded_up(voters, required):
    assert T.required_confirmations(voters) == required


def test_two_of_three_confirmations_post_the_finding():
    outcome = T.tally_finding(
        _finding(), [_vote("CONFIRMED"), _vote("CONFIRMED"), _vote("REJECTED")],
        voters=3, pre_existing=False,
    )
    assert outcome.status == T.POSTED
    assert outcome.blocking
    assert outcome.label == "Important"


def test_missing_votes_count_against_the_threshold():
    # Two verifiers failed: one confirmation out of three requested is not enough.
    outcome = T.tally_finding(_finding(severity="P2"), [_vote("CONFIRMED", "P2")], voters=3, pre_existing=False)
    assert outcome.status == T.DROPPED


def test_four_of_five_required_for_deep():
    votes = [_vote("CONFIRMED", voter=f"v{i}") for i in range(3)] + [_vote("REJECTED", voter="v4")]
    assert T.tally_finding(_finding(), votes, voters=5, pre_existing=False).status != T.POSTED
    votes.append(_vote("CONFIRMED", voter="v5"))
    assert T.tally_finding(_finding(), votes, voters=5, pre_existing=False).status == T.POSTED


def test_high_severity_below_threshold_is_disputed_not_dropped():
    outcome = T.tally_finding(
        _finding(severity="P0"), [_vote("CONFIRMED", "P0"), _vote("REJECTED"), _vote("UNSURE")],
        voters=3, pre_existing=False,
    )
    assert outcome.status == T.DISPUTED
    assert not outcome.blocking


def test_low_severity_below_threshold_is_dropped():
    outcome = T.tally_finding(
        _finding(severity="P2"), [_vote("CONFIRMED", "P2"), _vote("REJECTED"), _vote("REJECTED")],
        voters=3, pre_existing=False,
    )
    assert outcome.status == T.DROPPED


def test_severity_is_verifier_median_with_ties_toward_more_severe():
    outcome = T.tally_finding(
        _finding(severity="P0"), [_vote("CONFIRMED", "P1"), _vote("CONFIRMED", "P3"), _vote("REJECTED")],
        voters=3, pre_existing=False,
    )
    assert outcome.severity == "P1"
    outcome = T.tally_finding(
        _finding(severity="P0"),
        [_vote("CONFIRMED", "P3", voter="a"), _vote("CONFIRMED", "P2", voter="b"), _vote("CONFIRMED", "P3", voter="c")],
        voters=3, pre_existing=False,
    )
    assert outcome.severity == "P3"
    assert outcome.label == "Nit"
    assert not outcome.blocking


def test_pre_existing_only_blocks_at_p0():
    p1 = T.tally_finding(_finding(), [_vote("CONFIRMED")] * 3, voters=3, pre_existing=True)
    p0 = T.tally_finding(_finding(severity="P0"), [_vote("CONFIRMED", "P0")] * 3, voters=3, pre_existing=True)
    assert p1.label == "Pre-existing" and not p1.blocking
    assert p0.blocking


def test_votes_without_evidence_or_unknown_ids_do_not_count():
    payload = {"votes": [
        {"id": "F1", "verdict": "CONFIRMED", "severity": "P1", "evidence": []},
        {"id": "F9", "verdict": "CONFIRMED", "evidence": [{"file": "a.py", "line": 1}]},
        {"id": "F2", "verdict": "maybe", "evidence": [{"file": "a.py", "line": 1}]},
        {"id": "F2", "verdict": "CONFIRMED", "evidence": [{"file": "a.py", "line": 1}]},
    ]}
    votes, errors = T.parse_votes(payload, voter="v1", finding_ids=["F1", "F2"])
    assert {vote.finding_id: vote.verdict for vote in votes} == {"F1": "UNSURE", "F2": "UNSURE"}
    assert len(errors) == 2


def test_parse_findings_rejects_incomplete_items_and_normalizes_paths():
    payload = {"findings": [
        {"file": ".\\box_agent\\cli.py", "line": "12", "severity": "p2", "title": "x", "category": "Security"},
        {"file": "a.py", "line": 0, "severity": "P1", "title": "bad line"},
        {"file": "a.py", "line": 3, "severity": "P9", "title": "bad severity"},
        "not an object",
    ]}
    findings, errors = T.parse_findings(payload, lens="security", id_prefix="s-")
    assert [(f.file, f.line, f.severity, f.category) for f in findings] == [("box_agent/cli.py", 12, "P2", "security")]
    assert len(errors) == 3
    assert T.parse_findings({"oops": []}, lens="x", id_prefix="x-") == ([], ["x: payload has no 'findings' list"])


def test_filter_drops_style_only():
    style = _finding(id="a", category="style")
    fresh = _finding(id="c", title="New issue")
    kept, dropped = T.filter_findings([style, fresh])
    assert [item.id for item in kept] == ["c"]
    assert [item["id"] for item in dropped] == ["a"]


def test_previous_findings_are_carried_and_new_copies_fold_into_them():
    old = _finding(id="F1", title="Already reported", lenses=["correctness"])
    again = _finding(id="sec-1", title="Already reported", lenses=["security"])
    fresh = _finding(id="cor-2", title="New issue")
    combined, folded = T.carry_previous([again, fresh], [T.finding_from_dict(old.to_dict())])
    assert [item.id for item in combined] == ["cor-2", "prev-1"]
    carried = combined[1]
    assert carried.carried and set(carried.lenses) == {"correctness", "security"}
    assert folded == [{"id": "sec-1", "reason": "same finding as one carried over from the previous round"}]


def test_finding_from_dict_accepts_older_votes_json():
    legacy = {"id": "F1", "file": "a.py", "line": 3, "category": "correctness", "severity": "P1",
              "title": "t", "fingerprint": "abc"}
    finding = T.finding_from_dict(legacy)
    assert finding.change_location is None and finding.view == "head" and finding.trigger == ""


def test_merge_keeps_most_severe_and_unions_lenses():
    a = _finding(id="a", line=10, severity="P2", lenses=["correctness"], instances=[{"file": "x.py", "line": 1}])
    b = _finding(id="b", line=12, severity="P1", lenses=["security"])
    c = _finding(id="c", line=40, lenses=["correctness"])
    other_category = _finding(id="d", line=11, category="security")
    merged = T.merge_findings([a, b, c, other_category])
    primary = next(item for item in merged if item.id == "b")
    assert primary.severity == "P1"
    assert primary.lenses == ["correctness", "security"]
    assert primary.instances == [{"file": "x.py", "line": 1}]
    assert sorted(item.id for item in merged) == ["b", "c", "d"]
    assert a.lenses == ["correctness"]  # inputs are not mutated


def test_changed_lines_tracks_additions_modifications_and_deletion_points():
    diff = "\n".join([
        "diff --git a/a.py b/a.py",
        "--- a/a.py",
        "+++ b/a.py",
        "@@ -3,0 +4,2 @@",
        "+x",
        "+y",
        "@@ -10 +12 @@",
        "-old",
        "+new",
        "@@ -20,2 +21,0 @@",
        "-gone",
        "-gone",
        "diff --git a/old.py b/old.py",
        "--- a/old.py",
        "+++ /dev/null",
        "@@ -1 +0,0 @@",
        "-bye",
    ])
    assert T.changed_lines(diff) == {"a.py": {4, 5, 12, 21}}
    assert not T.is_pre_existing(_finding(file="a.py", line=5), {"a.py": {4, 5}})
    assert T.is_pre_existing(_finding(file="a.py", line=6), {"a.py": {4, 5}})


def test_repository_tier_rules():
    rules = json.loads((Path(T.__file__).parent / "tiers.json").read_text(encoding="utf-8"))
    assert T.classify_tier(["docs/A.md", "README_CN.md"], rules) == "low"
    assert T.classify_tier(["docs/A.md", "box_agent/tools/bash_tool.py"], rules) == "medium"
    assert T.classify_tier(["box_agent/skills/pptx/README.md"], rules) == "medium"
    assert T.classify_tier(["tests/test_x.py", "box_agent/acp/__init__.py"], rules) == "high"
    assert T.classify_tier([".github/workflows/tests.yml"], rules) == "high"
    assert T.classify_tier(["some/unknown/file.txt"], rules) == "medium"
    assert T.classify_tier([], rules) == "medium"


def test_tpr_status():
    template = "## TPR\n\n### Task\n\n- What changed:\n- Why:\n\n### Proof\n\n- Tests or checks run:\n\n### Risk\n\n- Rollback:\n"
    assert T.tpr_status(None)[0] == "not provided by runtime"
    status, details = T.tpr_status(template)
    assert status == "incomplete"
    assert details == {"Task": "incomplete", "Proof": "insufficient", "Risk": "incomplete"}
    filled = template.replace("- What changed:", "- What changed: add vote review").replace(
        "- Tests or checks run:", "- Tests or checks run: pytest").replace("- Rollback:", "- Rollback: revert")
    assert T.tpr_status(filled) == ("complete", {"Task": "complete", "Proof": "provided", "Risk": "complete"})


def test_verdict_rules():
    posted = T.tally_finding(_finding(), [_vote("CONFIRMED")] * 3, voters=3, pre_existing=False)
    disputed = T.tally_finding(_finding(severity="P0"), [_vote("CONFIRMED", "P0")], voters=3, pre_existing=False)
    nit = T.tally_finding(_finding(severity="P3"), [_vote("CONFIRMED", "P3")] * 3, voters=3, pre_existing=False)
    verdict = T.decide_verdict
    assert verdict(preflight="failure", tpr="complete", outcomes=[], agent_failures=0) == "REQUEST_CHANGES"
    assert verdict(preflight="success", tpr="incomplete", outcomes=[], agent_failures=0) == "REQUEST_CHANGES"
    assert verdict(preflight="success", tpr="complete", outcomes=[posted], agent_failures=0) == "REQUEST_CHANGES"
    assert verdict(preflight="success", tpr="complete", outcomes=[nit], agent_failures=0) == "APPROVE"
    assert verdict(preflight="success", tpr="complete", outcomes=[nit], agent_failures=1) == "COMMENT"
    assert verdict(preflight="success", tpr="complete", outcomes=[disputed], agent_failures=0) == "COMMENT"
    assert verdict(preflight="success", tpr="not provided by runtime", outcomes=[], agent_failures=0) == "COMMENT"
    assert verdict(preflight="success", tpr="complete", outcomes=[nit], agent_failures=0, merge_conflicts=1) == "COMMENT"
    assert verdict(preflight="success", tpr="complete", outcomes=[posted], agent_failures=0, merge_conflicts=1) == "REQUEST_CHANGES"


@pytest.mark.parametrize("proof, lens_completed, blocked, expected", [
    ("provided", False, False, "unavailable"),
    ("provided", True, False, "sufficient"),
    ("provided", True, True, "insufficient"),
    ("insufficient", True, False, "insufficient"),
    ("unavailable", True, False, "unavailable"),
])
def test_filled_proof_section_is_not_sufficient_by_itself(proof, lens_completed, blocked, expected):
    assert T.assess_proof(proof, lens_completed=lens_completed, blocked=blocked) == expected


def _reachable(reach, severity="P2"):
    return T.Vote(
        finding_id="F1", voter="v", verdict="CONFIRMED", severity=severity,
        evidence=({"file": "box_agent/core.py", "line": 10, "note": ""},), reason="", reachability=reach,
    )


def test_contrived_majority_caps_severity_and_stops_blocking():
    votes = [_reachable("contrived")] * 3 + [_reachable("edge")] * 2
    outcome = T.tally_finding(_finding(severity="P2"), votes, voters=5, pre_existing=False)
    assert outcome.status == T.POSTED and outcome.severity == "P3" and not outcome.blocking
    assert outcome.reachability_capped and outcome.to_dict()["reachability_capped"] is True


def test_contrived_minority_or_missing_reachability_keeps_severity():
    votes = [_reachable("contrived")] * 2 + [_reachable("edge")] * 3
    assert T.tally_finding(_finding(severity="P2"), votes, voters=5, pre_existing=False).severity == "P2"
    unlabelled = T.tally_finding(_finding(severity="P2"), [_reachable(None)] * 3, voters=3, pre_existing=False)
    assert unlabelled.severity == "P2" and unlabelled.blocking and not unlabelled.reachability_capped


def test_contrived_does_not_cap_p0():
    outcome = T.tally_finding(_finding(severity="P0"), [_reachable("contrived", "P0")] * 3, voters=3, pre_existing=False)
    assert outcome.severity == "P0" and outcome.blocking and not outcome.reachability_capped


def test_parse_votes_keeps_only_known_reachability():
    payload = {"votes": [
        {"id": "F1", "verdict": "CONFIRMED", "severity": "P2", "reachability": "Contrived",
         "evidence": [{"file": "a.py", "line": 1}]},
        {"id": "F2", "verdict": "CONFIRMED", "severity": "P2", "reachability": "maybe",
         "evidence": [{"file": "a.py", "line": 1}]},
    ]}
    votes, _ = T.parse_votes(payload, voter="v", finding_ids=["F1", "F2"])
    assert [vote.reachability for vote in votes] == ["contrived", None]


def test_target_interaction_is_not_pre_existing_only_when_the_target_moved():
    finding = _finding(category=T.TARGET_INTERACTION, file="box_agent/agent.py", line=900)
    assert T.is_pre_existing(finding, {}, target_ahead=True) is False
    assert T.is_pre_existing(finding, {}, target_ahead=False) is True
    assert T.is_pre_existing(_finding(file="box_agent/agent.py", line=900), {}, target_ahead=True) is True


PATCH = """diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,3 @@
+a = 1
+b = 2
+c = 3
diff --git a/old.py b/old.py
--- a/old.py
+++ b/old.py
@@ -10,2 +10,2 @@ def f():
 keep = 1
-gone = 2
+added = 2
"""


def _counts(mapping):
    return lambda path: mapping.get(path)


def test_patch_line_map_tracks_new_side_lines_per_file():
    mapping = T.patch_line_map(PATCH)
    assert mapping[6] == ("new.py", 1)
    assert mapping[8] == ("new.py", 3)
    assert mapping[13] == ("old.py", 10)
    assert 14 not in mapping  # removed line has no new side
    assert mapping[15] == ("old.py", 11)


def test_locate_remaps_diff_patch_lines_and_drops_unlocatable_findings():
    patch_map = {**T.patch_line_map(PATCH), 40: ("other.py", 2)}
    findings = [
        _finding(id="ok", file="new.py", line=2),
        _finding(id="patch", file="new.py", line=8, instances=[{"file": "old.py", "line": 15}, {"file": "old.py", "line": 99}]),
        _finding(id="far", file="new.py", line=40),
        _finding(id="ghost", file="missing.py", line=1),
    ]
    kept, dropped, remapped = T.locate_findings(
        findings, line_count=_counts({"new.py": 3, "old.py": 12, "other.py": 5}), patch_map=patch_map,
    )
    assert [(item.id, item.line) for item in kept] == [("ok", 2), ("patch", 3)]
    assert kept[1].instances == [{"file": "old.py", "line": 11}]
    assert [item["id"] for item in remapped] == ["patch"]
    assert {item["id"] for item in dropped} == {"far", "ghost"}
    assert all(item["reason"].startswith("unlocatable") for item in dropped)


def test_remapped_new_file_finding_is_no_longer_pre_existing():
    # The #307 case: a finding in a brand-new file cited a diff.patch line and was labelled Pre-existing.
    changes = T.changed_lines("+++ b/new.py\n@@ -0,0 +1,3 @@\n")
    finding = _finding(file="new.py", line=8)
    assert T.is_pre_existing(finding, changes)
    [kept], _, _ = T.locate_findings([finding], line_count=_counts({"new.py": 3}), patch_map=T.patch_line_map(PATCH))
    assert not T.is_pre_existing(kept, changes)


def test_excluded_paths_drop_findings_and_their_instances():
    patterns = ["vendor/pkg/*"]
    inside = _finding(id="in", file="vendor/pkg/deep/x.py")
    outside = _finding(id="out", file="app.py", instances=[{"file": "vendor/pkg/y.py", "line": 1}, {"file": "b.py", "line": 2}])
    kept, dropped = T.drop_excluded([inside, outside], patterns)
    assert [item.id for item in kept] == ["out"]
    assert kept[0].instances == [{"file": "b.py", "line": 2}]
    assert dropped[0]["id"] == "in"
    assert T.drop_excluded([inside], [])[0] == [inside]


def test_vote_evidence_must_point_at_an_existing_line():
    payload = {"votes": [
        {"id": "F1", "verdict": "CONFIRMED", "severity": "P2", "evidence": [{"file": "a.py", "line": 2012}]},
        {"id": "F2", "verdict": "REJECTED", "evidence": [{"file": "nope.py", "line": 1}, {"file": "a.py", "line": 3}]},
    ]}
    votes, errors = T.parse_votes(payload, voter="v1", finding_ids=["F1", "F2"], line_count=_counts({"a.py": 126}))
    by_id = {vote.finding_id: vote for vote in votes}
    assert by_id["F1"].verdict == "UNSURE"
    assert by_id["F2"].verdict == "REJECTED"
    assert by_id["F2"].evidence == ({"file": "a.py", "line": 3, "note": ""},)
    assert len(errors) == 2


def test_quoted_git_paths_are_decoded():
    quoted = '"b/\\345\\256\\241\\346\\237\\245 \\"x\\".py"'
    patch = f"diff --git {quoted.replace('b/', 'a/')} {quoted}\n--- /dev/null\n+++ {quoted}\n@@ -0,0 +1,2 @@\n+a\n+b\n"
    assert T.changed_lines(patch) == {'审查 "x".py': {1, 2}}
    assert T.patch_line_map(patch)[6] == ('审查 "x".py', 2)


def test_finding_nobody_decided_is_kept_for_humans_only_when_it_could_block():
    unsure = [_vote("UNSURE", voter=f"v{i}") for i in range(3)]
    assert T.tally_finding(_finding(severity="P2"), unsure, voters=3, pre_existing=False).status == T.DISPUTED
    assert T.tally_finding(_finding(severity="P2"), [], voters=3, pre_existing=False).status == T.DISPUTED
    assert T.tally_finding(_finding(severity="P3"), unsure, voters=3, pre_existing=False).status == T.DROPPED
    rejected = [_vote("REJECTED", voter="v1")] + unsure[:2]
    assert T.tally_finding(_finding(severity="P2"), rejected, voters=3, pre_existing=False).status == T.DROPPED


def test_defect_reached_from_a_changed_line_is_not_pre_existing():
    changes = {"box_agent/cli.py": {5}, "box_agent/core.py": set()}
    exposed = _finding(file="box_agent/core.py", line=10, change_location={"file": "box_agent/cli.py", "line": 5})
    unlinked = _finding(file="box_agent/core.py", line=10, change_location={"file": "box_agent/cli.py", "line": 6})
    assert not T.is_pre_existing(exposed, changes)
    assert T.is_pre_existing(unlinked, changes)
    assert T.is_pre_existing(_finding(file="box_agent/core.py", line=10), changes)


def test_unlocatable_change_location_is_cleared_not_trusted():
    finding = _finding(file="a.py", line=2, change_location={"file": "a.py", "line": 999})
    [kept], _, _ = T.locate_findings([finding], line_count=_counts({"a.py": 5}))
    assert kept.change_location is None


def test_confirmed_pre_existing_p1_holds_the_verdict_at_comment():
    votes = [_vote("CONFIRMED", "P1", voter=f"v{i}") for i in range(3)]
    outcome = T.tally_finding(_finding(), votes, voters=3, pre_existing=True)
    assert outcome.status == T.POSTED and not outcome.blocking
    assert T.decide_verdict(preflight="success", tpr="complete", outcomes=[outcome], agent_failures=0) == "COMMENT"
    p3 = T.tally_finding(_finding(severity="P3"), [_vote("CONFIRMED", "P3", voter=f"v{i}") for i in range(3)],
                         voters=3, pre_existing=True)
    assert T.decide_verdict(preflight="success", tpr="complete", outcomes=[p3], agent_failures=0) == "APPROVE"


def test_unverified_proof_never_approves():
    assert T.decide_verdict(preflight="success", tpr="complete", outcomes=[], agent_failures=0,
                            proof="unavailable") == "COMMENT"
    assert T.decide_verdict(preflight="success", tpr="complete", outcomes=[], agent_failures=0,
                            proof="sufficient") == "APPROVE"


def test_adjacent_but_different_findings_are_voted_separately():
    first = _finding(id="a", line=10, category="security", title="Path escape through symlinked workspace",
                     lenses=["security"])
    second = _finding(id="b", line=12, category="security", title="Bearer token written to the debug log",
                      lenses=["security"])
    other_lens = _finding(id="c", line=11, category="security", title="Token leaked into debug log output",
                          lenses=["correctness"])
    assert [item.id for item in T.merge_findings([first, second])] == ["a", "b"]  # same hunter: never merged
    assert len(T.merge_findings([first, other_lens])) == 2  # different lenses, different defects


def test_cross_lens_duplicate_merges_and_keeps_every_report():
    a = _finding(id="a", line=10, severity="P2", title="compute() is undefined", lenses=["correctness"])
    b = _finding(id="b", line=11, severity="P1", title="compute() missing", lenses=["security"],
                 change_location={"file": "box_agent/cli.py", "line": 3})
    [merged] = T.merge_findings([a, b])
    assert merged.id == "b" and merged.severity == "P1" and set(merged.lenses) == {"correctness", "security"}
    assert merged.change_location == {"file": "box_agent/cli.py", "line": 3}
    assert [entry["id"] for entry in merged.merged_from] == ["a"]
    assert merged.merged_from[0]["title"] == "compute() is undefined"



def test_non_list_instances_and_evidence_are_malformed_not_crashes():
    findings, errors = T.parse_findings(
        {"findings": [{"file": "a.py", "line": 1, "severity": "P1", "title": "t", "instances": 5}]},
        lens="x", id_prefix="x-",
    )
    assert findings == [] and errors == ["x[0]: 'instances' must be a list"]
    votes, _ = T.parse_votes({"votes": [{"id": "F1", "verdict": "CONFIRMED", "evidence": 7}]},
                             voter="v1", finding_ids=["F1"])
    assert votes[0].verdict == "UNSURE"


def test_unlocatable_blocking_finding_never_approves():
    assert T.decide_verdict(preflight="success", tpr="complete", outcomes=[], agent_failures=0,
                            unverified=1) == "COMMENT"
