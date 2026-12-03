"""Generate the 4-agent group subsets `team4_flash` (50 groups) and `team4_core` (10 groups).

A group is 4 distinct features of one task; each agent gets one feature. Groups may share
features with other groups, the same way the pair subsets do.

  - team4_flash: stratified by task. Every task with at least 4 features (28 of 30) gets one
    group; the remaining slots go to tasks in proportion to their number of 4-feature groups,
    C(n_features, 4) (largest-remainder allocation). Within a task, groups are sampled uniformly
    at random without replacement.
  - team4_core: a 10-group smoke subset drawn from team4_flash, at most one group per repo so
    it covers as many repos (and languages) as possible.

Seed 42 throughout. Output goes to dataset/subsets/ in the same format as team3_250 (the
subset loader reads 4-feature entries in "pairs" as 4-agent groups).

    python scripts/generate_group_subset.py
"""

from __future__ import annotations

import json
import random
from itertools import combinations
from math import comb
from pathlib import Path

DATASET_DIR = Path(__file__).resolve().parent.parent / "dataset"
GROUP_SIZE = 4
FLASH_GROUPS = 50
CORE_GROUPS = 10
SEED = 42


def enumerate_tasks() -> dict[tuple[str, int], list[int]]:
    """(repo, task_id) -> sorted feature ids, for every task with at least GROUP_SIZE features."""
    out: dict[tuple[str, int], list[int]] = {}
    for repo_dir in sorted(DATASET_DIR.iterdir()):
        if not repo_dir.is_dir() or repo_dir.name in ("subsets", "data"):
            continue
        for task_dir in sorted(repo_dir.glob("task*")):
            if not task_dir.is_dir():
                continue
            fids = sorted(int(f.name[len("feature") :]) for f in task_dir.glob("feature*") if f.is_dir())
            if len(fids) >= GROUP_SIZE:
                out[(repo_dir.name, int(task_dir.name[len("task") :]))] = fids
    return out


def allocate(weights: dict[tuple[str, int], int], total: int) -> dict[tuple[str, int], int]:
    """One slot per task (so every eligible task is covered, as in team3_250), then the remaining
    slots by largest-remainder allocation proportional to each task's weight, capped at the weight."""
    alloc = {k: 1 for k in weights}
    rest = total - len(alloc)
    if rest < 0:
        raise ValueError(f"{total} slots cannot cover {len(alloc)} tasks")
    w_sum = sum(weights.values())
    quotas = {k: rest * w / w_sum for k, w in weights.items()}
    for k, q in quotas.items():
        alloc[k] = min(alloc[k] + int(q), weights[k])
    order = sorted(weights, key=lambda k: (-(quotas[k] - int(quotas[k])), k))
    i = 0
    while sum(alloc.values()) < total:
        k = order[i % len(order)]
        if alloc[k] < weights[k]:
            alloc[k] += 1
        i += 1
    return alloc


def to_subset(name: str, description: str, groups: dict[tuple[str, int], list[list[int]]]) -> dict:
    tasks = [
        {"repo": repo, "task_id": task_id, "pairs": sorted(gs)} for (repo, task_id), gs in sorted(groups.items()) if gs
    ]
    return {
        "name": name,
        "description": description,
        "stats": {
            "tasks": len(tasks),
            "groups": sum(len(t["pairs"]) for t in tasks),
            "repos": len({t["repo"] for t in tasks}),
            "agents_per_group": GROUP_SIZE,
        },
        "tasks": tasks,
    }


def main() -> None:
    rng = random.Random(SEED)
    tasks = enumerate_tasks()
    weights = {k: comb(len(f), GROUP_SIZE) for k, f in tasks.items()}
    alloc = allocate(weights, FLASH_GROUPS)

    flash: dict[tuple[str, int], list[list[int]]] = {}
    for key in sorted(tasks):
        if alloc[key]:
            flash[key] = [list(g) for g in rng.sample(list(combinations(tasks[key], GROUP_SIZE)), alloc[key])]

    # core: one group per repo, from as many repos as possible.
    by_repo: dict[str, list[tuple[tuple[str, int], list[int]]]] = {}
    for key, gs in sorted(flash.items()):
        by_repo.setdefault(key[0], []).extend((key, g) for g in gs)
    repos = sorted(by_repo)
    rng.shuffle(repos)
    core: dict[tuple[str, int], list[list[int]]] = {}
    for repo in repos[:CORE_GROUPS]:
        key, g = rng.choice(by_repo[repo])
        core.setdefault(key, []).append(g)

    out_dir = DATASET_DIR / "subsets"
    subsets = {
        "team4_flash": to_subset(
            "team4_flash",
            f"{FLASH_GROUPS}-group 4-agent subset (4 distinct features per group; one group per task, rest "
            f"proportional to C(n,4), seed={SEED})",
            flash,
        ),
        "team4_core": to_subset(
            "team4_core",
            f"{CORE_GROUPS}-group 4-agent smoke subset drawn from team4_flash, at most one group per repo "
            f"(seed={SEED})",
            core,
        ),
    }
    for name, data in subsets.items():
        (out_dir / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")
        print(f"{name}: {data['stats']}")


if __name__ == "__main__":
    main()
