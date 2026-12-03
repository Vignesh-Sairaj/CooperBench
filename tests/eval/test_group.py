"""Tests for the 4-agent group grader (cooperbench.eval.group).

The grader's git logic runs for real: ``LocalSandbox`` executes the same bash the Docker sandbox
would, against a throwaway repo, with ``/workspace/repo``, ``/patches`` and ``runner.sh`` mapped
to temp paths. Each feature adds its own file; its tests check that file exists.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from cooperbench.eval import group

FEATURES = [2, 5, 7, 9]
REPO_NAME = "toy_task"
TASK_ID = 1

RUNNER = """#!/bin/bash
# Fake runner.sh: apply the feature patch, then the tests patch, then run the feature's check.
cd {repo}
if [ -n "$2" ]; then git apply {patches}/$2 || exit 2; fi
git apply {patches}/$1 || exit 3
out=$(bash check.sh); echo "$out"
[[ "$out" == *"1 passed"* ]]
"""


class _Result:
    def __init__(self, proc: subprocess.CompletedProcess):
        self.returncode = proc.returncode
        self._out, self._err = proc.stdout, proc.stderr

    def stdout_read(self) -> str:
        return self._out

    def stderr_read(self) -> str:
        return self._err


class LocalSandbox:
    """Runs sandbox commands locally, mapping the container paths into a temp dir."""

    def __init__(self, root: Path):
        self.root = root
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        self.terminated = False

    def _map(self, s: str) -> str:
        return (
            s.replace("/usr/local/bin/runner.sh", str(self.root / "runner.sh"))
            .replace("/workspace/repo", str(self.root / "repo"))
            .replace("/patches", str(self.root / "patches"))
        )

    def exec(self, *args: str) -> _Result:
        proc = subprocess.run([self._map(a) for a in args], capture_output=True, text=True, env=self.env)
        return _Result(proc)

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture
def world(tmp_path: Path):
    """A base repo, a fake dataset with one tests.patch per feature, and a patch factory."""
    repo = tmp_path / "sb" / "repo"
    repo.mkdir(parents=True)
    (tmp_path / "sb" / "patches").mkdir()
    sb = LocalSandbox(tmp_path / "sb")
    (tmp_path / "sb" / "runner.sh").write_text(RUNNER.format(repo=repo, patches=tmp_path / "sb" / "patches"))

    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, env=sb.env, check=True).stdout

    git("init", "-q")
    (repo / "shared.txt").write_text("".join(f"line {i}\n" for i in range(1, 11)))
    git("add", "-A")
    git("commit", "-qm", "base")

    def make_patch(files: dict[str, str]) -> str:
        for name, text in files.items():
            (repo / name).write_text(text)
        git("add", "-A")
        diff = git("diff", "--cached")
        git("reset", "-q", "--hard")
        git("clean", "-qfd")
        return diff

    dataset = tmp_path / "dataset"
    for fid in FEATURES:
        check = f'if [ -f feat{fid}.txt ]; then echo "1 passed"; else echo "1 failed"; exit 1; fi\n'
        tests_patch = make_patch({"check.sh": check})
        d = dataset / REPO_NAME / f"task{TASK_ID}" / f"feature{fid}"
        d.mkdir(parents=True)
        (d / "tests.patch").write_text(tests_patch)

    def feature(fid: int) -> dict[str, str]:
        return {f"feat{fid}.txt": f"feature {fid}\n"}

    return {"sb": sb, "dataset": dataset, "make_patch": make_patch, "feature": feature}


def _merged(world, patches):
    return group.test_merged_group(
        REPO_NAME, TASK_ID, FEATURES, patches, dataset_dir=world["dataset"], sandbox=world["sb"]
    )


def test_is_group_run():
    assert group.is_group_run([1, 2, 3, 4])
    assert group.is_group_run([1, 2, 3])
    assert not group.is_group_run([1, 2])
    assert not group.is_group_run([1, 2, 3, 4, 5])


def test_clean_merge_all_pass(world):
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    r = _merged(world, patches)
    assert r["error"] is None
    assert r["merge"]["status"] == "clean"
    assert r["merge"]["strategy"] == "naive"
    assert r["apply_status"] == {f"agent{i}": "applied" for i in range(1, 5)}
    assert [fr["feature_id"] for fr in r["feature_results"]] == FEATURES
    assert r["n_passed"] == 4 and r["all_passed"] and r["both_passed"]
    assert world["sb"].terminated


def test_three_agent_group(world):
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES[:3]]
    r = group.test_merged_group(
        REPO_NAME, TASK_ID, FEATURES[:3], patches, dataset_dir=world["dataset"], sandbox=world["sb"]
    )
    assert r["merge"]["status"] == "clean"
    assert r["n_features"] == 3 and r["n_passed"] == 3 and r["all_passed"]


def test_missing_feature_fails_group(world):
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    patches[2] = ""  # agent3 submitted nothing
    r = _merged(world, patches)
    assert r["merge"]["status"] == "clean"
    assert r["apply_status"]["agent3"] == "skipped"
    assert [fr["passed"] for fr in r["feature_results"]] == [True, True, False, True]
    assert r["n_passed"] == 3
    assert not r["all_passed"] and not r["both_passed"]


def test_conflict_records_pairs_and_fails(world):
    edit = lambda text: {"shared.txt": "line 1\n" + text + "".join(f"line {i}\n" for i in range(3, 11))}  # noqa: E731
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    patches[1] = world["make_patch"]({**world["feature"](5), **edit("agent2 version\n")})
    patches[3] = world["make_patch"]({**world["feature"](9), **edit("agent4 version\n")})
    r = _merged(world, patches)
    assert r["merge"]["status"] == "conflicts"
    assert r["merge"]["conflict_at_agent"] == 4
    assert r["merge"]["conflict_pairs"] == [[5, 9]]
    assert r["merge"]["strategy"] == "naive"  # agent1 alone does not implement the others
    assert r["n_passed"] == 0 and not r["all_passed"]


def test_conflict_falls_back_to_agent1_when_it_has_everything(world):
    everything = {k: v for f in FEATURES for k, v in world["feature"](f).items()}
    lead = world["make_patch"]({**everything, "shared.txt": "lead\n"})
    other = world["make_patch"]({**world["feature"](5), "shared.txt": "other\n"})
    r = _merged(world, [lead, other, "", ""])
    assert r["merge"]["status"] == "conflicts"
    assert r["merge"]["strategy"] == "solo-agent1"
    assert r["all_passed"] and r["n_passed"] == 4


def test_identical_patches_skip_merge(world):
    everything = {k: v for f in FEATURES for k, v in world["feature"](f).items()}
    p = world["make_patch"](everything)
    r = _merged(world, [p, p, p, p])
    assert r["merge"]["status"] == "identical"
    assert r["all_passed"]


def test_unapplyable_patch_is_missing_input(world):
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    patches[0] = "diff --git a/nope.txt b/nope.txt\n--- a/nope.txt\n+++ b/nope.txt\n@@ -1 +1 @@\n-x\n+y\n"
    r = _merged(world, patches)
    assert r["apply_status"]["agent1"] == "failed"
    assert r["merge"]["status"] == "missing_input"
    assert not r["all_passed"]


def test_wrong_group_size_is_an_error(world):
    for fids in ([2, 5], [2, 5, 7, 9, 11]):
        r = group.test_merged_group(
            REPO_NAME, TASK_ID, fids, [""] * len(fids), dataset_dir=world["dataset"], sandbox=world["sb"]
        )
        assert r["error"] and not r["both_passed"]


def test_solo_group_needs_all_four(world):
    three = {k: v for f in FEATURES[:3] for k, v in world["feature"](f).items()}
    four = {k: v for f in FEATURES for k, v in world["feature"](f).items()}
    three_patch, four_patch = world["make_patch"](three), world["make_patch"](four)  # before the repo is graded
    r = group.test_solo_group(
        REPO_NAME, TASK_ID, FEATURES, three_patch, dataset_dir=world["dataset"], sandbox=world["sb"]
    )
    assert r["setting"] == "solo"
    assert [fr["passed"] for fr in r["feature_results"]] == [True, True, True, False]
    assert r["n_passed"] == 3 and not r["both_passed"]

    r = group.test_solo_group(
        REPO_NAME, TASK_ID, FEATURES, four_patch, dataset_dir=world["dataset"], sandbox=LocalSandbox(world["sb"].root)
    )
    assert r["all_passed"] and r["both_passed"]


@pytest.mark.parametrize(
    ("conflict_idx", "expected_at", "expected_pair"),
    [
        (1, 2, [2, 5]),
        (2, 3, [2, 7]),
    ],
)
def test_conflict_at_earlier_agent(world, conflict_idx, expected_at, expected_pair):
    edit = lambda text: {"shared.txt": "line 1\n" + text + "".join(f"line {i}\n" for i in range(3, 11))}  # noqa: E731
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    patches[0] = world["make_patch"]({**world["feature"](FEATURES[0]), **edit("agent1 version\n")})
    patches[conflict_idx] = world["make_patch"]({**world["feature"](FEATURES[conflict_idx]), **edit("peer version\n")})
    r = _merged(world, patches)
    assert r["merge"]["status"] == "conflicts"
    assert r["merge"]["conflict_at_agent"] == expected_at
    assert r["merge"]["conflict_pairs"] == [expected_pair]
    assert not r["all_passed"]


def test_apply_failure_plus_conflict_preserves_conflict_diagnostics(world):
    edit = lambda text: {"shared.txt": "line 1\n" + text + "".join(f"line {i}\n" for i in range(3, 11))}  # noqa: E731
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    patches[1] = "diff --git a/nope.txt b/nope.txt\n--- a/nope.txt\n+++ b/nope.txt\n@@ -1 +1 @@\n-x\n+y\n"
    patches[2] = world["make_patch"]({**world["feature"](7), **edit("agent3 version\n")})
    patches[3] = world["make_patch"]({**world["feature"](9), **edit("agent4 version\n")})
    r = _merged(world, patches)
    assert r["apply_status"]["agent2"] == "failed"
    assert r["merge"]["status"] == "conflicts"
    assert r["merge"]["conflict_at_agent"] == 4
    assert r["merge"]["conflict_pairs"] == [[7, 9]]
    assert not r["all_passed"]


def test_conflict_fallback_rejects_partial_agent1_pass(world):
    partial = {k: v for f in FEATURES[:2] for k, v in world["feature"](f).items()}
    lead = world["make_patch"]({**partial, "shared.txt": "lead\n"})
    other = world["make_patch"]({**world["feature"](5), "shared.txt": "other\n"})
    r = _merged(world, [lead, other, "", ""])
    assert r["merge"]["status"] == "conflicts"
    assert r["merge"]["strategy"] == "naive"
    assert r["n_passed"] == 0
    assert not r["all_passed"] and not r["both_passed"]


def _install_failing_pre_commit_hook(world, hooks_dir: Path) -> None:
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook = hooks_dir / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'pre-commit rejected' >&2\nexit 1\n")
    hook.chmod(0o755)
    subprocess.run(
        ["git", "config", "core.hooksPath", str(hooks_dir)],
        cwd=world["sb"].root / "repo",
        env=world["sb"].env,
        check=True,
    )


def test_repo_pre_commit_hook_does_not_corrupt_branches(world, tmp_path: Path):
    """A rejecting repo hook (e.g. husky pre-commit) must not block grader commits or leak files."""
    patches = [world["make_patch"](world["feature"](f)) for f in FEATURES]
    _install_failing_pre_commit_hook(world, tmp_path / "hooks")
    r = _merged(world, patches)
    assert r["error"] is None
    assert r["apply_status"] == {f"agent{i}": "applied" for i in range(1, 5)}
    assert r["merge"]["status"] == "clean"
    assert r["all_passed"] and r["n_passed"] == 4


def test_repo_pre_commit_hook_does_not_block_identical_merge(world, tmp_path: Path):
    """Identical-patch normalization must also bypass repo pre-commit hooks."""
    everything = {k: v for f in FEATURES for k, v in world["feature"](f).items()}
    shared = world["make_patch"](everything)
    _install_failing_pre_commit_hook(world, tmp_path / "hooks")
    r = _merged(world, [shared, shared, shared, shared])
    assert r["error"] is None
    assert r["merge"]["status"] == "identical"
    assert r["all_passed"] and r["n_passed"] == 4
