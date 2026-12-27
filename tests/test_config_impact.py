"""Edit checks: applying an edit, the representative subset, judging the reach."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("murineshiftwork.config.introspect")

from murineshiftwork.config.introspect import LeafChange, RunDiff  # noqa: E402

from murineshiftwork.logic.migrate import impact  # noqa: E402


def _tree(tmp_path):
    (tmp_path / "machines").mkdir()
    (tmp_path / "machines" / "m.yaml").write_text(
        "# generated\n---\nschema_version: 3\nmachines:\n  m:\n"
        "    devices:\n      cams:\n        type: cameras\n"
        "        groups:\n        - name: g\n          units:\n          - {name: u, hw_id: '1'}\n"
        "    boxes:\n      b:\n        valves:\n          1: {calibration: {substance: water}}\n",
        encoding="utf-8",
    )
    return tmp_path


def _read(root):
    text = (root / "machines" / "m.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(text.split("---\n", 1)[1])["machines"]["m"]


def test_apply_edit_reaches_list_items_and_integer_keys(tmp_path):
    root = _tree(tmp_path)
    impact.apply_edit(
        root,
        {
            "file": "machines/m.yaml",
            "key": "machines.m.devices.cams.groups.0.units.0.hw_id",
            "value": "2",
        },
    )
    impact.apply_edit(
        root,
        {
            "file": "machines/m.yaml",
            "key": "machines.m.boxes.b.valves.1.calibration.substance",
            "value": "sucrose",
        },
    )
    m = _read(root)
    assert m["devices"]["cams"]["groups"][0]["units"][0]["hw_id"] == "2"
    assert m["boxes"]["b"]["valves"][1]["calibration"]["substance"] == "sucrose"
    assert "1" not in m["boxes"]["b"]["valves"]


def test_apply_edit_inherit_delete_and_new_files(tmp_path):
    root = _tree(tmp_path)
    impact.apply_edit(
        root, {"file": "machines/m.yaml", "key": "machines.m.boxes.b", "inherit": True}
    )
    impact.apply_edit(
        root,
        {"file": "machines/m.yaml", "key": "machines.m.devices.cams", "delete": True},
    )
    m = _read(root)
    assert m["boxes"]["b"] == "<inherit>" and "cams" not in m["devices"]
    impact.apply_edit(
        root,
        {
            "file": "subjects/s.yaml",
            "key": "subjects.s.settings.barcode.bits",
            "value": 3,
        },
    )
    text = (root / "subjects" / "s.yaml").read_text(encoding="utf-8")
    assert yaml.safe_load(text.split("---\n", 1)[1])["subjects"]["s"]["settings"]


def test_representative_holds_every_setup_task_mode_and_subject_task():
    combos = [
        {"setup": s, "subject": sub, "task": t, "mode": m}
        for s in ("a", "b")
        for sub in ("x", "y", "z")
        for t in ("t1", "t2")
        for m in ("", "m1")
    ]
    chosen = impact.representative(combos)
    assert len(chosen) < len(combos)
    assert {(c["setup"], c["task"], c["mode"]) for c in chosen} == {
        (c["setup"], c["task"], c["mode"]) for c in combos
    }
    assert {(c["subject"], c["task"]) for c in chosen} == {
        (c["subject"], c["task"]) for c in combos
    }


def _diff(combo, status="changed", pointers=("/settings/barcode/bits",)):
    changes = tuple(LeafChange(p, 1, 2) for p in pointers)
    return impact.ComboDiff(
        combo, RunDiff("r", status, changes if status == "changed" else ())
    )


A = {"setup": "a", "subject": "x", "task": "t", "mode": None}
B = {"setup": "b", "subject": "x", "task": "t", "mode": None}


def test_judge_passes_an_edit_with_the_reach_it_names():
    edit = {
        "key": "k",
        "expect": {"runs": [{"setup": "a"}], "leaves": ["/settings/barcode"]},
    }
    result = impact.judge(edit, [_diff(A), impact.ComboDiff(B, RunDiff("r", "same"))])
    assert result.ok and result.changed == 1


@pytest.mark.parametrize(
    ("diffs", "expect", "problem"),
    [
        ([_diff(B)], {"runs": [{"setup": "a"}]}, "not expected"),
        (
            [_diff(A, pointers=("/devices/x",))],
            {"runs": [{"setup": "a"}], "leaves": ["/settings"]},
            "not an expected leaf",
        ),
        (
            [_diff(A, status="now-refused")],
            {"runs": [{"setup": "a"}]},
            "expected ['changed']",
        ),
        ([], {"runs": [{"setup": "a"}]}, "expected at least 1"),
    ],
)
def test_judge_names_what_reached_too_far(diffs, expect, problem):
    result = impact.judge({"key": "k", "expect": expect}, diffs)
    assert not result.ok
    assert problem in result.problems[0]


def test_a_tree_that_no_longer_loads_fails_unless_expected(tmp_path):
    root = _tree(tmp_path)

    def make(path):
        if path != root:
            raise ValueError("refused")
        return SimpleNamespace(skip_reason=lambda c: None)

    edit = {"file": "machines/m.yaml", "key": "machines.m.boxes.b", "delete": True}
    [failed] = impact.check_edits(root, [edit], [], make)
    assert not failed.ok and "does not load" in failed.problems[0]
    [ok] = impact.check_edits(
        root,
        [{**edit, "expect": {"status": ["load-refused"], "min_runs": 0}}],
        [],
        make,
    )
    assert ok.ok


class _FakeTree:
    """A tree holding some setups; every run is refused with ``reason``."""

    def __init__(self, setups, reason="no"):
        self.setups, self.reason = set(setups), reason

    def skip_reason(self, combo):
        return None if combo["setup"] in self.setups else "setup not in the tree"

    def request(self, combo, run_id=None):
        from murineshiftwork.config import RunRequest

        return RunRequest.session(combo["setup"], combo["subject"], combo["task"])

    def resolve_combo(self, combo, run_id=None):
        from murineshiftwork.config import ConfigError

        raise ConfigError(self.reason)


def _statuses(before, after, combos):
    return [
        d.skipped or d.diff.status for d in impact.diff_trees(before, after, combos)
    ]


def test_a_removed_run_is_now_refused_and_an_added_one_now_resolves():
    combos = [A, B, {**A, "setup": "c"}]
    assert _statuses(_FakeTree("ab"), _FakeTree("a"), combos) == [
        "refused",
        "now-refused",
        "setup not in the tree",
    ]
    [_, added, _] = impact.diff_trees(_FakeTree("a"), _FakeTree("ab"), combos)
    assert added.diff.status == "now-resolves" and "before:" in added.diff.error


def test_an_edit_removing_a_run_fails_its_check():
    diffs = impact.diff_trees(_FakeTree("ab"), _FakeTree("a"), [A, B])
    result = impact.judge({"key": "k", "expect": {"runs": [{"setup": "x"}]}}, diffs)
    assert not result.ok and "setup=b" in result.problems[0]


def test_a_refusal_for_another_reason_is_a_change():
    diffs = impact.diff_trees(_FakeTree("a", "old"), _FakeTree("a", "new"), [A])
    assert diffs[0].diff.status == "changed"
    assert "old -> new" in diffs[0].diff.error


class _Run:
    def __init__(self, name):
        self.name, self.provenance = name, {"/x": "file"}

    def model_copy(self, update):
        copy = _Run(self.name)
        copy.__dict__.update(update)
        return copy


class _Resolving(_FakeTree):
    def __init__(self):
        super().__init__("abc")
        self.calls = 0

    def resolve_combo(self, combo, run_id=None):
        self.calls += 1
        return _Run(combo["setup"])


def test_a_diff_keeps_one_run_and_edits_keep_every_run_without_provenance():
    combos = [A, B, {**A, "setup": "c"}]
    streaming = impact.Resolved(_Resolving(), keep=False)
    for combo in combos:
        streaming(combo)
    assert len(streaming._runs) == 1
    kept = impact.Resolved(_Resolving())
    for combo in [*combos, *combos]:
        assert kept(combo).provenance == {}
    assert (len(kept._runs), kept.tree.calls) == (3, 3)
