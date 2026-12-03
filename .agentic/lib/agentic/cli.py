"""Command-line interface for the released reference tooling."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys

from . import ValidationError, VERSION
from .authorization import make_request, parse_text, request_fields, verify_record
from .canonical import load, load_yaml, loads, now_text, sha256, unique
from .contracts import Contracts
from .gates import evaluate, final_gate_standards_context
from .installer import verify_installed
from .policy import inspect_config, validate_config
from .output import configure_streams, emit_json, json_text, require_ascii_line
from .safeio import snapshot_file
from .child_process import render_bounded_diagnostic

RENDER_INPUT_MAXIMUM = 1_048_576


def _coding_standards_warnings(root, *, config_path=None):
    """Describe proposals and independent accepted observations, without enrolling.

    Only fixed codes and messages leave this boundary. Neither a local filename
    nor a reader exception is suitable for a command-line diagnostic.
    """
    config = None
    try:
        config = load(config_path or root / '.agentic/PROJECT_CONFIG.yaml')
    except (ValidationError, OSError, ValueError, UnicodeError):
        pass
    proposed = isinstance(config, dict) and config.get('coding_standards_file') is not None
    warnings = []
    if proposed:
        try:
            from .configuration import coding_standards_proposal_issue
            problem = coding_standards_proposal_issue(config, root)
        except (ImportError, OSError, SyntaxError):
            problem = True
        warnings.append({'path': '$.coding_standards_file', 'code': 'CODING_STANDARDS_PROPOSED',
            'message': ('Local proposal is invalid or unavailable.' if problem else 'Local proposal is valid.') +
                ' This proposal is not authority and does not enroll coding standards; edit '
                '$.coding_standards_file in .agentic/PROJECT_CONFIG.yaml through owner review.'})
    state = 'UNOBSERVED'
    named_accepted = False
    comparison = ''
    try:
        from .coding_standards_policy import resolve_policy
    except (ImportError, OSError, SyntaxError):
        # Optional diagnostics cannot replace primary verification/validation.
        resolve_policy = None
    try:
        # Supplied external configuration cannot select an unrelated repository.
        associated = config_path is None or Path(config_path).resolve() == (
            root / '.agentic/PROJECT_CONFIG.yaml').resolve()
        if associated and resolve_policy is not None:
            # An invalid proposal/removal must not hide accepted default bytes.
            # The existing resolver reuses PR 315's isolated accepted-policy readers.
            context = config if isinstance(config, dict) else {}
            observation = resolve_policy(root, {key: value for key, value in context.items()
                                               if key != 'coding_standards_file'})
            state = observation.accepted_state.value
            named_accepted = state == 'ENABLED'
            if named_accepted and proposed:
                comparison = (' Local proposal matches the accepted setting.'
                    if observation.standard.path == config['coding_standards_file'] else
                    ' Local proposal differs from the accepted setting.')
    except (ValidationError, OSError, ValueError, KeyError, TypeError, AttributeError, UnicodeError) as exc:
        # A reader refusal may represent a hidden accepted setting. Retain only
        # UNOBSERVED, never the exception's path, content or a disabled claim.
        state = 'UNOBSERVED'
        # A generic failure alone cannot establish a hidden accepted setting.
        # The resolver's specific refusals can; READ_FAILED cannot prove one.
        named_accepted = getattr(exc, 'code', None) not in (None, 'CODING_STANDARDS_READ_FAILED')
    if proposed or named_accepted:
        warnings.append({'path': '$.coding_standards_file',
            'code': 'CODING_STANDARDS_ACCEPTED_' + state,
            'message': {'ENABLED': 'Accepted default-branch setting was observed.',
                        'DISABLED': 'Accepted default-branch setting is absent or null.',
                        'UNOBSERVED': 'Accepted default-branch setting is unobserved.'}[state] + comparison +
                ' This report is not authority and does not enroll coding standards or enable an adapter; '
                'accepted merged bytes and protected project-scoped history govern enrollment.'})
    return warnings


def _with_coding_standards_lines(output, warnings):
    if not warnings:
        return output
    output = dict(output)
    output['warnings'] = [*output.get('warnings', []),
                          *(item['code'] + ': ' + item['message'] for item in warnings)]
    return output


def local_semantics(name, value):
    def recurse(item, key=""):
        if isinstance(item, dict):
            for field, child in item.items():
                recurse(child, field)
        elif isinstance(item, list):
            if key in {"acceptance_criteria", "findings", "prior_findings"} and item:
                unique(item, "id", key)
            for child in item:
                recurse(child)
    recurse(value)
    if name == "owner-authorization":
        decision, fields = parse_text(value["source"]["raw_body"])
        if decision != value["decision"] or fields != request_fields(value):
            raise ValidationError("Raw authorization text disagrees with record fields")
        if sha256(value["source"]["raw_body"].encode()) != value["source"]["raw_body_sha256"]:
            raise ValidationError("Raw authorization digest mismatch")
    if name == "review-completion":
        from .review_completion import validate_completion_semantics
        validate_completion_semantics(value)
    if name == "review-submission":
        from .review_completion import validate_submission_semantics
        validate_submission_semantics(value)
    if name == "controller-status-digest":
        streams = value["streams"]
        if value["all_complete"] != all(item["state"] == "COMPLETE" for item in streams):
            raise ValidationError("Controller all_complete contradicts stream states")
        if len({item["stream"] for item in streams}) != len(streams):
            raise ValidationError("Controller digest has duplicate stream identities")
        for stream in streams:
            counts = stream["reviewer_completion"]
            if (counts["completed"] + counts["outstanding"] != counts["required"] or
                    counts["acceptable"] + counts["failed"] + counts["stale"] != counts["completed"]):
                raise ValidationError("Controller reviewer counts are contradictory")
            if (stream["state"] == "COMPLETE") != (stream["ticket"] is None):
                raise ValidationError("Controller stream ticket contradicts its lifecycle state")
    if name == "jira-progress":
        counted = value["jira_state"] == "COUNTED"
        observed = isinstance(value["closed"], int) and isinstance(value["remaining_open"], int)
        if counted != observed or (counted and not value["snapshot_id"]):
            raise ValidationError("Jira progress state contradicts count/snapshot evidence")
    for finding in value.get("findings", []):
        if finding["status"] == "RESOLVED" and not finding["resolution_evidence"]:
            raise ValidationError("Resolved finding needs evidence")
    return value


class _ReviewedConfigWithRuntime(dict):
    """Expose process-local assignment context without changing reviewed bytes."""

    def __init__(self, reviewed_config, runtime):
        super().__init__(reviewed_config)
        self._runtime = runtime

    def get(self, key, default=None):
        if key == "_awf_runtime":
            return self._runtime
        return super().get(key, default)


def _load_cli_intake_assignment(config, state_path, ticket_key):
    """Load and select one verified controller-owned persisted assignment."""
    from .intake_assignment import load_runtime_assignments
    from .review_tiers import runtime_assignment

    working = dict(config)
    load_runtime_assignments(working, load(state_path), ticket_key=ticket_key)
    runtime = working.pop("_awf_runtime")
    runtime_config = _ReviewedConfigWithRuntime(config, runtime)
    return runtime_config, runtime_assignment(runtime_config, ticket_key=ticket_key)


def _load_cli_disposition_context(config, workflow, contracts, bundle_path,
                                  ticket_key, head_sha):
    """Derive disposition trust roots from the controller-selected candidate."""
    if bundle_path is None:
        raise ValidationError(
            "Critic-driven dispositions require --bundle for the trusted current "
            "ticket, contract, and candidate"
        )
    bundle = load(bundle_path)
    contracts.validate("evidence-bundle", bundle)
    from .gates import expected_binding
    from .policy import policy_hash

    try:
        contract = bundle["contract"]
        candidate = bundle["candidate"]
        trusted_binding = expected_binding(config, workflow, bundle)
        current_policy_hash = policy_hash(config, workflow)
        context_matches = (
            contract["ticket"] == ticket_key
            and contract["policy_hash"] == current_policy_hash
            and candidate["repository_id"] == config["github"]["repository_id"]
            and candidate["head_sha"] == head_sha
        )
    except (KeyError, TypeError) as exc:
        raise ValidationError(
            "Trusted disposition bundle is missing ticket, contract, policy, "
            "repository, or candidate identity"
        ) from exc
    if not context_matches:
        raise ValidationError(
            "Disposition bundle differs from the trusted selected ticket, "
            "contract, repository, policy, or candidate context"
        )
    return bundle, trusted_binding


def main(argv=None, default_root=None):
    configure_streams()
    parser = argparse.ArgumentParser(description=f"Agentic Workflow {VERSION} offline evidence tools; native streams use the host's delegation tools and PR automation uses review_loop.py")
    parser.add_argument("--root", type=Path, default=default_root or Path.cwd())
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("verify-installation")
    reporting_parser = sub.add_parser('reporting-status', help='Read effective reporting settings, channel delivery and coverage; no providers or writes')
    reporting_parser.add_argument('--state', type=Path, required=True)
    reporting_parser.add_argument('--binding', type=Path, required=True, help='Accepted project/repository/scope_revision object')
    reporting_parser.add_argument('--config', type=Path)
    config_parser = sub.add_parser("validate-config")
    config_parser.add_argument("--config", type=Path)
    config_parser.add_argument("--require-enablement", action="store_true",
                               help="Also require pinned CI and actual owner identities; does not qualify an adapter")
    status_parser = sub.add_parser("status")
    status_parser.add_argument("--json", action="store_true", help="Print the state, proofs and single next action as JSON")
    status_parser.add_argument("--require-active", action="store_true",
                               help="Exit 4 unless the highest established project state is ACTIVE")
    status_parser.add_argument("--adoption-pr", type=int, help="Optional adoption PR number; otherwise discover its receipt-changing commit's PR")
    status_parser.add_argument("--gh", help="Trusted host GitHub CLI executable for read-only acceptance observation")
    status_parser.add_argument("--release-source", type=Path, help="Verified release source outside this project; requires an independently approved manifest pin")
    status_parser.add_argument("--expected-manifest-sha256", help="Independent approved source manifest pin; otherwise use the trusted host installed AWF skill")
    status_parser.add_argument("--report", action="store_true", help="Append an opt-in project report to explicit existing external state")
    status_parser.add_argument("--report-input", type=Path, help="Report-only supplied evidence JSON")
    status_parser.add_argument("--report-store", type=Path, help="Existing external AWF state database; never created implicitly")
    doctor_parser = sub.add_parser("doctor", help="Print canonical installed runtime paths and copy/paste-safe PowerShell commands")
    doctor_parser.add_argument("--json", action="store_true", help="Print the versioned doctor result as ASCII-safe JSON")
    doctor_parser.add_argument("--handoff", type=Path,
                               help="Instead compare a received handoff snapshot with this host's observations")
    record_parser = sub.add_parser("validate-record")
    record_parser.add_argument("type")
    record_parser.add_argument("file", type=Path)
    record_parser.add_argument("--head", default=None, help="Candidate head SHA an owner record was signed against (cap dispositions); finding dispositions carry their own head_sha; tier/closure records sign '-'")
    disposition_parser = sub.add_parser(
        "disposition-request",
        help="Create an owner-signable AWF1.2 DISPOSE request; never posts or grants authority",
    )
    disposition_parser.add_argument(
        "type",
        choices=["finding-disposition", "review-cap-disposition", "tier-reassignment", "owner-closure"],
    )
    disposition_parser.add_argument("file", type=Path, help="Unsigned disposition fields JSON")
    disposition_parser.add_argument("--head", required=True,
                                    help="Exact candidate head, or '-' for tier/closure records")
    disposition_parser.add_argument("--config", type=Path)
    disposition_parser.add_argument("--request-id",
                                    help="Pre-issued canonical UUID; generated when omitted")
    disposition_parser.add_argument(
        "--review-verdict", type=Path,
        help="Required AWF review-verdict for finding/cap disposition requests",
    )
    disposition_parser.add_argument(
        "--bundle", type=Path,
        help="Controller-selected current evidence bundle for critic-driven requests",
    )
    disposition_parser.add_argument(
        "--assignment-state", type=Path,
        help="Controller-owned persisted intake-assignment state for critic-driven requests",
    )
    disposition_parser.add_argument(
        "--ticket", help="Ticket key selecting the persisted assignment",
    )
    gate_parser = sub.add_parser("evaluate")
    gate_parser.add_argument("bundle", type=Path)
    gate_parser.add_argument("--config", type=Path)
    gate_parser.add_argument(
        "--assignment-state", type=Path, required=True,
        help="Controller-owned persisted intake-assignment state",
    )
    gate_parser.add_argument("--now", default=None)
    gate_parser.add_argument("--request", action="store_true")
    gate_parser.add_argument(
        "--posting-collector-host-config", type=Path,
        help="Enrolled review-host config used for live posting observation; it cannot declare registry membership",
    )
    auth_parser = sub.add_parser("verify-authorization")
    for key in ["record", "request", "gate", "config"]:
        auth_parser.add_argument("--" + key, type=Path, required=True)
    auth_parser.add_argument("--now", default=None)
    sub.add_parser("capabilities")
    closeout_parser = sub.add_parser("validate-closeout", help="Bind a closeout record to recorded Git objects; never reads the working tree")
    closeout_parser.add_argument("record", type=Path)
    closeout_parser.add_argument("--repository", type=Path, help="Git repository whose object store holds the recorded commits (default: project root)")
    closeout_parser.add_argument("--render", action="store_true", help="Also print the derived Markdown rendering (output only)")
    digest_parser = sub.add_parser("digest", help="Render a fixed-shape evidence digest from validated records")
    digest_parser.add_argument("--ticket", required=True)
    digest_parser.add_argument("--for", dest="audience", choices=["jira", "pr", "owner"], default="owner")
    digest_parser.add_argument("--input", type=Path, required=True, help="JSON with state, gate, findings, validation, ci, reviewer")
    digest_parser.add_argument("--prose", default=None, help="Optional free prose to check against the 80-word cap")
    cap_parser = sub.add_parser("cap-plan", help="Translate an owner cap disposition into the lifecycle event, or refuse it by name")
    cap_parser.add_argument("--disposition", type=Path, required=True)
    cap_parser.add_argument("--findings", type=Path, required=True, help="JSON list of current findings")
    cap_parser.add_argument("--cycles", type=int, required=True)
    cap_parser.add_argument("--extensions", type=int, default=0)
    cap_parser.add_argument("--head", required=True, help="Candidate head SHA the owner signed against")
    cap_parser.add_argument("--review-verdict", type=Path, required=True,
                            help="Exact AWF review-verdict bound by this disposition")
    cap_parser.add_argument("--bundle", type=Path, required=True,
                            help="Controller-selected current evidence bundle")
    cap_parser.add_argument("--config", type=Path)
    cap_parser.add_argument(
        "--assignment-state", type=Path, required=True,
        help="Controller-owned persisted intake-assignment state",
    )
    cap_parser.add_argument("--ticket", required=True, help="Ticket key selecting the persisted assignment")
    preflight_parser = sub.add_parser("preflight", help="Host preflight rows (PASS/WARN/SKIP/N_A); never blocks INSTALLED")
    preflight_parser.add_argument("--config", type=Path)
    preflight_parser.add_argument("--github-identity", type=Path,
                                  help="Trusted host GitHub identity observation JSON")
    preflight_parser.add_argument("--jira-connections", type=Path,
                                  help="Trusted host Jira connection observation JSON")
    jira_parser = sub.add_parser("jira", help="Jira immutable-identity governance operations")
    jira_sub = jira_parser.add_subparsers(dest="jira_command", required=True)
    jira_bind = jira_sub.add_parser("bind", help="Discover binding candidates and create a confirmed config proposal")
    jira_bind.add_argument("--connections", type=Path, required=True,
                           help="Trusted host Jira connection observation JSON")
    jira_bind.add_argument("--confirmation", type=Path,
                           help="Owner-confirmed awf-jira-binding-confirmation-1 record")
    jira_bind.add_argument("--config", type=Path)
    jira_bind.add_argument("--output", type=Path,
                           help="Create a new complete proposed PROJECT_CONFIG file; never overwrites")
    scan_parser = sub.add_parser("publication-scan", help="Scan every commit, patch, changed head file and supplied provider text")
    scan_parser.add_argument("--base", required=True)
    scan_parser.add_argument("--head", required=True)
    scan_parser.add_argument("--pr-body", type=Path, action="append", default=[])
    scan_parser.add_argument("--comment", type=Path, action="append", default=[])
    scan_parser.add_argument("--mapping", type=Path)
    scan_parser.add_argument("--config", type=Path)
    scan_parser.add_argument("--json", action="store_true")
    rewrite_parser = sub.add_parser("publication-rewrite", help="Squash an unpublished branch without changing its final tree")
    rewrite_parser.add_argument("--base", required=True)
    rewrite_parser.add_argument("--branch", required=True)
    rewrite_parser.add_argument("--commits", type=int, required=True)
    rewrite_parser.add_argument("--message-file", type=Path, required=True)
    rewrite_parser.add_argument("--mapping", type=Path)
    rewrite_parser.add_argument("--config", type=Path)
    rewrite_parser.add_argument("--json", action="store_true")
    render_parser = sub.add_parser("publication-render", help="Replace private mapping values in text with logical aliases")
    render_parser.add_argument("--input", type=Path, required=True)
    render_parser.add_argument("--mapping", type=Path)
    handoff_parser = sub.add_parser("handoff", help="Read-only handoff snapshot of verified observations; grants no authority")
    handoff_parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown")
    handoff_parser.add_argument("--output", type=Path, help="Also create this new JSON file; never overwrites")
    args = parser.parse_args(argv)
    from .jira_owner_visibility import jira_owner_warnings, with_jira_owner_warnings
    diagnostic_warnings = []
    visibility = []
    try:
        root = args.root.absolute()
        if args.command in {'verify-installation', 'validate-config', 'doctor', 'status'}:
            visibility = _coding_standards_warnings(root, config_path=getattr(args, 'config', None))
        if args.command in {'verify-installation', 'verify-authorization', 'validate-config', 'doctor'}:
            from .shared_owner_policy import shared_owner_warnings
            try:
                diagnostic_warnings = shared_owner_warnings(load(
                    getattr(args, 'config', None) or root / '.agentic/PROJECT_CONFIG.yaml'))
            except (ValidationError, OSError, ValueError):
                # Reporting cannot replace the command's existing diagnostics.
                pass
            visibility = jira_owner_warnings(root, config_path=getattr(args, 'config', None)) + visibility
        if args.command == 'reporting-status':
            from .operating import read_operating
            from .reporting.observations import inspect_reporting
            config = load(args.config or root / '.agentic/PROJECT_CONFIG.yaml')
            snapshot = read_operating(root, config)
            from .protected_settings import require_budget_policy
            require_budget_policy(snapshot)
            binding = load(args.binding)
            if (not isinstance(binding, dict) or set(binding) != {'project', 'repository', 'scope_revision'} or
                    binding['project'] != config['project']['id'] or binding['repository'] != str(config['github']['repository_id'])):
                raise ValidationError('REPORT_SCOPE_BINDING_MISMATCH')
            emit_json(inspect_reporting(args.state, snapshot.config, binding, worktree_roots=[root]))
            return 0
        if args.command == "handoff" or (args.command == "doctor" and args.handoff is not None):
            from .handoff import build_snapshot, compare_snapshot, render_markdown
            snapshot = build_snapshot(root)
            if args.command == "doctor":
                output = compare_snapshot(load(args.handoff), snapshot)
                output = with_jira_owner_warnings(output, diagnostic_warnings + visibility)
                print(json.dumps(output, indent=2, ensure_ascii=False))
                return {"MATCH": 0, "DRIFT": 2}.get(output["status"], 1)
            if args.output:
                with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                    json.dump(snapshot, stream, indent=2, ensure_ascii=False)
                    stream.write("\n")
            print(json.dumps(snapshot, indent=2, ensure_ascii=False) if args.json else render_markdown(snapshot), end="\n" if args.json else "")
            return 0
        if args.command == "publication-scan":
            from .publication import render_scan, scan_repository
            output = scan_repository(root, args.base, args.head, pr_body_paths=args.pr_body,
                                     comment_paths=args.comment, mapping_path=args.mapping, config_path=args.config)
            print(json_text(output) if args.json else render_scan(output), end="")
            return 0 if output["status"] == "PASS" else 2
        elif args.command == "publication-rewrite":
            from .publication import rewrite_unpublished
            output = rewrite_unpublished(root, args.base, args.branch, args.commits, args.message_file,
                                         mapping_path=args.mapping, config_path=args.config)
            if args.json:
                emit_json(output)
            else:
                print(f"Publication rewrite: {output['status']}\nOld head: {output['old_head']}\nNew head: {output['head_sha']}\nTree: {output['head_tree']}\n{output['reflog_notice']}")
            return 0
        elif args.command == "publication-render":
            from .publication import load_mapping, render_aliases
            mapping, _digest, _path = load_mapping(root, args.mapping)
            data = snapshot_file(args.input, maximum=RENDER_INPUT_MAXIMUM).data
            # Preserve the replacement decoding and universal newlines of read_text.
            text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            print(render_aliases(text, mapping), end="")
            return 0
        elif args.command == "capabilities":
            output = {"version": VERSION, "profile": "manual_reference", "live_dispatch": False, "live_jira_mutations": False,
                      "live_merge": False, "available": ["installation", "schema_validation", "offline_gate_evaluation", "authorization_consistency", "local_state_library", "simulation_tests"],
                      "separate_host_review_loop": {"entry_point": ".agentic/scripts/review_loop.py", "available": True,
                          "automatic_by_default_after_enrollment": True, "can_launch_codex_and_push_amendments": True,
                          "requires_external_host_qualification": True, "installer_activates_schedule": False,
                          "max_active_host_ticks": 1, "capacity_scope": "enrolled PR review-loop ticks only",
                          "merge_or_jira_write": False},
                      "model_routing": {"entry_point": ".agentic/scripts/route_model.py",
                          "default_profile": "balanced", "configured_automatic_escalation": True,
                          "durable_budget_reservations": True, "adaptive_default": "shadow",
                          "launches_models": False, "attests_actual_model": False,
                          "provider_enforced_usage_caps": False, "scheduled_pr_loop_integration": False},
                      "project_coordination": {"routine_authorization_prompts": False,
                          "explicit_next_step_reporting": True,"proactive_native_stream_agents": False,
                          "native_coordination_mode": "durable reference controller with host adapters",
                          "continuous_controller_entry_point": ".agentic/scripts/workflow.py controller",
                          "review_completion_entry_point": ".agentic/scripts/workflow.py review-completion",
                          "durable_digest_outbox": True,
                          "all_reviewers_terminal_before_submission": True,
                          "launches_native_agents": False, "attests_active_writers": False,
                          "execution_cap_increases_require_human_direction": True,
                          "native_streams_enabled_by_default": True, "default_max_parallel_tickets": 12,
                          "default_operating_streams": 12, "operating_ceiling_is_not_active_count": True,
                          "default_max_parallel_tickets_per_stream": 1,
                          "writer_count_includes_coordinator_when_implementing": True,
                          "requires_separate_concurrency_activation": False,
                          "requires_review_loop_qualification_for_native_streams": False,
                          "requires_reference_controller_or_broker": False,
                          "defaults_are_not_observed_runtime_capacity": True,
                          "status_update_ends_work": False, "project_cycle_command": "project_status.py cycle",
                          "continue_all_ready_streams_and_reviews": True,
                          "input_draft_transport": "optional host compare-and-set adapter; copyable text fallback",
                          "ships_codex_composer_adapter": False, "submits_authorizations": False,
                          "stream_plan_entry_point": ".agentic/scripts/plan_streams.py",
                          "status_entry_point": ".agentic/scripts/project_status.py",
                          "native_host_delegation_required": True,"automatic_jira_mutations": False}}
        elif args.command == "doctor":
            from .runtime_commands import command_catalog, render_doctor
            output = command_catalog(root)
            output = _with_coding_standards_lines(output, [item for item in visibility
                if item['code'].startswith('CODING_STANDARDS_')])
            Contracts(root / ".agentic/schemas").validate("doctor-output", output)
            if args.json:
                emit_json(output)
            else:
                print(render_doctor(output), end="")
            runtime = output["runtime"]
            return 0 if runtime["interpreter_exists"] and runtime["entry_point_exists"] else 2
        elif args.command == "preflight":
            from .host_preflight import preflight
            output = preflight(root,
                config=load(args.config) if args.config else None,
                github_observation=load(args.github_identity) if args.github_identity else None,
                jira_connections=load(args.jira_connections) if args.jira_connections else None)
            if any(item.get('operating_refused') for item in output['rows']):
                emit_json(output)
                return 2
        elif args.command == "digest":
            from .digest import check_prose, digest_sha256, render
            value = load(args.input)
            state = dict(value.get("state", {}))
            state.setdefault("ticket", args.ticket)
            if args.prose is not None:
                check_prose(args.prose)
            contracts = Contracts(root / ".agentic/schemas")
            if value.get("gate") is not None:
                contracts.validate("final-gate", value["gate"])
            from jsonschema import Draft202012Validator
            finding_schema = contracts.schemas["critic-review"]["properties"]["findings"]["items"]
            for finding in value.get("findings", []):
                errors = list(Draft202012Validator(finding_schema, registry=contracts.registry, format_checker=contracts.formats).iter_errors(finding))
                if errors:
                    raise ValidationError("digest finding rejected: " + errors[0].message)
            body = render(state, audience=args.audience, gate=value.get("gate"), findings=value.get("findings", []),
                          validation=value.get("validation"), reviewer=value.get("reviewer"), ci=value.get("ci"),
                          accepted_policy_root=root)
            print(body, end="")
            emit_json({"digest_sha256": digest_sha256(body), "event_type": "evidence_comment", "execution_authority": False}, stream=sys.stderr)
            return 0
        elif args.command == "status":
            from .providers.github_status import project_status, render_status
            output = project_status(root, adoption_pr=args.adoption_pr, gh=args.gh,
                                    release_source=args.release_source, expected_manifest_sha256=args.expected_manifest_sha256)
            output = _with_coding_standards_lines(output, visibility)
            report_result = None
            if args.report:
                if args.report_input is None or args.report_store is None:
                    report_result = {"status": "NOT_RUN", "reason": "REPORT_ARGUMENTS_REQUIRED: supply --report-input and --report-store"}
                else:
                    try:
                        from .status_report_store import run_report
                        report_result = run_report(root, args.report_input, args.report_store)
                    except Exception as exc:
                        report_result = {"status": "FAILED", "reason": render_bounded_diagnostic(
                            str(exc), code="STATUS_REPORT_FAILED", paths=(
                                root, root / ".agentic/PROJECT_CONFIG.yaml",
                                args.report_input, args.report_input.absolute(),
                                args.report_store, args.report_store.absolute()))}
                if report_result["status"] == "NOT_RUN":
                    print(render_bounded_diagnostic(report_result["reason"],
                          code="STATUS_REPORT_NOT_RUN"), file=sys.stderr)
                elif report_result["status"] == "UNKNOWN":
                    print(render_bounded_diagnostic(report_result["reason"],
                          code="STATUS_REPORT_UNKNOWN"), file=sys.stderr)
                elif report_result["status"] == "FAILED":
                    print(report_result["reason"], file=sys.stderr)
                output = {**output, "status_report": report_result}
            if args.json:
                emit_json(output)
            else:
                rendered = render_status(output)
                require_ascii_line(rendered.splitlines()[0])
                print(rendered)
                if report_result is not None:
                    from .status_report import render_text
                    print("Status report: " + report_result["status"])
                    print(render_text(report_result["report"]) if "report" in report_result else report_result["reason"])
            if args.require_active and output['project_state'] != 'ACTIVE':
                return 4
            if output.get('operating', {}).get('status') in {'REJECTED', 'ACCESS_UNAVAILABLE'}:
                return 2
            return 0 if output['project_state'] is not None else 2
        else:
            digest = verify_installed(root)
            if args.command == "verify-installation":
                output = {"integrity_valid": True, "source_manifest_sha256": digest, "execution_authority": False}
                from .installer import retained_directory_status
                retained = retained_directory_status(root)
                if retained:
                    output['installation_recovery'] = retained
            else:
                contracts = Contracts(root / ".agentic/schemas")
                workflow = load(root / ".agentic/workflow.yaml")
                if args.command == "jira":
                    from .provider_identity import jira_binding_plan
                    from .shared_owner_policy import _legacy_owner_root, _refuse_hidden_opt_out
                    config_path = args.config or root / ".agentic/PROJECT_CONFIG.yaml"
                    config = load(config_path)
                    confirmation = load(args.confirmation) if args.confirmation else None
                    output = jira_binding_plan(config, load(args.connections), confirmation,
                                               now=now_text(),
                                               accepted_policy_root=_legacy_owner_root(config, root))
                    if confirmation is not None:
                        _refuse_hidden_opt_out(config, root)
                    if args.output:
                        if confirmation is None or output["status"] != "CONFIRMED":
                            raise ValidationError("--output requires an exact owner-confirmed binding")
                        proposed = json.loads(json.dumps(config))
                        proposed["jira"].update(output["binding_patch"])
                        args.output.parent.mkdir(parents=True, exist_ok=True)
                        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                            json.dump(proposed, stream, indent=2, ensure_ascii=False)
                            stream.write("\n")
                        output["recorded_path"] = str(args.output)
                        output["source_config_unchanged"] = True
                elif args.command == "validate-config":
                    config_path = args.config or root / ".agentic/PROJECT_CONFIG.yaml"
                    workflow_path = root / ".agentic/workflow.yaml"
                    before_config = config_path.read_bytes()
                    before_workflow = workflow_path.read_bytes()
                    config = (loads(before_config.decode("utf-8")) if config_path.suffix.lower() == ".json"
                              else load_yaml(before_config))
                    workflow = load_yaml(before_workflow)
                    instructions = root / "PROJECT_INSTRUCTIONS.md"
                    before_instructions = instructions.read_bytes() if instructions.is_file() else None
                    output = inspect_config(config, workflow, contracts, project_instructions=(
                        before_instructions.decode("utf-8") if before_instructions is not None else None),
                        project_root=root)
                    from .operating_status import with_operating
                    output = with_operating(root, config, output)
                    after_instructions = instructions.read_bytes() if instructions.is_file() else None
                    if (config_path.read_bytes(), workflow_path.read_bytes(), after_instructions) != (
                            before_config, before_workflow, before_instructions):
                        output.update(status="UNOBSERVED", diagnostic={"classification": "CONCURRENT_CHANGE",
                            "path": ".agentic configuration paths"}, execution_authority=False)
                        output = with_jira_owner_warnings(output, visibility)
                        print(json.dumps(output, indent=2, ensure_ascii=False))
                        return 2
                    output.update(configuration_valid_for="adoption", policy_hash=output['policy_sha256'])
                    if output['status'] == 'REJECTED':
                        output = with_jira_owner_warnings(output, visibility)
                        emit_json(output)
                        return 2
                    if args.require_enablement:
                        from .configuration import require_enablement_config
                        require_enablement_config(config, workflow, contracts)
                        output['enablement_configuration_valid'] = True
                        output['adapter_qualification_still_required'] = True
                elif args.command == "disposition-request":
                    from .authorization import make_owner_disposition_request
                    config = load(args.config or root / ".agentic/PROJECT_CONFIG.yaml")
                    disposition = load(args.file)
                    if args.type in {"finding-disposition", "review-cap-disposition"}:
                        if (args.review_verdict is None or args.assignment_state is None
                                or args.ticket is None):
                            raise ValidationError(
                                "Critic-driven disposition requests require --review-verdict, "
                                "--assignment-state, and --ticket"
                            )
                        config, assignment = _load_cli_intake_assignment(
                            config, args.assignment_state, args.ticket
                        )
                        bundle, trusted_binding = _load_cli_disposition_context(
                            config, workflow, contracts, args.bundle,
                            args.ticket, args.head,
                        )
                        from .gates import verify_disposition_review_binding
                        from .policy import policy_hash
                        verify_disposition_review_binding(
                            disposition, args.type, load(args.review_verdict),
                            contracts, args.head,
                            expected_binding=trusted_binding, config=config,
                            assignment_record=assignment,
                            expected_policy_hash=policy_hash(config, workflow),
                            expected_ticket_key=args.ticket,
                            candidate=bundle["candidate"],
                        )
                    elif args.review_verdict is not None:
                        raise ValidationError(
                            "Tier and closure disposition requests do not consume critic rounds"
                        )
                    output = make_owner_disposition_request(
                        disposition, args.type, config, head_sha=args.head,
                        authorization_request_id=args.request_id,
                    )
                    from .shared_owner_policy import _refuse_hidden_opt_out
                    _refuse_hidden_opt_out(config, root)
                elif args.command == "validate-record":
                    value = load(args.file)
                    contracts.validate(args.type, value)
                    local_semantics(args.type, value)
                    output = {"record_shape_and_local_semantics_valid": True, "cross_record_validation_required": True, "live_source_verified": False, "execution_authority": False}
                    if args.type == "ticket-contract":
                        from .review_policy import check_tier_declaration
                        config = load(root / ".agentic/PROJECT_CONFIG.yaml")
                        paths = value["scope"]["expected_paths"] + value["scope"]["allowed_adjacent_paths"]
                        output["risk_tier"] = check_tier_declaration(config, value, paths)
                        output["tier_paths_checked"] = sorted(paths)
                    if args.type in {"critic-review", "specialist-review"}:
                        from .review_policy import lineage_errors
                        errors = lineage_errors(value["findings"], [])
                        if errors:
                            raise ValidationError("; ".join(errors))
                    if args.type in {"finding-disposition", "review-cap-disposition", "tier-reassignment", "owner-closure"}:
                        from .authorization import verify_owner_record
                        config = load(root / ".agentic/PROJECT_CONFIG.yaml")
                        head = value.get("head_sha") or args.head or "-"
                        output["owner_record"] = verify_owner_record(value, args.type, config, contracts, now_text(), head_sha=head,
                                                                     binding=value["binding"])
                        from .shared_owner_policy import _refuse_hidden_opt_out
                        _refuse_hidden_opt_out(config, root)
                        output["producer_run_verified"] = False
                        output["binding_cross_checked"] = False
                elif args.command == "validate-closeout":
                    from .closeout import render_markdown, validate_closeout
                    record = load(args.record)
                    output = validate_closeout(record, args.repository or root, contracts)
                    if args.render:
                        output["markdown"] = render_markdown(record)
                elif args.command == "cap-plan":
                    from .review_policy import cap_disposition_plan
                    config = load(args.config or root / ".agentic/PROJECT_CONFIG.yaml")
                    config, assignment = _load_cli_intake_assignment(
                        config, args.assignment_state, args.ticket
                    )
                    disposition = load(args.disposition)
                    review_verdict = load(args.review_verdict)
                    bundle, trusted_binding = _load_cli_disposition_context(
                        config, workflow, contracts, args.bundle,
                        args.ticket, args.head,
                    )
                    from .authorization import verify_owner_record
                    verify_owner_record(disposition, "review-cap-disposition", config, contracts, now_text(), head_sha=args.head,
                                        binding=trusted_binding)
                    from .shared_owner_policy import _refuse_hidden_opt_out
                    _refuse_hidden_opt_out(config, root)
                    from .gates import verify_disposition_review_binding
                    from .policy import policy_hash
                    output_binding = verify_disposition_review_binding(
                        disposition, "review-cap-disposition",
                        review_verdict, contracts, args.head,
                        expected_binding=trusted_binding, config=config,
                        assignment_record=assignment,
                        expected_policy_hash=policy_hash(config, workflow),
                        expected_ticket_key=args.ticket,
                        candidate=bundle["candidate"],
                    )
                    if (disposition.get("cycles") != args.cycles
                            or disposition.get("cap_extensions") != args.extensions):
                        raise ValidationError(
                            "Runtime cycles/extensions do not match the signed disposition counters"
                        )
                    findings = [f for f in load(args.findings) if f["status"] != "RESOLVED" and f["severity"] in set(config["critic"]["blocking_severities"])]
                    output = cap_disposition_plan(
                        config, disposition, args.cycles, args.extensions, findings,
                        risk_tier=assignment["tier"], assignment_record=assignment,
                        accepted_policy_root=root,
                    )
                    output["review_verdict_binding"] = output_binding
                    output["execution_authority"] = False
                elif args.command == "evaluate":
                    config = load(args.config or root / ".agentic/PROJECT_CONFIG.yaml")
                    bundle = load(args.bundle)
                    contracts.validate("evidence-bundle", bundle)
                    config, _assignment = _load_cli_intake_assignment(
                        config, args.assignment_state, bundle["contract"]["ticket"]
                    )
                    posting_collector_registry = {}
                    posting_collector_reason = None
                    if args.posting_collector_host_config is not None:
                        from .posting_collector import (
                            PostingCollectorMismatch, registry_from_host_config,
                        )
                        try:
                            posting_collector_registry = registry_from_host_config(
                                root, args.posting_collector_host_config, bundle, digest
                            )
                        except PostingCollectorMismatch as exc:
                            # A provider mismatch is gate evidence, not permission
                            # to abort past the fail-closed NOT_READY conclusion.
                            posting_collector_reason = str(exc)
                    gate = evaluate(
                        config, workflow, bundle, contracts, args.now or now_text(),
                        posting_collector_registry=posting_collector_registry,
                        repository=root,
                        standards_context=final_gate_standards_context(config, root),
                    )
                    if posting_collector_reason is not None:
                        gate["residual_risks"].append(
                            "Posting collector: " + posting_collector_reason
                        )
                    output = make_request(gate, contracts, args.now or now_text()) if args.request else gate
                elif args.command == "verify-authorization":
                    config = load(args.config)
                    validate_config(config, workflow, contracts)
                    output = verify_record(load(args.record), load(args.request), load(args.gate), config, contracts, args.now or now_text())
                    from .shared_owner_policy import _refuse_hidden_opt_out
                    _refuse_hidden_opt_out(config, root)
                else:
                    raise ValidationError("Unsupported command")
        if diagnostic_warnings:
            warnings = output.setdefault('warnings', [])
            warnings.extend(item for item in diagnostic_warnings if item not in warnings)
        output = with_jira_owner_warnings(output, visibility)
        emit_json(output)
        return 0
    except (ValidationError, OSError, ValueError, KeyError) as exc:
        if isinstance(exc, OSError):
            from .activation import access_diagnostic
            filename = getattr(exc, "filename", None)
            safe_name = Path(filename).name if isinstance(filename, (str, bytes)) and filename else "project path"
            output = {"status": "ACCESS_UNAVAILABLE", "reason": "Access unavailable for " + str(safe_name),
                      "diagnostic": access_diagnostic(exc, ".agentic project paths (" + str(safe_name) + ")"),
                      "execution_authority": False}
        else:
            output = {"status": "REJECTED", "reason": render_bounded_diagnostic(
                str(exc), code="DIAGNOSTIC_INVALID"), "execution_authority": False}
        if diagnostic_warnings:
            output['warnings'] = diagnostic_warnings
        output = with_jira_owner_warnings(output, visibility)
        emit_json(output, stream=sys.stderr)
        return 2
