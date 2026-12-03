"""Tests for 3- and 4-agent groups in task discovery and evaluation dispatch."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from cooperbench.runner import discover_tasks

# `cooperbench.eval.evaluate` is re-exported as a function by the package, so load the module itself.
evaluate_mod = importlib.import_module("cooperbench.eval.evaluate")


def _dataset(tmp_path: Path, subset: dict) -> Path:
    root = tmp_path / "dataset"
    task = root / "toy_task" / "task1"
    for fid in range(1, 7):
        (task / f"feature{fid}").mkdir(parents=True)
    (root / "subsets").mkdir()
    (root / "subsets" / "s.json").write_text(json.dumps(subset))
    return root


def _subset(*groups: list[int]) -> dict:
    return {"tasks": [{"repo": "toy_task", "task_id": 1, "pairs": list(groups)}]}


class TestGroupSubsets:
    def test_four_feature_entries_become_four_agent_runs(self, tmp_path):
        root = _dataset(tmp_path, _subset([1, 2, 3, 4], [2, 4, 5, 6]))
        tasks = discover_tasks(subset="s", dataset_dir=root)
        assert [t["features"] for t in tasks] == [[1, 2, 3, 4], [2, 4, 5, 6]]

    def test_pairs_and_groups_can_share_a_subset(self, tmp_path):
        root = _dataset(tmp_path, _subset([1, 2], [1, 2, 3, 4]))
        assert [t["features"] for t in discover_tasks(subset="s", dataset_dir=root)] == [[1, 2], [1, 2, 3, 4]]

    def test_group_with_missing_or_repeated_feature_is_skipped(self, tmp_path):
        root = _dataset(tmp_path, _subset([1, 2, 3, 99], [1, 1, 2, 3]))
        assert discover_tasks(subset="s", dataset_dir=root) == []

    def test_three_feature_entries_become_three_agent_runs(self, tmp_path):
        root = _dataset(tmp_path, _subset([1, 2, 3], [4, 5, 6]))
        assert [t["features"] for t in discover_tasks(subset="s", dataset_dir=root)] == [[1, 2, 3], [4, 5, 6]]

    def test_five_or_more_features_are_rejected(self, tmp_path):
        root = _dataset(tmp_path, _subset([1, 2, 3, 4, 5]))
        with pytest.raises(ValueError, match="only groups of 2, 3 or 4"):
            discover_tasks(subset="s", dataset_dir=root)

    def test_shipped_team4_subsets_load(self):
        for name, n, size in (("team4_flash", 50, 4), ("team4_core", 10, 4), ("team3_250", 250, 3)):
            tasks = discover_tasks(subset=name)
            assert len(tasks) == n
            assert all(len(set(t["features"])) == size for t in tasks)


class TestGroupDispatch:
    def _run(self, tmp_path: Path, features: list[int], setting: str = "coop") -> dict:
        log_dir = tmp_path / "log"
        log_dir.mkdir()
        for f in features:
            (log_dir / f"agent{f}.patch").write_text(f"patch-{f}\n")
        (log_dir / "solo.patch").write_text("solo\n")
        return {"repo": "toy_task", "task_id": 1, "features": features, "setting": setting, "log_dir": str(log_dir)}

    def test_four_features_use_group_grader_with_patches_in_feature_order(self, tmp_path):
        run = self._run(tmp_path, [9, 2, 7, 5])
        fake = {"both_passed": True, "all_passed": True, "feature_results": [], "error": None}
        with (
            patch.object(evaluate_mod, "test_merged_group", return_value=dict(fake)) as group_grader,
            patch.object(evaluate_mod, "test_merged") as pair_grader,
        ):
            result = evaluate_mod._evaluate_single(run)
        pair_grader.assert_not_called()
        kwargs = group_grader.call_args.kwargs
        assert kwargs["feature_ids"] == [2, 5, 7, 9]
        assert kwargs["patches"] == ["patch-2\n", "patch-5\n", "patch-7\n", "patch-9\n"]
        assert result["both_passed"]
        assert json.loads((Path(run["log_dir"]) / "eval.json").read_text())["repo"] == "toy_task"

    def test_four_feature_solo_uses_group_solo_grader(self, tmp_path):
        run = self._run(tmp_path, [1, 2, 3, 4], setting="solo")
        with patch.object(evaluate_mod, "test_solo_group", return_value={"both_passed": False}) as solo_grader:
            evaluate_mod._evaluate_single(run)
        assert solo_grader.call_args.kwargs["patch"] == "solo\n"
        assert solo_grader.call_args.kwargs["feature_ids"] == [1, 2, 3, 4]

    def test_three_features_use_group_grader(self, tmp_path):
        run = self._run(tmp_path, [3, 1, 2])
        with patch.object(evaluate_mod, "test_merged_group", return_value={"both_passed": True}) as group_grader:
            evaluate_mod._evaluate_single(run)
        assert group_grader.call_args.kwargs["feature_ids"] == [1, 2, 3]

    def test_pairs_still_use_pair_grader(self, tmp_path):
        run = self._run(tmp_path, [1, 2])
        with (
            patch.object(evaluate_mod, "test_merged", return_value={"both_passed": True}) as pair_grader,
            patch.object(evaluate_mod, "test_merged_group") as group_grader,
        ):
            evaluate_mod._evaluate_single(run)
        group_grader.assert_not_called()
        assert pair_grader.call_args.kwargs["feature1_id"] == 1

    def test_gcp_batch_refuses_groups(self, tmp_path):
        runs = [self._run(tmp_path, [1, 2, 3, 4]) | {"log_dir": str(tmp_path / "log")}] * 2
        with (
            patch.object(evaluate_mod, "discover_runs", return_value=runs),
            patch.object(evaluate_mod, "_run_gcp_batch") as batch,
        ):
            evaluate_mod.evaluate(run_name="r", backend="gcp", logs_dir=str(tmp_path))
        batch.assert_not_called()
