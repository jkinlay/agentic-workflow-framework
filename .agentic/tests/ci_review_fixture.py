"""Synthetic exact-candidate CI observations for review-state test setup."""
from copy import deepcopy
from pathlib import Path

from agentic.canonical import load
from agentic.gates import expected_binding
from agentic.lifecycle import definition, review_round_transition as lifecycle_review_round
from agentic.policy import policy_hash

ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-09-09T12:00:00Z"


def observed_ci_context(candidate=None, *, conclusion="success", **candidate_fields):
    """Retain the example collector/run evidence, rebound to this fake candidate."""
    config = load(ROOT / ".agentic/examples/PROJECT_CONFIG.yaml")
    bundle = load(ROOT / ".agentic/examples/evidence-bundle.json")
    current = bundle["candidate"]
    if candidate is not None:
        if "head_sha" in candidate:
            current.update(deepcopy(candidate))
        else:
            current.update(repository_id=candidate["repository_id"],
                           pr_number=candidate["pr"], head_sha=candidate["head"],
                           target_base_sha=candidate["base"],
                           merge_base_sha=candidate["base"],
                           target_base_branch=candidate["base_ref"])
    current.update(candidate_fields)
    config["github"].update(host=current["host"], repository=current["repository"],
                            repository_id=current["repository_id"],
                            base_branch=current["target_base_branch"],
                            merge_method=current["merge_method"])
    bundle["contract"].update(repository_id=current["repository_id"],
                               target_base_branch=current["target_base_branch"],
                               policy_hash=policy_hash(config, definition()))
    bundle["worker"]["tested_tree"] = current["head_tree_sha"]
    for validation in bundle["worker"]["validation"]:
        validation["tested_tree_sha"] = current["head_tree_sha"]
    for check in bundle["ci"]["checks"]:
        check.update(conclusion=conclusion,
                     tested_commit_sha=current["tested_merge_sha"],
                     tested_tree_sha=current["integration_tree_sha"])
    binding = expected_binding(config, definition(), bundle)
    for record in [bundle["worker"], bundle["ci"], *bundle["runs"]]:
        record["binding"] = deepcopy(binding)
    return dict(config=config, bundle=bundle, now=NOW)


def ci_facts(**candidate_fields):
    context = observed_ci_context(**candidate_fields)
    candidate = context["bundle"]["candidate"]
    return dict(ci_context=context, head_sha=candidate["head_sha"], candidate=candidate)


def review_round_with_ci(*args, **kwargs):
    """Supply CI setup while exercising the real lifecycle policy and its caps."""
    return lifecycle_review_round(*args, ci_context=observed_ci_context(), **kwargs)
