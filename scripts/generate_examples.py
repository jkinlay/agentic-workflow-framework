#!/usr/bin/env python3
"""Generate complete inert forms and a deterministic offline evidence example."""
from __future__ import annotations
import argparse
import base64
import copy
import hashlib
import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
from agentic.canonical import canonical, fingerprint, sha256
from agentic import VERSION
from agentic.child_process import child_env
from agentic.lifecycle import definition
from agentic.policy import CAPABILITIES, PROTECTED_PATHS, policy_hash
from agentic.review_policy import DEFAULT_RISK_TIERS
from agentic.review_tiers import classify
from agentic.review_completion import gate_review_aggregate, gate_review_tuple
from agentic.gates import (critic_artifact_receipt_sha256,
                           posting_collector_receipt_sha256,
                           review_round_receipt_sha256, review_verdict_json)
from generate_contracts import catalog

NOW = "2026-09-09T12:00:00Z"
WORKFLOW_PATH = ".github/workflows/ci.yml"


def base64_bytes(value):
    return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}


def controller_adapter_config():
    """Inert, operator-pinned reference-adapter form for AWF-32."""
    return {
        "codex": {
            "executable": {"path": "<CODEX_EXECUTABLE>", "sha256": "0" * 64},
            "roles": {
                "writer": {"model": "CHANGE_ME_APPROVED_WRITER_MODEL", "reasoning_effort": "high", "sandbox": "workspace-write"},
                "critic": {"model": "CHANGE_ME_APPROVED_CRITIC_MODEL", "reasoning_effort": "high", "sandbox": "read-only"},
            },
            "isolated_home": "<AWF_CODEX_HOME>",
            "windows_sandbox": "elevated",
            "worktree_root": "<WORKTREE_ROOT>",
            "run_record_directory": "<STATE_DIR>/controller-runs",
            "timeout_seconds": 900,
        },
        "github": {
            "host": "https://github.com", "repository": "CHANGE_ME/CHANGE_ME", "repository_id": 0,
            "project_id": "CHANGE_ME_PROJECT", "scope_sha256": "0" * 64, "base_branch": "main",
            "branch_pattern": "codex/{ticket}-{slug}",
            "expected_actor_id": 0, "auth_profile": "CHANGE_ME_GH_PROFILE",
            "executable": {"path": "<GH_EXECUTABLE>", "sha256": "0" * 64},
            "inventory_endpoint": "repos/CHANGE_ME/CHANGE_ME/issues?state=open",
            "page_size": 100,
        },
        "jira": {
            "enabled": True, "cloud_id": "CHANGE_ME_CLOUD", "site": "https://CHANGE_ME.atlassian.net",
            "provider_project_id": "CHANGE_ME_PROJECT", "project_key": "CHANGE_ME",
            "controller_actor_id": "CHANGE_ME_ACCOUNT", "credential_type": "oauth", "token_env": "AWF_JIRA_TOKEN",
            "merged_status_id": "CHANGE_ME_DONE_STATUS", "merged_transition_id": "CHANGE_ME_DONE_TRANSITION",
            "page_size": 100, "timeout_seconds": 30,
        },
        "outbox": {"directory": "<STATE_DIR>/controller-outbox"},
    }


def uid(name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "https://example.invalid/awf/" + name))


def baseline_examples():
    """Synthetic records demonstrate seals, never observed owner acceptance."""
    from agentic.baseline_review import seal
    common = {'format': 'awf-baseline-1', 'repository': {
        'project_id': uid('baseline-project'), 'repository_id': 101,
        'repository': 'example/project', 'host': 'https://github.com', 'default_branch': 'main'},
        'commit': '1' * 40, 'tree': '2' * 40, 'created_at': NOW, 'execution_authority': False,
        'inventory': [{'path': 'src/app.py', 'mode': '100644', 'object_sha': '3' * 40}]}
    review = seal({**common, 'kind': 'baseline-review',
        'coverage': [{'path': 'src/app.py', 'status': 'reviewed', 'category': None, 'reason': ''}],
        'reconciliation': {'inventory_count': 1, 'reviewed_count': 1, 'excluded_count': 0},
        'findings': [{'id': 'BASE-1', 'file': 'src/app.py', 'line': 1, 'severity': 'MAJOR',
                      'basis': {'criterion_id': 'AC2'}, 'text': 'Synthetic missing input validation'}],
        'dispositions': [{'finding_id': 'BASE-1', 'decision': 'ticket',
                          'notes': 'Owner to authorize a remediation ticket separately'}]})
    waiver = seal({**common, 'kind': 'baseline-waiver', 'reason': 'Synthetic owner waiver example'})
    empty = seal({**common, 'kind': 'no-baseline-required', 'inventory': [], 'coverage': [],
                  'reconciliation': {'inventory_count': 0, 'reviewed_count': 0, 'excluded_count': 0}})
    return {'baseline-review': review, 'baseline-waiver': waiver, 'no-baseline-required': empty}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def specification_review_policy():
    """Confirmed owner decisions, not executable policy admission."""
    decisions = {
        'independence_rule': ('DIFFERENT_FAMILY_OR_HUMAN_IF_A_OR_B', 'Yes, adopt it'),
        'report_scores': (True, 'Yes, report marks'),
        'finding_gate': ('NO_OPEN_BLOCKER_ALL_MAJORS_FIXED_OR_OWNER_ACCEPTED', 'Yes, adopt it'),
        'mechanical_mode': ('SHIPPED_OFFLINE_REQUIRED', 'Yes, ship the script'),
        'round_cap': (3, 'Yes, three then me'),
    }
    parameters = {key: {'value': value, 'status': 'CONFIRMED',
            'owner_quote': quote, 'date': '2026-11-28', 'source': 'owner decision'}
            for key, (value, quote) in decisions.items()}
    parameters['review_gate'] = {
        'value': {'findings_required': True, 'minimum_mark': 9,
                  'exception_mark': 8, 'maximum_exceptions': 1,
                  'exception_requires_no_open_major': True},
        'status': 'CONFIRMED', 'owner_quote': 'Yes, same 9+ rule',
        'date': '2026-11-30', 'source': 'owner decision',
        'replaces': 'findings-only gate; marks never gate'}
    parameters['accepted_major_exemption'] = {
        'value': 'ONLY_OPEN_FINDINGS_OWNER_ACCEPTED_MAJORS_WITH_BOUND_REASONS',
        'status': 'CONFIRMED', 'owner_quote': 'Yes, accepted Major can pass',
        'date': '2026-11-30', 'source': 'owner decision'}
    return {'format': 'awf-spec-review-defaults-1', 'execution_authority': False,
            'parameters': parameters}


def specification_review_example(specification, mechanical, policy, rubric):
    """A synthetic worked review, never an actual independent review."""
    from agentic.specification_checks import fences
    from agentic.specification_review import location_digest
    doc = fences(specification.decode('utf-8'))[0]['specification'][2]
    criteria = [f'C-{i:02}' for i in range(1, 13)]
    identity = {'kind': 'HUMAN', 'family': 'UNKNOWN', 'model': 'synthetic',
        'session': 'synthetic', 'run': 'synthetic', 'effort': 'UNKNOWN', 'tool_version': 'UNKNOWN'}
    finding = {'id': 'SF-001', 'criterion': 'C-05', 'severity': 'MINOR', 'status': 'OPEN',
        'location': '#scope', 'evidence': ['Synthetic scope prose is terse.'],
        'raised': {'document_sha256': sha256(specification),
                   'location_sha256': location_digest(specification, '#scope')},
        'consequence': 'A reader needs a local clarification.',
        'closure_condition': 'Expand the scope explanation.', 'resolution': None,
        'seed_id': None, 'boundary_code': None}
    return {'format': 'awf-spec-review-1', 'synthetic': True,
        'document': {'id': doc['id'], 'version': doc['version'], 'sha256': sha256(specification)},
        'rubric_sha256': sha256(rubric), 'policy_sha256': sha256(policy),
        'declared_profile': copy.deepcopy(doc['profile']), 'effective_profile': copy.deepcopy(doc['profile']),
        'overrides': [], 'mechanical': mechanical,
        'mechanical_sha256': sha256((json.dumps(mechanical, indent=2, ensure_ascii=False) + '\n').encode('utf-8')),
        'author': dict(identity), 'round': 1,
        'rounds': [{'round': 1, 'reviewer': identity, 'evidence': ['Synthetic illustration only; no review executed.']}],
        'coverage': [{'criterion': c, 'status': 'REVIEWED', 'reason': 'Synthetic rubric coverage illustration.'}
                     for c in criteria] + [{'criterion': c, 'status': 'N/A', 'reason': 'Declared profile is off.'} for c in 'ABCDE'],
        'findings': [finding], 'gate': 'PASS', 'previous_record_sha256': None,
        'scorecard': [{'criterion': c, 'mark': 8 if c == 'C-05' else 10,
            'previous_mark': None, 'previous_reason': 'FIRST_REVIEW',
            'findings': ['SF-001'] if c == 'C-05' else [],
            'rationale': 'Local clarification only.' if c == 'C-05' else 'Synthetic coverage and clean checks.'}
            for c in criteria]}


def specification_example():
    """Synthetic document; no observation of a product or live review."""
    data = {
        'format': 'awf-spec-1', 'id': 'SYNTHETIC-FORMATTER', 'version': '1',
        'members': ['specification.md'],
        'profile': {f'P-{i}': {'enabled': False, 'reason': 'inert synthetic text formatter'}
                    for i in range(1, 6)},
        'requirements': [{'id': 'REQ-001', 'anchor': 'REQ-001',
            'statement': 'the formatter returns [[READY]]', 'component': 'COMP-001',
            'environment': 'offline unit test', 'technology': 'plain text'}],
        'components': [{'id': 'COMP-001', 'anchor': 'COMP-001', 'description': 'text formatter'}],
        'tests': [{'id': 'TEST-001', 'anchor': 'TEST-001', 'environment': 'offline unit test',
                   'expectation': 'output equals the literal ready value'}],
        'work_items': [{'id': 'WI-001', 'anchor': 'WI-001', 'tier': 3, 'round_cap': 3,
            'scope': ['src/formatter.py', 'tests/test_formatter.py'], 'dependencies': [],
            'estimate': 1, 'uncertainty': None}],
        'traceability': [{'requirement': 'REQ-001', 'component': 'COMP-001',
                          'test': 'TEST-001', 'work_item': 'WI-001'}],
        'glossary': [{'term': 'READY', 'aliases': [], 'definition': 'the literal ready value',
                      'anchor': 'ready'}],
        'schemas': [{'block': 'value-schema', 'id': 'urn:spec:value'}],
        'examples': [{'block': 'value-example', 'schema': 'value-schema'}],
        'digests': [{'subject': '#value-example', 'convention': 'block-lf',
                     'sha256': hashlib.sha256(b'"ready"\n').hexdigest()}],
        'external_versions': [],
        'evidence': [{'id': 'EV-1', 'anchor': 'evidence-1', 'kind': 'ASSUMPTION',
                      'description': 'illustration only; no formatter was built or tested'}],
        'decisions': [{'id': 'DEC-1', 'anchor': 'decision-1', 'owner': 'example owner',
            'value': 'plain text', 'default': 'none', 'consequence': 'one output format'}],
    }
    headings = ('Profile', 'Problem', 'Scope', 'Design', 'Requirements', 'Tests',
                'Work items', 'Traceability', 'Glossary', 'Evidence', 'Decisions',
                'Schemas and examples', 'References', 'Delivery')
    descriptions = (
        'all five modules are off because this is an inert demonstration.',
        'demonstrate the machine format using a constant formatter.',
        'one return value; storage and live actions are excluded.',
        'a local formatter returns one literal value.',
        'the canonical requirement is in the machine block.',
        'compare the return value with the expected literal.',
        'implement the formatter and its unit test.',
        'the machine rows bind the requirement, component, test and work item.',
        'the machine glossary defines the single capitalized state.',
        'this is synthetic, with no observed execution or review.',
        'the example owner chose one format.',
        'the labelled schema and example below are data, never executed.',
        'no external versions are claimed.',
        'delivery would require implementation and independent review; this example grants no authority.')
    body = '# Synthetic specification example\n\n'
    body += '\n\n'.join(f'<a id="section-{i}"></a>\n## {title}\n\n{description}'
        for i, (title, description) in enumerate(zip(headings, descriptions)))
    body += '\n\n' + '\n'.join(f'<a id="{row["anchor"]}"></a>' for key in (
        'requirements', 'components', 'tests', 'work_items', 'glossary', 'evidence', 'decisions')
        for row in data[key])
    body += '\n\n```awf-spec-json\n' + json.dumps(data, indent=2) + '\n```\n'
    body += '\n```awf-schema-json value-schema\n' + json.dumps({
        '$schema': 'https://json-schema.org/draft/2020-12/schema', '$id': 'urn:spec:value',
        'type': 'string', 'const': 'ready'}) + '\n```\n'
    body += '\n```awf-example-json value-example\n"ready"\n```\n'
    return body


def workflow_blob_sha(repository):
    """Derive the reviewed workflow blob ID and match trusted Git observations."""
    repository = Path(repository).resolve()
    raw = (repository / WORKFLOW_PATH).read_bytes()
    derived = hashlib.sha1(
        b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
    ).hexdigest()
    hashed = subprocess.run(
        ["git", "hash-object", "--stdin"], cwd=repository, input=raw,
        check=True, capture_output=True, env=child_env(),
    ).stdout.decode("ascii").strip()
    if hashed != derived:
        raise ValueError(
            "checked-in workflow bytes disagree with the trusted Git blob observation"
        )
    worktree = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=repository,
        check=False, capture_output=True, text=True, env=child_env(),
    )
    if worktree.returncode == 0 and Path(worktree.stdout.strip()).resolve() == repository:
        observed = subprocess.run(
            ["git", "rev-parse", f"HEAD:{WORKFLOW_PATH}"], cwd=repository,
            check=True, capture_output=True, text=True, env=child_env(),
        ).stdout.strip()
        kind = subprocess.run(
            ["git", "cat-file", "-t", observed], cwd=repository,
            check=True, capture_output=True, text=True, env=child_env(),
        ).stdout.strip()
        if kind != "blob" or observed != derived:
            raise ValueError(
                "checked-in workflow bytes disagree with the trusted Git blob observation"
            )
    return derived


def config(example=True, routing_policy=None, *, fresh_defaults=False):
    role = {"model": "fixture-model" if example else "CHANGE_ME_APPROVED_MODEL", "reasoning_effort": "high",
            "fallback": "deny", "approved_model_ids": ["fixture-model" if example else "CHANGE_ME_APPROVED_MODEL"],
            "permission_profile": "documented-reference-profile", "network_allowlist": []}
    domains = {
        "security": {"required_when_triggered": True, "paths": ["auth/**", "security/**"], "keywords": ["credential", "authentication", "secret"], "risk_flags": ["security"], "reviewer_identity": "fixture-security" if example else "CHANGE_ME_SECURITY_REVIEWER"},
        "data_migration": {"required_when_triggered": True, "paths": ["migrations/**", "schema/**"], "keywords": ["migration", "schema"], "risk_flags": ["schema_or_migration", "data_loss"], "reviewer_identity": "fixture-data" if example else "CHANGE_ME_DATA_REVIEWER"},
        "public_api": {"required_when_triggered": True, "paths": ["api/**", "openapi/**"], "keywords": ["breaking interface", "public API"], "risk_flags": ["public_api"], "reviewer_identity": "fixture-api" if example else "CHANGE_ME_API_REVIEWER"},
        "operations": {"required_when_triggered": True, "paths": ["infra/**", "deploy/**"], "keywords": ["production", "race condition"], "risk_flags": ["concurrency", "production"], "reviewer_identity": "fixture-operations" if example else "CHANGE_ME_OPERATIONS_REVIEWER"},
    }
    result = {"version": 3, "template": {"expected_workflow_version": VERSION},
        "project": {"id": uid("project") if example else str(uuid.UUID(int=0)), "name": "Offline Fixture" if example else "CHANGE_ME_PROJECT", "short_name": "EX" if example else "CHANGE_ME"},
        "jira": {"enabled": True, "cloud_id": "fixture-cloud" if example else None,
            "site": "https://jira.example.invalid" if example else None,
            "provider_project_id": "fixture-project" if example else None,
            "project_key": "EX" if example else None,
            "controller_actor_id": "fixture-controller" if example else None,
            "shared_owner_controller_actor_id": None,
            "scope": {"allow_entire_project": False, "selector_mode": "all", "included_epics": [], "labels_any": ["awf-fixture"] if example else [], "components_any": [], "additional_jql": "", "ownership_required": True},
            "status_map": {"backlog": "Backlog", "ready": "Ready", "in_progress": "In Progress", "in_review": "In Review", "done": "Done"},
            "lifecycle_writes": {"in_progress": True, "in_review": True, "done": True},
            "owner_closure_keywords": ["release", "publication", "qualification", "cutover", "production acceptance"],
            "dependency_direction": "requires", "mutations_owner": "controller"},
        "github": {"host": "https://github.com", "repository_id": 101 if example else None, "repository": "fixture/example" if example else "CHANGE_ME/CHANGE_ME",
            "expected_actor_id": 1001 if example else None,
            "expected_actor_login": "fixture-owner" if example else None,
            "auth_profile": "fixture" if example else None,
            "base_branch": "main", "branch_pattern": "codex/{ticket}-{slug}", "merge_method": "squash", "draft_pr_first": True, "one_repository_per_controller": True},
        "execution": {"profile": "manual_reference", "max_parallel_tickets": 6, "max_parallel_tickets_per_stream": 1,
            "child_env_strip_extra": [],
            "native_streams": {"enabled": True, "dispatch_policy": "ready_independent"},
            "independent_reviewers": {"allocation": "shared_critic"},
            "max_agent_runs_per_ticket": 16, "max_spawn_depth": 1, "max_amendment_cycles": 3, "max_cap_extensions": 2,
            "risk_tiers": copy.deepcopy(DEFAULT_RISK_TIERS), "transient_retry_limit": 2,
            "max_run_seconds": 3600, "max_tool_calls_per_run": 100, "max_tokens_per_ticket": 2000000,
            "max_cost_microusd_per_ticket": None, "daily_project_cost_microusd": None, "one_writer_per_ticket": True,
            "roles": {name: copy.deepcopy(role) for name in ["controller", "worker", "critic", "specialist"]},
            "route_capabilities": {"observation_path": ".agentic/route-capabilities.json", "max_age_days": 30},
            "host_broker": {"enabled": False, "broker_id": "", "lease_before_dispatch": True, "max_workers": 3, "max_heavy_jobs": 1, "max_gpu_jobs": 0, "resources": {}}},
        "validation": {"commands": ["python -m unittest discover -s tests" if example else "CHANGE_ME_TEST_COMMAND"], "ci_candidate_policy": "synthetic_merge_required", "require_candidate_bound_ci_evidence": True,
            "required_ci_checks": [{"name": "unit-tests", "app_id": 42, "workflow_path": ".github/workflows/test.yml", "workflow_sha": "a" * 40, "min_tests_executed": 1, "verifies_history": False}] if example else [],
            "max_evidence_age_seconds": 1800, "test_timeout_seconds": 1800},
        "scope": {"protected_paths": PROTECTED_PATHS, "generated_paths": [], "baseline_owner_exclusions": [], "architecture_docs": [], "product_docs": []},
        "critic": {"required": True, "independent_context": True, "blocking_severities": ["BLOCKER", "MAJOR"],
            "require_re_review_after_any_head_change": True, "require_re_review_after_any_target_base_change": True, "require_full_final_review": True},
        "specialist_reviews": domains,
        "merge_gate": {"human_authorization_required": True, "execution_after_authorization": "owner_manual", "automatic_merge_enabled": False,
            "require_critic_approval_current_tuple": True, "require_specialist_reviews_current_tuple": True, "require_required_ci_green": True,
            "require_zero_unresolved_blocking_threads": True, "invalidate_on_head_change": True, "invalidate_on_target_base_change": True,
            "authorization_ttl_seconds": 900, "trusted_owner_ids": [1001] if example else [], "high_risk_owner_quorum": 1,
            "shared_owner_automation_actor_id": None,
            **({"production_posting_collector_ids": ["github-production-posting-collector"]} if example else {})},
        "controller": {**{key: False for key in ["dispatch_enabled", "auto_dispatch", "auto_request_critic", "auto_resume_amendments", "auto_transition_jira"]},
                       "status_cadence_seconds": 600},
        "audit": {"store_must_be_outside_worktrees": True, "retention_days": 90, "redact_secrets": True},
        "portfolio": {"read_only": True, "cross_project_dispatch": False}}
    from agentic.model_routing import default_policy
    routing = (default_policy() if routing_policy is None
               else copy.deepcopy(routing_policy))
    result["execution"]["model_routing"] = {
        "routing": ".agentic/routing.yaml",
        **{key: copy.deepcopy(routing[key]) for key in (
            "high_risk_flags", "agent_overrides", "ticket_overrides",
            "escalation", "budgets", "adaptive", "reconciliation",
        )},
    }
    project_role_defaults = {
        "controller": ("gpt-5.6-sol", "high"),
        "worker": ("gpt-5.6-luna", "medium"),
        "critic": ("gpt-5.6-sol", "high"),
        "specialist": ("gpt-5.6-sol", "high"),
    }
    if fresh_defaults:
        project_role_defaults = {name: (pair["model"], pair["reasoning_effort"])
                                 for name, pair in routing["role_defaults"].items()}
        result["execution"].update(max_lanes=12, max_parallel_tickets=12)
        result["execution"]["host_broker"]["max_workers"] = 12
    for name, (model, effort) in project_role_defaults.items():
        result["execution"]["roles"][name].update(
            model=model, reasoning_effort=effort,
            approved_model_ids=routing["role_allowed_models"][name])
    if example:
        # Synthetic legacy scenarios must not inherit source/operator routing edits.
        result["execution"]["model_routing"] = copy.deepcopy(routing)
        result["publication"] = {"deny_literals": [], "deny_regexes": [], "internal_hostnames": [],
                                 "large_file_allowances": []}
    return result


def content_binding_config(repository=ROOT, routing_policy=None):
    """Return a separate schema example without changing the legacy fixture."""
    result = config(True, routing_policy)
    check = result["validation"]["required_ci_checks"][0]
    check["workflow_path"] = WORKFLOW_PATH
    check["workflow_blob_sha"] = workflow_blob_sha(repository)
    return result


def example_bundle(cfg, operating=None):
    ac = [{"id": "AC1", "text": "Return the requested label.", "validation": "Assert the output label."},
          {"id": "AC2", "text": "Reject empty input.", "validation": "Assert empty input raises an error."}]
    snapshot = {"schema_version": 3, "issue_id": "2001", "project_key": "EX", "summary": "Validate a label", "description": "Offline illustrative fixture only.",
        "acceptance_criteria": ac, "dependencies": [], "linked_requirements": [], "epic_ids": [], "labels": ["awf-fixture"], "component_ids": []}
    candidate = {"host": "https://github.com", "repository_id": 101, "repository": "fixture/example", "pr_number": 7, "target_base_branch": "main",
        "head_sha": "b" * 40, "target_base_sha": "c" * 40, "merge_base_sha": "c" * 40, "head_tree_sha": "d" * 40,
        "integration_tree_sha": "e" * 40, "tested_merge_sha": "f" * 40, "diff_sha256": "a" * 64, "merge_method": "squash"}
    contract = {"schema_version": 3, "contract_id": uid("contract"), "contract_version": 1, "created_at": NOW,
        "project_id": cfg["project"]["id"], "repository_id": 101, "issue_id": "2001", "ticket": "EX-1",
        "requirements_hash": fingerprint("requirements", snapshot), "policy_hash": policy_hash(cfg, definition()),
        "objective": "Validate one label", "acceptance_criteria": ac, "dependencies": [], "branch_origin_sha": "c" * 40, "target_base_branch": "main",
        "scope": {"expected_paths": ["src/example.py"], "allowed_adjacent_paths": [], "protected_interfaces": [], "forbidden_changes": ["unrelated changes"], "governance_change_authorization": None,
                  "evidence_paths": ["evidence/**", "docs/**"]},
        "validation": {"commands": cfg["validation"]["commands"], "test_cases": ["normal label", "empty input"], "tests_not_applicable_reason": None,
                       "required_resources": [], "platform_distinction": None},
        "risk_flags": {key: False for key in ["security", "schema_or_migration", "public_api", "data_loss", "concurrency", "production"]}, "specialist_domains": [], "disposition": "READY",
        "risk_tier": 2, "tier_justification": "Product source under src/ is outside the Tier 1 eligible paths.",
        "closure_standard": {"kind": "FULL", "accepted_limitations": [], "evidence_required": ["validation command exit 0"]},
        "owner_closure_required": False, "corrects": None}
    classification = classify(cfg, ["src/example.py"], risk_flags=[])
    contract["risk_classification"] = classification
    binding = {"project_id": cfg["project"]["id"], "repository_id": 101, "issue_id": "2001", "requirements_hash": contract["requirements_hash"],
        "contract_hash": fingerprint("contract", contract), "policy_hash": contract["policy_hash"], "candidate_id": fingerprint("candidate", candidate)}
    def record(name, producer_role, **values):
        return {"schema_version": 3, "record_id": uid(name), "created_at": NOW, "producer_id": "fixture-" + producer_role,
                "run_id": uid("run-" + producer_role), "binding": copy.deepcopy(binding), **values}
    evidence = ["urn:awf:fixture:example-evidence"]
    runs = [record("attestation-" + role, role, role=role, context_id=uid("context-" + role), parent_run_id=None,
            model=cfg["execution"]["roles"].get(role, {}).get("model", "fixture-model"), runtime_version="fixture-runtime-1", instruction_hash="a" * 64, permission_profile_hash="b" * 64,
            capabilities=sorted(CAPABILITIES[role]), status="COMPLETE", attestation_evidence=evidence, resources_held=[])
            for role in ["controller", "worker", "critic", "collector"]]
    dispatch = record("dispatch", "controller", contract_id=contract["contract_id"], contract_version=1, role="worker", branch="codex/EX-1-label", worktree_id=uid("worktree"),
        lease={"required": True, "lease_id": uid("lease"), "fencing_token": 1, "expires_at": "2026-09-09T12:15:00Z"},
        collision_check="PASS", collision_evidence=evidence, disposition="PERMITTED", control_generation=1, required_resources=[])
    from agentic.operating import default_operating, validate_operating
    operating = default_operating() if operating is None else copy.deepcopy(operating)
    dispatch["operating_hash"] = validate_operating(operating, cfg).operating_hash
    results = [{"id": item["id"], "verdict": "PASS", "evidence": evidence} for item in ac]
    worker = record("worker-result", "worker", status="COMPLETE", commit_route="WORKER", dispatch_id=dispatch["record_id"], files_changed=["src/example.py"],
        tested_tree=candidate["head_tree_sha"], changes=[{"path": "src/example.py", "action": "modified"}], ignored_untracked=[], acceptance_criteria=results,
        validation=[{"command": cfg["validation"]["commands"][0], "started_at": "2026-09-09T11:59:59Z", "finished_at": NOW,
            "exit_code": 0, "tested_tree_sha": candidate["head_tree_sha"], "clean_checkout": True, "evidence": evidence,
            "tests_discovered": 2, "tests_executed": 2, "declared_skips": [], "unevaluable_files": []}],
        self_review_complete=True, findings_addressed=[], blockers=[], closure={"result": "MET", "evidence": evidence})
    files = [{"path": "src/example.py", "blob_sha": "1" * 40}]
    critic = record("critic-review", "critic", verdict="APPROVE", acceptance_criteria=results, findings=[], prior_finding_ids=[],
        closure={"result": "MET", "evidence": evidence}, coverage={"complete": True, "file_manifest_sha256": fingerprint("file-manifest", files), "reviewed_paths": ["src/example.py"], "omissions": []}, evidence_checked=evidence)
    aggregate = gate_review_aggregate(candidate, critic, [])
    review_tuple = gate_review_tuple(candidate, contract, aggregate)
    reviewers = aggregate["required_reviewers"]
    cycle_id = uid("review-cycle")
    critic_result_json = canonical({
        "reviewer": critic["producer_id"], "verdict": critic["verdict"],
        "findings": critic["findings"],
    }).decode("utf-8")
    critic_result_sha256 = sha256(critic_result_json.encode("utf-8"))
    completion_snapshot = {"cycle_id": cycle_id, "tuple": review_tuple,
        "tuple_sha256": fingerprint("review-tuple", review_tuple),
        "required_reviewers": reviewers,
        "reviewer_set_sha256": fingerprint("reviewer-set", reviewers),
        "counts": {"required": 1, "completed": 1, "acceptable": 1,
                   "failed": 0, "stale": 0, "outstanding": 0},
        "results": [{"reviewer_id": reviewers[0], "state": "ACCEPTABLE",
            "result_sha256": critic_result_sha256,
            "terminal_at": NOW}]}
    submission_id = uid("review-submission")
    review_submission = {"submission_id": submission_id, "cycle_id": cycle_id,
        "completion_snapshot": completion_snapshot,
        "completion_snapshot_sha256": fingerprint("review-completion", completion_snapshot),
        "aggregate": aggregate, "aggregate_sha256": fingerprint("review-aggregate", aggregate),
        "provider_preconditions": {"operation_id": submission_id, "prepared_at": NOW,
            "repository": review_tuple["repository"],
            "base_sha": review_tuple["base_sha"], "head_sha": review_tuple["head_sha"],
            "head_tree_sha": review_tuple["head_tree_sha"],
            "tuple_sha256": completion_snapshot["tuple_sha256"],
            "reviewer_set_sha256": completion_snapshot["reviewer_set_sha256"],
            "completion_snapshot_sha256": fingerprint("review-completion", completion_snapshot),
            "aggregate_sha256": fingerprint("review-aggregate", aggregate)},
        "execution_authority": False}
    ci = record("ci", "collector", retrieval_complete=True, candidate_type="synthetic_merge", checks=[{"name": "unit-tests", "check_id": "check-1", "app_id": 42,
        "workflow_path": ".github/workflows/test.yml", "workflow_sha": "a" * 40, "attempt": 1, "event": "pull_request", "conclusion": "success",
        "tested_tree_sha": candidate["integration_tree_sha"], "tested_commit_sha": candidate["tested_merge_sha"], "tests_executed": 2, "completed_at": NOW, "evidence": evidence, "checkout_depth": "full"}], collector_attestation_id=uid("attestation-collector"))
    pr = record("pr", "collector", state="OPEN", draft=False, mergeable=True, retrieval_complete=True, file_manifest=files,
        body_sha256="0" * 64, blocking_threads=[], scope_pass=True,
        dependency_compatibility_pass=True, ruleset_verified=True, specialist_domains=[], classification_complete=True, collector_attestation_id=uid("attestation-collector"), evidence=evidence)
    publication_scan = {"schema_version": 3, "status": "PASS", "base_sha": candidate["target_base_sha"],
        "head_sha": candidate["head_sha"], "pr_body_sha256": pr["body_sha256"], "additional_pr_body_sha256": [],
        "comment_sha256": [], "mapping_sha256": None, "project_config_sha256": None, "mapping_loaded": False,
        "mapping_location": ".agentic-state/publication-deny.json", "commits_scanned": [candidate["head_sha"]],
        "findings": [], "total_findings": 0, "blocking_findings": 0, "pre_existing_findings": 0,
        "unscanned": [], "unscanned_count": 0, "coverage": {"current_files": True, "commit_messages": True,
            "every_patch": True, "generated_reports": "when committed or passed as provider text",
            "captured_command_output": "when committed or passed as provider text", "strict_utf8": True,
            "pr_bodies": True, "pr_comments": False},
        "execution_authority": False}
    critic_artifact_uri = f"urn:awf:critic-review:{critic['record_id']}"
    artifact_binding = {"critic_run_id": critic["run_id"],
                        "result_sha256": critic_result_sha256,
                        "head_sha": candidate["head_sha"], "round": 1}
    verdict = record("review-verdict-1", "critic", verdict="PASS", tier=classification["tier"], round=1,
        head_sha=candidate["head_sha"], reviewer_id="fixture-critic", pr_comment_url="https://github.com/fixture/example/pull/7#issuecomment-1",
        pr_body_link=f"https://github.com/fixture/example/pull/7#review-verdict-1-{uid('review-verdict-1')}", evidence=evidence + [critic_artifact_uri],
        critic_artifact_binding=artifact_binding,
        owner_review=False, owner_id=1001,
        candidate_binding={"repository_id": candidate["repository_id"], "pr_number": candidate["pr_number"],
                           "base_sha": candidate["target_base_sha"], "head_sha": candidate["head_sha"]},
        critic_review={"record_id": critic["record_id"], "run_id": critic["run_id"], "round": 1, "head_sha": candidate["head_sha"],
                       "verdict": "APPROVE", "findings_sha256": fingerprint("critic-findings", critic["findings"])},
        )
    verdict.pop("schema_version", None)
    verdict_json = review_verdict_json(verdict)
    verdict_sha256 = sha256(verdict_json.encode("utf-8"))
    pr_body = ("Synthetic draft body.\n\n"
               f"review-verdict:1:{verdict['record_id']}:{verdict_sha256}\n")
    pr["body_sha256"] = sha256(pr_body.encode("utf-8"))
    publication_scan["pr_body_sha256"] = pr["body_sha256"]
    provider_comment = verdict_json + "\n\nCritic run: " + verdict["run_id"]
    provider_response = canonical({
        "comment_id": 1, "comment_url": verdict["pr_comment_url"],
        "comment_body": provider_comment, "pr_body": pr_body,
    })
    posting = {"source": "host_observation", "observed_at": NOW,
        "producer_id": "fixture-collector",
        "run_id": next(run["run_id"] for run in runs if run["role"] == "collector"),
        "provider_kind": "github", "critic_artifact_binding": artifact_binding,
        "review_verdict_record_id": verdict["record_id"],
        "review_verdict_sha256": verdict_sha256,
        "repository_id": candidate["repository_id"], "pr_number": candidate["pr_number"],
        "comment_id": 1, "comment_url": verdict["pr_comment_url"],
        "comment_bytes": provider_comment, "comment_sha256": sha256(provider_comment.encode("utf-8")),
        "body_link": verdict["pr_body_link"], "body_bytes": pr_body,
        "body_sha256": pr["body_sha256"],
        "provider_response_bytes": base64_bytes(provider_response),
        "provider_response_sha256": sha256(provider_response),
        "collector_receipt_sha256": "0" * 64}
    test_registration = {"provider_kind": "github", "implementation_sha256": "a" * 64,
        "release_sha256": "b" * 64, "repository_ids": [candidate["repository_id"]], "receipts": {}}
    # The receipt binds the final observation digest.  Its own field is blanked
    # only for that digest calculation, avoiding a self-referential hash.
    posting_digest_basis = copy.deepcopy(posting)
    posting_digest_basis["collector_receipt_sha256"] = "0" * 64
    posting_digest = sha256(canonical(posting_digest_basis))
    posting["collector_receipt_sha256"] = posting_collector_receipt_sha256(
        posting, posting_digest, test_registration)
    verdict["posting_observation"] = posting
    posting_bytes = canonical(posting)
    completion_snapshot_json = canonical(completion_snapshot).decode("utf-8")
    round_receipt = {"critic_artifact_binding": artifact_binding,
        "result_json": critic_result_json, "completion_cycle_id": cycle_id,
        "completion_tuple_sha256": completion_snapshot["tuple_sha256"],
        "completion_reviewer_set_sha256": completion_snapshot["reviewer_set_sha256"],
        "completion_snapshot_json": completion_snapshot_json,
        "completion_snapshot_sha256": review_submission["completion_snapshot_sha256"],
        "review_verdict_json": verdict_json, "review_verdict_sha256": verdict_sha256,
        "posting_observation_json": base64_bytes(posting_bytes),
        "posting_observation_sha256": sha256(posting_bytes)}
    return {"schema_version": 3, "candidate": candidate, "snapshot": snapshot, "contract": contract, "dispatch": dispatch, "worker": worker, "critic": critic,
            "specialists": [], "review_submission": review_submission, "ci": ci, "pr": pr, "runs": runs, "prior_findings": [], "finding_dispositions": [], "cap_disposition": None,
            "publication_scan": publication_scan, "tier_classification": classification, "review_verdicts": [verdict],
            "review_round_receipts": [round_receipt],
            "ticketed_p2_records": [],
            "evidence_registry": [{"uri": evidence[0],
                "sha256": sha256(b"Illustrative evidence; no external test was executed.\n"), "producer_id": "fixture-collector", "retained_until": "2030-01-01T00:00:00Z"},
               {"uri": "urn:awf:review-round-receipt:1", "sha256": review_round_receipt_sha256(round_receipt),
                "producer_id": verdict["producer_id"], "retained_until": "2030-01-01T00:00:00Z"},
               {"uri": critic_artifact_uri, "sha256": critic_artifact_receipt_sha256(verdict),
                "producer_id": verdict["producer_id"], "retained_until": "2030-01-01T00:00:00Z"}],
            "provenance_mode": "offline_fixture"}


def sample(schema, schemas, document=None):
    if document is None:
        document = schema
    if "$ref" in schema:
        address, separator, fragment = schema["$ref"].partition("#")
        if address:
            document = schemas[address.rsplit(":", 1)[-1]]
        target = document
        if separator:
            for token in fragment.removeprefix("/").split("/") if fragment else ():
                target = target[token.replace("~1", "/").replace("~0", "~")]
        return sample(target, schemas, document)
    if "const" in schema:
        return copy.deepcopy(schema["const"])
    if "enum" in schema:
        options = schema["enum"]
        if (document.get("$id") == "urn:awf:1.2:private-deny-scan"
                and options == ["PASS", "BLOCKED"]):
            return "BLOCKED"
        return next((v for v in ["DRAFT", "PROPOSAL", "NOT_READY", "INCOMPLETE", "UNKNOWN", "FAIL", "REQUESTED", "DENY"] if v in options), options[0])
    if "oneOf" in schema:
        return None if any(s.get("type") == "null" for s in schema["oneOf"]) else sample(schema["oneOf"][0], schemas, document)
    kind = schema.get("type")
    if kind == "object":
        # Draft forms expose optional evidence bindings as well as required
        # fields; nullable bindings remain explicitly unobserved until filled.
        return {key: sample(child, schemas, document) for key, child in schema.get("properties", {}).items()}
    if kind == "array":
        return [sample(schema["items"], schemas, document) for _ in range(schema.get("minItems", 0))]
    if kind == "boolean":
        return False
    if kind == "integer":
        return schema.get("minimum", 0)
    if schema.get("format") == "uuid":
        return str(uuid.UUID(int=0))
    if schema.get("format") == "date-time":
        return "1970-01-01T00:00:00Z"
    if schema.get("format") == "uri":
        return "urn:awf:UNFILLED"
    if any(width in schema.get("pattern", "") for width in ("{40}", "{40,64}")):
        return "0" * 40
    if "{64}" in schema.get("pattern", ""):
        return "0" * 64
    return "UNFILLED"


def reference_examples():
    """Deterministic, synthetic examples for each authoritative home."""
    from agentic.references import content_digest
    identities = {
        "jira": {"namespace": "example", "key": "EX-1"},
        "document": {"namespace": "example", "id": "scenario-7"},
        "git": {"repository": "example/project"},
        "evidence": {"uri": "https://evidence.example.invalid/runs/7"},
        "awf_state": {"path": "records/reviews/7.json"},
    }
    contents = {"jira": {"objective": "Example objective", "status": "Ready"},
                "document": b"Illustrative scenario revision 7\n",
                "git": {"commit": "a" * 40, "tree": "b" * 40},
                "evidence": b"Illustrative evidence; no execution occurred.\n",
                "awf_state": b'{"status":"observed"}'}
    revisions = {"jira": {"id": "7", "field_set": ["objective", "status"]},
                 "document": {"version": 7}, "git": contents["git"],
                 "evidence": {"sha256": sha256(contents["evidence"])},
                 "awf_state": {"sha256": sha256(canonical({"status": "observed"}))}}
    records = {}
    for system, identity in identities.items():
        record = dict(system=system, identity=identity, revision=revisions[system],
                      digest_sha256="0" * 64, retrieved_at=NOW, observer="example-observer",
                      provisional=False, execution_authority=False)
        record["digest_sha256"] = content_digest(record, contents[system])
        records[system] = record
    examples = {"reference-" + system: record for system, record in records.items()}
    examples["acceptance-decision"] = dict(build=records["git"],
        environment={"id": "example-test", "revision": "image-7"}, scenario=records["document"],
        evidence=[records["evidence"]], decision="REJECT", decider="example-owner",
        decided_at=NOW, execution_authority=False)
    provisional = copy.deepcopy(records["jira"])
    provisional.update(identity={"provisional_id": "urn:awf:provisional:example-7"}, provisional=True)
    examples["reference-provisional"] = provisional
    return examples


def generate(output_root, source_root=ROOT):
    output_root = Path(output_root)
    source_root = Path(source_root)
    # AWF-115 adds the explicit draft-only selector. Keep this branch
    # compatible with the current catalog until that held lane lands.
    schemas = (catalog(include_ticket_plan=False)
               if "include_ticket_plan" in inspect.signature(catalog).parameters
               else catalog())
    for name, record in reference_examples().items():
        write(output_root / ".agentic/examples" / (name + ".json"), record)
    from agentic.status_report import build_report
    write(output_root / '.agentic/examples/status-report.json', build_report({}))
    from agentic.model_routing import default_policy
    generation_policy = default_policy(
        source_root / ".agentic/tests/fixtures/routing/valid.yaml")
    write(output_root / ".agentic/examples/reference-controller-adapter.json", controller_adapter_config())
    from agentic.operating import default_operating
    fresh_policy = default_policy(source_root / ".agentic/defaults/routing.yaml")
    fresh_operating = default_operating(fresh_policy, count=12)
    # Preserve the shared compatibility baseline and existing project choices.
    # Only the separate fresh-install seed carries the new-project limits.
    from agentic.budgeting import fresh_settings, new_project_settings
    fresh_operating['budgeting'] = fresh_settings()
    from agentic.operating_calendar import effective_calendar
    fresh_operating['operating_calendar'] = effective_calendar({})
    from agentic.reporting.settings import effective_reporting
    fresh_operating['reporting'] = effective_reporting({})
    new_project_operating = copy.deepcopy(fresh_operating)
    new_project_operating['budgeting'] = new_project_settings()
    operating = default_operating(generation_policy)
    operating['reporting'] = effective_reporting({})
    write(output_root / "OPERATING_CONFIG.yaml", fresh_operating)
    write(output_root / ".agentic/examples/OPERATING_CONFIG.yaml", operating)
    write(output_root / ".agentic/templates/source-config/OPERATING_CONFIG.yaml", fresh_operating)
    write(output_root / ".agentic/defaults/OPERATING_CONFIG.yaml", fresh_operating)
    write(output_root / ".agentic/defaults/NEW_PROJECT_OPERATING_CONFIG.yaml", new_project_operating)
    write(output_root / ".agentic/examples/NEW_PROJECT_OPERATING_CONFIG.yaml", new_project_operating)
    write(output_root / ".agentic/workflow.yaml", definition())
    source_config = config(False, fresh_policy, fresh_defaults=True)
    write(output_root / ".agentic/PROJECT_CONFIG.yaml", source_config)
    write(output_root / ".agentic/templates/source-config/PROJECT_CONFIG.yaml", source_config)
    # Installed projects keep their own .agentic/PROJECT_CONFIG.yaml, so the
    # installed self-test reads the shipped default from this managed copy.
    write(output_root / ".agentic/defaults/PROJECT_CONFIG.yaml", source_config)
    unconfigured = config(False, generation_policy)
    unconfigured["execution"]["model_routing"] = copy.deepcopy(generation_policy)
    write(output_root / ".agentic/examples/unconfigured-project.yaml", unconfigured)
    write(output_root / ".agentic/workflow-version.yaml", {"template": {"name": "generic-agentic-development-workflow", "version": VERSION, "schema_revision": 3},
        "installation": {"install_id": None, "last_operation": None, "operation_at": None, "source_manifest_sha256": None, "profile": "manual_reference"}})
    cfg = config(True, generation_policy)
    reviewed_example_config = copy.deepcopy(cfg)
    # Preserve the shared reference fixture's policy binding for independent
    # generators. Optional publication settings live in the content-binding
    # example, which is generated from the complete configured form.
    reviewed_example_config.pop("publication", None)
    # An absent optional empty list preserves legacy reference-policy digests.
    # Fresh defaults and the complete configuration example still expose it.
    reviewed_example_config["scope"].pop("baseline_owner_exclusions", None)
    reviewed_example_config["github"]["expected_actor_id"] = 1002
    write(output_root / ".agentic/examples/PROJECT_CONFIG.yaml",
          reviewed_example_config)
    write(output_root / ".agentic/examples/workflow-content-binding-project.yaml",
          content_binding_config(source_root, generation_policy))
    bundle = example_bundle(reviewed_example_config, operating)
    write(output_root / ".agentic/examples/evidence-bundle.json", bundle)
    write(output_root / ".agentic/examples/controller-status-digest.json", {
        "schema_version": 3, "observed_at": NOW, "kind": "REGULAR", "cadence_seconds": 600,
        "delivery_id": "d" * 64, "all_complete": False,
        "streams": [{"stream": stream, "state": state, "ticket": ticket,
            "actor": actor, "reason": reason, "next_action": action, "resume_trigger": trigger,
            "exact_tuple": "base:c/head:b/tree:d/contract:a/review:e", "activity": activity,
            "verification_gate": "PENDING", "reviewer_completion": {"required": 1, "completed": 0,
                "acceptable": 0, "failed": 0, "stale": 0, "outstanding": 1},
            "open_findings": 0, "jira_status": jira, "updated_at": NOW}
            for stream, state, ticket, actor, reason, action, trigger, activity, jira in [
                ("A", "WORKING", "EX-1", "worker-a", "Eligible scoped action", "Continue implementation",
                 "worker completion", "Implement EX-1", "In Progress"),
                ("B", "PAUSED_INPUT", "EX-2", "owner", "Owner input required", "Await the named decision",
                 "owner decision recorded", "Await input for EX-2", "Open"),
                ("C", "BLOCKED", "EX-3", "controller", "Dependency unavailable", "Continue independent streams",
                 "dependency becomes satisfied", "Blocked on EX-3 dependency", "Open")]]})
    write(output_root / ".agentic/examples/jira-progress.json", {"schema_version": 3, "merged_ticket": "EX-1",
        "scope": "project=EX AND labels=awf-fixture", "observed_at": NOW, "closed": 4,
        "remaining_open": 2, "jira_state": "COUNTED", "scope_sha256": "d" * 64,
        "include_epics": False, "snapshot_id": "fixture-snapshot-1",
        "reason": "authoritative complete scoped Jira observation"})
    from agentic.contracts import Contracts
    from agentic.digest import render
    from agentic.gates import evaluate
    gate = evaluate(reviewed_example_config, definition(), bundle,
                    Contracts(source_root / ".agentic/schemas"), NOW)
    finding = {"id": "F1", "severity": "MAJOR", "summary": "Fixture finding F1", "evidence": ["urn:awf:fixture:example-evidence"], "status": "OPEN",
               "resolution_evidence": [], "basis": {"criterion_id": "AC1"}, "supersedes_finding_id": None, "path": "src/example.py"}
    state = {"ticket": "EX-1", "awf_state": "MERGED", "pr_number": 7, "head_sha": "b" * 40, "base_sha": "c" * 40, "tree_sha": "e" * 40, "risk_tier": 2}
    (output_root / ".agentic/examples/digest-jira.md").write_text(render(state, audience="jira", gate=gate, findings=[finding],
        validation=bundle["worker"]["validation"], ci=bundle["ci"]["checks"], reviewer={"engine": "codex", "run_id": "r-1"}), encoding="utf-8", newline="\n")
    from agentic.references import git_digest
    content = dict(commit=state["head_sha"], tree=state["tree_sha"])
    citation = dict(system="git", identity={"repository": "example/project"},
        revision=content, digest_sha256=git_digest(content), retrieved_at=NOW,
        observer="example-observer", provisional=False, execution_authority=False)
    referenced_state = dict(state, repository=citation["identity"]["repository"],
                            references=[citation], execution_authority=False)
    write(output_root / ".agentic/examples/comment-digest-input.json", referenced_state)
    def example_reader(item):
        return dict(identity=item["identity"], revision=item["revision"], content=content)
    (output_root / ".agentic/examples/digest-jira-references.md").write_text(
        render(referenced_state, audience="jira", reference_reader=example_reader),
        encoding="utf-8", newline="\n")
    (output_root / ".agentic/examples/evidence.txt").write_text("Illustrative evidence; no external test was executed.\n", encoding="utf-8", newline="\n")
    specification_path = output_root / '.agentic/examples/specification.md'
    specification_path.write_text(specification_example(), encoding='utf-8', newline='\n')
    from agentic.specification_checks import check_specification
    mechanical, code = check_specification(specification_path.parent, specification_path.name)
    if code != 0:
        raise ValueError('synthetic specification must pass the offline checker')
    write(output_root / '.agentic/examples/specification-mechanical.json', mechanical)
    policy_path = output_root / '.agentic/defaults/specification-review-policy.json'
    write(policy_path, specification_review_policy())
    write(output_root / '.agentic/examples/specification-review.json', specification_review_example(
        specification_path.read_bytes(), mechanical, policy_path.read_bytes(),
        (source_root / '.agentic/docs/53-SPECIFICATION-REVIEW.md').read_bytes()))
    for name, record in baseline_examples().items():
        write(output_root / '.agentic/examples' / (name + '.json'), record)
    for name, schema in schemas.items():
        # Dedicated configuration and operating surfaces own these forms;
        # generic UNFILLED sampling cannot populate their open objects.
        if name in {"project-config", "evidence-bundle", "candidate", "rules-activation-decision",
                    "operating-config", "operating-change", "operating-epics",
                    "operating-recommendation"}:
            continue
        draft = {"template_for": name, "status": "UNFILLED", "instructions": "Replace all draft values, extract record, then validate shape AND semantics. This wrapper cannot satisfy a runtime record schema.", "record": sample(schema, schemas)}
        if "references" in schema.get("properties", {}):
            draft["instructions"] += (
                " Optional references: remove the references field when unused; otherwise replace"
                " every placeholder with a verified reference matching the record's existing bindings."
                " Placeholder references cannot be submitted as runtime evidence.")
        if name in {"ticket-estimate", "token-forecast", "ticket-attribution-observation", "run-attribution", "usage-report"}:
            draft["instructions"] += " Usage metadata grants no authority; authenticate sources independently."
        if name == "specification-review":
            draft["instructions"] += (" Gate: no open Blocker; every Major fixed or owner-accepted with a recorded reason;"
                " Minors do not block. Exempt criteria whose only open findings are owner-accepted Majors"
                " with bound reasons; otherwise require 9+, except at most one 8"
                " with no open Major. Retained owner-accepted Majors stay below 8."
                " A failed gate at round three reports OWNER_DECISION_REQUIRED; never start an automatic fourth round.")
        if name == "doctor-output":
            draft["record"].update(warnings=[], next_action=None)
            for command, purpose in zip(draft["record"]["commands"],
                                        ("adoption", "verification", "validation", "status", "operating")):
                command["purpose"] = purpose
        filename = "project-status" if name == "project-state" else name
        write(output_root / ".agentic/templates" / (filename + (".json" if name == "controller-event" else ".yaml")), draft)
    print("Generated complete draft forms, configuration and offline evidence fixture")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="verify generated example bytes without changing files")
    args = parser.parse_args(argv)
    if not args.check:
        generate(ROOT)
        return 0
    with tempfile.TemporaryDirectory(prefix="awf-generate-examples-") as raw:
        destination = Path(raw)
        generate(destination)
        drift = []
        for generated in destination.rglob("*"):
            if not generated.is_file():
                continue
            relative = generated.relative_to(destination)
            checked_in = ROOT / relative
            if not checked_in.is_file() or checked_in.read_bytes() != generated.read_bytes():
                drift.append(relative.as_posix())
    if drift:
        print("Generated example drift: " + ", ".join(sorted(drift)), file=sys.stderr)
        return 2
    print("Generated examples are current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
