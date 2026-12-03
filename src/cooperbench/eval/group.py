"""Grading for 3- and 4-agent groups (three or four features of one task).

The 2-feature graders in ``sandbox.py`` stay untouched; ``evaluate.py`` routes a run here only
when it has 3 or 4 features (``GROUP_SIZES``). The rules mirror the 2-agent grader:

* coop: every agent's patch goes on its own branch from the base commit; the branches are merged
  one after another with plain ``git merge`` (no union). A clean merge is graded on the merged
  tree, authoritatively. If any merge conflicts (or a non-empty patch fails to apply), the only
  fallback is agent1's patch alone, the same lead-alone fallback as the pair grader.
* solo: the single patch is graded against every feature's tests.

A group passes only if every feature's tests pass (``all_passed``). ``both_passed`` is written
with the same value so existing counters and summaries keep working.
"""

from __future__ import annotations

from datetime import datetime
from itertools import combinations
from pathlib import Path

from cooperbench.eval.backends import get_backend
from cooperbench.eval.backends.base import Sandbox
from cooperbench.eval.sandbox import _filter_test_files, _load_patch, _run_tests, _write_patch
from cooperbench.runner.tasks import DEFAULT_DATASET_DIR
from cooperbench.utils import get_image_name

GROUP_SIZES = (3, 4)  # runs with 5 or more agents are not supported


def is_group_run(features: list[int]) -> bool:
    """Whether a run is a 3- or 4-agent group (graded here) rather than a pair."""
    return len(features) in GROUP_SIZES


def test_merged_group(
    repo_name: str,
    task_id: int,
    feature_ids: list[int],
    patches: list[str | Path | None],
    timeout: int = 600,
    backend: str = "docker",
    dataset_dir: Path | str | None = None,
    sandbox: Sandbox | None = None,
) -> dict:
    """Merge every agent's patch and test the result against every feature's suite.

    Args:
        repo_name: Repository name
        task_id: Task ID
        feature_ids: Feature IDs, in agent order (agent1 gets ``feature_ids[0]``)
        patches: Each agent's patch, in the same order
        timeout: Max seconds for sandbox execution
        backend: Evaluation backend
        dataset_dir: Root of the dataset tree.  Defaults to ``./dataset``.
        sandbox: Pre-built sandbox (tests only); created from ``backend`` when omitted

    Returns:
        Dict with apply_status, merge, feature_results, n_passed, all_passed, both_passed, error
    """
    if len(feature_ids) not in GROUP_SIZES or len(patches) != len(feature_ids):
        return _group_error_result("coop", feature_ids, f"expected {GROUP_SIZES} features, one patch each")

    tests = _load_tests(repo_name, task_id, feature_ids, dataset_dir)
    if isinstance(tests, str):
        return _group_error_result("coop", feature_ids, tests)

    contents = [_filter_test_files(_load_patch(p) or "") for p in patches]
    n = len(feature_ids)

    sb = sandbox or get_backend(backend).create_sandbox(get_image_name(repo_name, task_id), timeout)
    try:
        for i in range(n):
            _write_patch(sb, f"patch{i + 1}.patch", contents[i])
            _write_patch(sb, f"tests{i + 1}.patch", tests[i])

        setup = _setup_group_branches(sb, n)
        if setup.get("error"):
            return _group_error_result("coop", feature_ids, setup["error"])
        base_sha = setup["base_sha"]
        apply_status = setup["apply_status"]

        # Every agent submitted the same tree (STORM shared workspace, or a team that fully
        # integrated): merging would re-apply identical hunks, so grade that one tree directly.
        if contents[0] and all(c == contents[0] for c in contents):
            _normalize_identical(sb, base_sha)
            results = [_run_tests(sb, f"tests{i + 1}.patch", "merged.patch", base_sha) for i in range(n)]
            merge = {"status": "identical", "strategy": "skip-merge-identical", "diff": contents[0][:5000]}
            return _group_result("coop", repo_name, task_id, feature_ids, results, merge, apply_status)

        merge_result = _merge_group(sb, base_sha, n)
        has_conflict = merge_result["conflict_at"] is not None
        if has_conflict:
            merge_status = "conflicts"
        elif "failed" in apply_status.values():
            merge_status = "missing_input"
        else:
            merge_status = "clean"

        strategy = "naive"
        conflict_pairs: list[list[int]] = []
        if merge_status == "clean":
            results = [_run_tests(sb, f"tests{i + 1}.patch", "merged.patch", base_sha) for i in range(n)]
        else:
            if has_conflict:
                conflict_pairs = [[feature_ids[a], feature_ids[b]] for a, b in _pairwise_conflicts(sb, n)]
            results = [_not_run() for _ in range(n)]
            # Lead-alone fallback, as in the pair grader: agent1's patch must pass every suite.
            if apply_status.get("agent1") == "applied":
                solo: list[dict] = []
                for i in range(n):
                    r = _run_tests(sb, f"tests{i + 1}.patch", "patch1.patch", base_sha)
                    solo.append(r)
                    if not r["passed"]:
                        break
                if len(solo) == n and all(r["passed"] for r in solo):
                    results = solo
                    strategy = "solo-agent1"

        merge = {
            "status": merge_status,
            "strategy": strategy,
            "diff": merge_result["diff"][:5000],
            "conflict_at_agent": merge_result["conflict_at"],
            "conflict_pairs": conflict_pairs,
        }
        return _group_result("coop", repo_name, task_id, feature_ids, results, merge, apply_status)
    except Exception as e:  # noqa: BLE001 -- surface as an eval error, like the pair grader
        return _group_error_result("coop", feature_ids, str(e))
    finally:
        sb.terminate()


def test_solo_group(
    repo_name: str,
    task_id: int,
    feature_ids: list[int],
    patch: str | Path | None = None,
    timeout: int = 600,
    backend: str = "docker",
    dataset_dir: Path | str | None = None,
    sandbox: Sandbox | None = None,
) -> dict:
    """Test one solo agent's patch against every feature's suite (3 or 4 features)."""
    if len(feature_ids) not in GROUP_SIZES:
        return _group_error_result("solo", feature_ids, f"expected {GROUP_SIZES} features")

    tests = _load_tests(repo_name, task_id, feature_ids, dataset_dir)
    if isinstance(tests, str):
        return _group_error_result("solo", feature_ids, tests)

    content = _filter_test_files(_load_patch(patch) or "")
    sb = sandbox or get_backend(backend).create_sandbox(get_image_name(repo_name, task_id), timeout)
    try:
        base_sha = sb.exec("bash", "-c", "cd /workspace/repo && git rev-parse HEAD").stdout_read().strip()
        if not base_sha:
            return _group_error_result("solo", feature_ids, "Failed to get base commit SHA")
        _write_patch(sb, "solo.patch", content)
        for i, t in enumerate(tests):
            _write_patch(sb, f"tests{i + 1}.patch", t)
        results = [_run_tests(sb, f"tests{i + 1}.patch", "solo.patch", base_sha) for i in range(len(tests))]
        out = _group_result("solo", repo_name, task_id, feature_ids, results, None, None)
        out["patch_lines"] = len(content.splitlines()) if content else 0
        return out
    except Exception as e:  # noqa: BLE001
        return _group_error_result("solo", feature_ids, str(e))
    finally:
        sb.terminate()


# === Helpers ===


def _load_tests(
    repo_name: str, task_id: int, feature_ids: list[int], dataset_dir: Path | str | None
) -> list[str] | str:
    """Each feature's tests.patch, or an error string naming the first missing one."""
    root = Path(dataset_dir) if dataset_dir is not None else DEFAULT_DATASET_DIR
    task_dir = root / repo_name / f"task{task_id}"
    out = []
    for fid in feature_ids:
        path = task_dir / f"feature{fid}" / "tests.patch"
        if not path.exists():
            return f"Tests patch not found: {path}"
        out.append(path.read_text())
    return out


def _setup_group_branches(sb: Sandbox, n: int) -> dict:
    """Create branches agent1..agentN from the base commit, each with its agent's patch applied."""
    commands = f"""
cd /workspace/repo
git config user.email "eval@cooperbench.local"
git config user.name "CooperBench Eval"
# Disable repo hooks (e.g. husky pre-commit type-checks in react_hook_form_task/85) so
# grading commits cannot be rejected or rewritten and leak staged files across branches.
git config core.hooksPath /dev/null
BASE_SHA=$(git rev-parse HEAD)
echo "BASE_SHA=$BASE_SHA"

apply_patch() {{
    local n=$1
    if [ -s /patches/patch${{n}}.patch ]; then
        if git apply /patches/patch${{n}}.patch 2>&1; then
            echo "PATCH${{n}}_APPLIED"
        elif git apply --3way /patches/patch${{n}}.patch 2>&1; then
            echo "PATCH${{n}}_APPLIED"
        else
            echo "PATCH${{n}}_FAILED"
        fi
    else
        echo "PATCH${{n}}_SKIPPED"
    fi
}}

for i in $(seq 1 {n}); do
    git checkout -q $BASE_SHA 2>&1
    git checkout -q -b agent$i 2>&1
    apply_patch $i
    git add -A
    git commit --no-verify -q -m "Agent $i changes" --allow-empty 2>&1
done
git checkout -q $BASE_SHA 2>&1
echo "SETUP_COMPLETE"
"""
    output = _run(sb, commands)
    if "SETUP_COMPLETE" not in output:
        return {"error": f"Branch setup failed: {output}"}
    base_sha = next((ln.split("=", 1)[1].strip() for ln in output.splitlines() if ln.startswith("BASE_SHA=")), None)
    if not base_sha:
        return {"error": "Failed to get base commit SHA"}

    def status(i: int) -> str:
        if f"PATCH{i}_APPLIED" in output:
            return "applied"
        if f"PATCH{i}_SKIPPED" in output:
            return "skipped"
        return "failed"

    return {"error": None, "base_sha": base_sha, "apply_status": {f"agent{i}": status(i) for i in range(1, n + 1)}}


def _merge_group(sb: Sandbox, base_sha: str, n: int) -> dict:
    """Merge agent2..agentN into agent1's branch in order; stop at the first conflict."""
    commands = f"""
cd /workspace/repo
git checkout -q -B integration agent1 2>&1
for i in $(seq 2 {n}); do
    if git merge agent$i --no-commit --no-ff 2>&1; then
        git commit --no-verify -q -m "Merge agent$i" --allow-empty 2>&1
    else
        echo "CONFLICT_AT=$i"
        git merge --abort 2>/dev/null || git reset -q --hard 2>/dev/null
        exit 0
    fi
done
git diff {base_sha} HEAD > /patches/merged.patch
echo "MERGE_STATUS=clean"
"""
    output = _run(sb, commands)
    conflict_at = None
    for ln in output.splitlines():
        if ln.startswith("CONFLICT_AT="):
            conflict_at = int(ln.split("=", 1)[1])
    diff = sb.exec("cat", "/patches/merged.patch").stdout_read() if conflict_at is None else ""
    return {"conflict_at": conflict_at, "diff": diff, "output": output}


def _pairwise_conflicts(sb: Sandbox, n: int) -> list[tuple[int, int]]:
    """Which agent pairs conflict on their own (0-based indices); diagnostics only."""
    trials = "\n".join(
        f"""git checkout -q --detach agent{a + 1} 2>&1
if ! git merge agent{b + 1} --no-commit --no-ff >/dev/null 2>&1; then echo "PAIR_CONFLICT={a},{b}"; fi
git merge --abort 2>/dev/null; git reset -q --hard 2>/dev/null"""
        for a, b in combinations(range(n), 2)
    )
    output = _run(sb, f"cd /workspace/repo\n{trials}\n")
    pairs = []
    for ln in output.splitlines():
        if ln.startswith("PAIR_CONFLICT="):
            a, b = ln.split("=", 1)[1].split(",")
            pairs.append((int(a), int(b)))
    return pairs


def _normalize_identical(sb: Sandbox, base_sha: str) -> None:
    """Re-emit the shared patch as merged.patch (fixes bad hunk counts, as the pair grader does)."""
    _run(
        sb,
        f"""
cd /workspace/repo
git checkout -q {base_sha} 2>&1
git checkout -q -B identical-merge 2>&1
if git apply /patches/patch1.patch 2>/dev/null || git apply --recount /patches/patch1.patch 2>/dev/null; then
    git add -A
    git commit --no-verify -q -m 'merged' --allow-empty 2>&1
    git diff {base_sha} HEAD > /patches/merged.patch
else
    cp /patches/patch1.patch /patches/merged.patch
fi
""",
    )


def _run(sb: Sandbox, commands: str) -> str:
    result = sb.exec("bash", "-c", commands)
    return result.stdout_read() + result.stderr_read()


def _not_run() -> dict:
    return {"passed": False, "exit_code": None, "tests_passed": 0, "tests_failed": 0, "output": ""}


def _group_result(
    setting: str,
    repo_name: str,
    task_id: int,
    feature_ids: list[int],
    results: list[dict],
    merge: dict | None,
    apply_status: dict | None,
) -> dict:
    feature_results = [
        {
            "feature_id": fid,
            "passed": bool(r["passed"]),
            "exit_code": r.get("exit_code"),
            "tests_passed": r.get("tests_passed", 0),
            "tests_failed": r.get("tests_failed", 0),
            "test_output": r.get("output", ""),
        }
        for fid, r in zip(feature_ids, results, strict=True)
    ]
    n_passed = sum(fr["passed"] for fr in feature_results)
    all_passed = n_passed == len(feature_ids)
    return {
        "repo": repo_name,
        "task_id": task_id,
        "features": list(feature_ids),
        "setting": setting,
        "apply_status": apply_status,
        "merge": merge,
        "feature_results": feature_results,
        "n_features": len(feature_ids),
        "n_passed": n_passed,
        "all_passed": all_passed,
        "both_passed": all_passed,
        "error": None,
        "evaluated_at": datetime.now().isoformat(),
    }


def _group_error_result(setting: str, feature_ids: list[int], error: str) -> dict:
    return {
        "features": list(feature_ids),
        "setting": setting,
        "apply_status": None,
        "merge": {"status": "error", "strategy": None, "diff": ""} if setting == "coop" else None,
        "feature_results": [
            {
                "feature_id": fid,
                "passed": False,
                "exit_code": None,
                "tests_passed": 0,
                "tests_failed": 0,
                "test_output": "",
            }
            for fid in feature_ids
        ],
        "n_features": len(feature_ids),
        "n_passed": 0,
        "all_passed": False,
        "both_passed": False,
        "error": error,
        "evaluated_at": datetime.now().isoformat(),
    }
