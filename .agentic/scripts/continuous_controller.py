#!/usr/bin/env python3
"""Run the durable AWF continuous controller and its production lifecycle adapters."""

from pathlib import Path
import sys
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
import argparse
from copy import deepcopy
from contextlib import contextmanager
import json
import types
from agentic import ValidationError
from agentic.canonical import canonical, fingerprint, load, sha256
from agentic.contracts import Contracts
from agentic.integration_queue import provider_observation_receipt_sha256
from agentic.safeio import Tree
from agentic.continuous_controller import ContinuousControllerStore, production_controller_cycle, production_jira_lifecycle, production_merge_observed, production_batch_operation, production_batch_closeout, batch_operation_request
from agentic.owner_publication import OwnerPublicationStore, prepare_owner_publication, resume_owner_publication

def _load_reviewed_adapters(path, expected_sha256, config_path):
	if path is None or expected_sha256 is None:
		raise ValidationError('Production commands require a reviewed adapter module and SHA-256 pin')
	if not path.is_absolute():
		raise ValidationError('Reviewed adapter path must be absolute')
	with Tree(path.parent) as tree:
		raw = tree.read(path.name, maximum=1024 * 1024)
	if sha256(raw) != expected_sha256:
		raise ValidationError('Reviewed adapter bytes differ from the configured SHA-256 pin')
	try:
		source = raw.decode('utf-8')
	except UnicodeDecodeError as exc:
		raise ValidationError('Reviewed adapter must be UTF-8 Python source') from exc
	module = types.ModuleType('_awf_reviewed_controller_adapter')
	module.__file__ = str(path)
	exec(compile(source, str(path), 'exec'), module.__dict__)
	factory = getattr(module, 'build_adapters', None)
	if not callable(factory):
		raise ValidationError('Reviewed adapter must expose build_adapters(config)')
	config = load(config_path) if config_path is not None else {}
	adapters = factory(config)
	if not isinstance(adapters, dict) or not all((isinstance(name, str) for name in adapters)):
		raise ValidationError('Reviewed adapter factory must return a named adapter mapping')
	return adapters

def _require_adapters(adapters, names):
	missing = sorted((name for name in names if not callable(adapters.get(name))))
	if missing:
		raise ValidationError('Reviewed adapter is missing callable operations: ' + ', '.join(missing))
	return {name: adapters[name] for name in names}

def _batch_operation_request(value):
	return batch_operation_request(value)


def _batch_closeout_inputs(adapters, adapter_sha256, config):
	"""Construct runtime registrations from reviewed code, never request files."""
	calls = _require_adapters(adapters, {'batch_coordinator', 'observe_batch_merge',
		'observe_issue_identity', 'observe_issue_policy', 'observe_provider_identity', 'read_current_status',
		'write_transition', 'read_transition'})
	if callable(adapters.get('observe_jira_operation_identity')):
		calls['observe_jira_operation_identity'] = adapters['observe_jira_operation_identity']
	github = config['github']
	provider = {key: github[key] for key in ('host', 'repository', 'repository_id')}
	provider['host'] = provider['host'].rstrip('/')
	repository = {key: github[key] for key in ('repository', 'repository_id')}
	producer = 'awf-controller-batch-merge'
	registry = _adapter_observer_registration(producer, 'BATCH_MERGE', calls.pop('observe_batch_merge'),
		adapter_sha256, provider_identity=provider, repository_identity=repository)
	return {'coordinator': calls.pop('batch_coordinator'), 'merge_observer_id': producer,
		'merge_observer_registry': registry, **calls}


def _jira_progress_request(path):
	value = load(path)
	allowed = {'jira_enabled', 'merged_ticket', 'scope', 'observed_at', 'jira_binding', 'include_epics', 'max_pages', 'max_items', 'max_bytes', 'max_seconds', 'count_gate'}
	required = {'jira_enabled', 'merged_ticket', 'scope', 'observed_at', 'jira_binding', 'count_gate'}
	if not isinstance(value, dict) or not required <= set(value) <= allowed:
		raise ValidationError('Post-merge Jira request has missing or unknown fields')
	return value

def _adapter_observer_registration(producer_id, operation, adapter, adapter_sha256, *, provider_identity=None, repository_identity=None):
	receipts = {}
	registration = {'producer_kind': 'integration_observer', 'implementation_sha256': adapter_sha256, 'release_sha256': adapter_sha256, 'capabilities': [operation], 'provider_identity': deepcopy(provider_identity), 'repository_identity': deepcopy(repository_identity), 'receipt_namespace': 'awf-integration-observer-v1', 'observer': None, 'receipts': receipts}

	def observer(request):
		adapter_request = deepcopy(request)
		before = canonical(adapter_request)
		response = adapter(adapter_request)
		if canonical(adapter_request) != before:
			raise ValidationError('Reviewed closeout observer mutated its request')
		if not isinstance(response, dict) or set(response) != {'observed_at', 'result'} or (not isinstance(response['observed_at'], str)):
			raise ValidationError('Reviewed closeout observer returned a non-closed observation')
		request_sha256 = fingerprint('integration_provider_request', request)
		material = {'producer_id': producer_id, 'observed_at': response['observed_at'], 'request_sha256': request_sha256, 'result': response['result']}
		observation = {'status': 'OBSERVED', 'producer_id': producer_id, 'observation_id': fingerprint('integration_provider_observation', material), 'observed_at': response['observed_at'], 'request_sha256': request_sha256, 'result': deepcopy(response['result'])}
		receipts[observation['observation_id']] = provider_observation_receipt_sha256(registration, request, observation)
		return observation
	registration['observer'] = observer
	return {producer_id: registration}

def _count_gate_inputs(value, *, config, repository, contracts, adapters, adapter_sha256, observed_at, store=None):
	if not isinstance(value, dict) or set(value) != {'closeout_record'}:
		raise ValidationError('Production merge observation requires validated closeout gate inputs')
	closeout_record = value['closeout_record']
	if not isinstance(closeout_record, dict):
		raise ValidationError('Production closeout record must be an object')
	repository = Path(repository)
	if not repository.is_absolute():
		raise ValidationError('Production closeout repository must be absolute')
	try:
		repository = repository.resolve(strict=True)
	except OSError as exc:
		raise ValidationError('Production closeout repository is unavailable') from exc
	github = config.get('github') if isinstance(config, dict) else None
	jira = config.get('jira') if isinstance(config, dict) else None
	if not isinstance(github, dict) or not isinstance(jira, dict):
		raise ValidationError('Production closeout needs accepted GitHub and Jira configuration')
	repository_identity = {'repository': github.get('repository'), 'repository_id': github.get('repository_id')}
	github_identity = {'host': str(github.get('host', '')).rstrip('/'), **repository_identity}
	closeout_producer = closeout_record.get('producer_id')
	project_config_producer = 'awf-controller-accepted-project-config'
	project_registry = _adapter_observer_registration(project_config_producer, 'ACCEPTED_PROJECT_CONFIG', adapters['observe_accepted_project_config'], adapter_sha256)
	closeout_registry = _adapter_observer_registration(closeout_producer, 'CLOSEOUT_RECORD', adapters['observe_closeout_record'], adapter_sha256, provider_identity=github_identity, repository_identity=repository_identity)
	jira_selector = None
	jira_registry = {}
	owner_closure_context = {}
	if jira.get('enabled') is True:
		jira_producer = jira.get('controller_actor_id')
		jira_identity = {'cloud_id': jira.get('cloud_id'), 'site': jira.get('site'), 'project_id': jira.get('provider_project_id'), 'project_key': jira.get('project_key'), 'controller_actor_id': jira_producer}
		def jira_observer(request):
			from agentic.continuous_controller import adopted_jira_reconciliation, retained_jira_owner_closure
			owner = retained_jira_owner_closure(store, config, request)
			if owner is not None:
				from agentic.jira_owner_policy import retained_scope
				with retained_scope(store, config, owner):
					return adapters['observe_jira_reconciliation'](request, retained_owner_closure=owner)
			retained = adopted_jira_reconciliation(store, config, request) if store is not None else None
			if retained is not None:
				return adapters['observe_jira_reconciliation'](request, retained_success=retained)
			return adapters['observe_jira_reconciliation'](request)
		jira_registry = _adapter_observer_registration(jira_producer, 'JIRA_RECONCILIATION', jira_observer, adapter_sha256, provider_identity=jira_identity)
		jira_selector = {'producer_id': jira_producer}
		@contextmanager
		def owner_closure_scope(observed):
			# The authenticated observer runs on another thread. Reacquire the
			# issue lock and protected retained evidence on the validating thread;
			# provider bytes cannot create or carry this process-local authority.
			from agentic.jira_owner_policy import FIELD, retained_scope, require_current_issue_policy
			if FIELD not in observed.get('owner_closure', {}):
				yield
				return
			from agentic.continuous_controller import _observe_jira_write_policy
			with retained_scope(store, config, observed):
				policy = _observe_jira_write_policy(config, observed['owner_closure']['issue_id'],
					adapters.get('observe_issue_policy'), observed_at, store=store)
				require_current_issue_policy(policy)
				yield
		owner_closure_context['jira_owner_closure_scope'] = owner_closure_scope
	return {'closeout_record': deepcopy(closeout_record), 'repository': repository, 'project_config': config, 'contracts': contracts, 'project_config_selector': {'producer_id': project_config_producer}, 'project_config_observer_registry': project_registry, 'closeout_selector': {'producer_id': closeout_producer}, 'closeout_observer_registry': closeout_registry, 'jira_reconciliation_selector': jira_selector, 'jira_observer_registry': jira_registry, 'now': observed_at, **owner_closure_context}

def main(argv=None, default_root=ROOT):
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('--state', type=Path, required=True)
	parser.add_argument('--budget-ledger', type=Path, help='canonical protected routing ledger shared with review hosts')
	parser.add_argument('--stream', action='append', dest='streams')
	parser.add_argument('--worktree-root', type=Path, action='append', required=True)
	parser.add_argument('--cadence-seconds', type=int)
	parser.add_argument('--disable-periodic-status', action='store_true', help='disable scheduled status digests while keeping change digests enabled')
	parser.add_argument('--migrate-status-cadence', action='store_true', help="explicitly replace the protected state database's saved cadence with the configured value")
	parser.add_argument('--project-config', type=Path)
	parser.add_argument('--adapter-module', type=Path)
	parser.add_argument('--adapter-sha256')
	parser.add_argument('--adapter-config', type=Path)
	sub = parser.add_subparsers(dest='command', required=True)
	adopt = sub.add_parser('jira-identity-adopt', help='Explicitly acknowledge legacy Jira history identity; stop all controller writers first')
	adopt.add_argument('--expected-project-id', required=True)
	adopt.add_argument('--expected-repository-id', required=True, type=int)
	adopt.add_argument('--operator', required=True)
	adopt.add_argument('--now', required=True)
	resolve = sub.add_parser('jira-operation-resolve', help='Operator abandons one stopped operation without claiming success; stop controller writers first')
	resolve.add_argument('--issue', required=True)
	resolve.add_argument('--operation-id', required=True)
	resolve.add_argument('--expected-intent-sha256', required=True)
	resolve.add_argument('--expected-project-id', required=True)
	resolve.add_argument('--expected-repository-id', required=True, type=int)
	resolve.add_argument('--operator', required=True)
	resolve.add_argument('--now', required=True)
	resolve.add_argument('--disposition', required=True, choices=['ABANDON_NO_REPLAY'])
	resolve.add_argument('--reason', required=True)
	resolve.add_argument('--provenance', required=True)
	planning_state = sub.add_parser('planning-state', help='Repair primary planning state; stop all cycles using this database first')
	prune = planning_state.add_subparsers(dest='planning_command', required=True).add_parser('prune')
	prune.add_argument('--forget-source', action='append', default=[], help='explicitly forget a retained non-pending source after provider-owner confirmation')
	cycle = sub.add_parser('cycle', help='Run inventory, dispatch and status delivery through reviewed adapters')
	cycle.add_argument('--inventory-binding', type=Path, required=True)
	cycle.add_argument('--repository-root', type=Path, required=True)
	cycle.add_argument('--repository-head-sha', required=True)
	cycle.add_argument('--repository-tree-sha', required=True)
	cycle.add_argument('--now', required=True)
	cycle.add_argument('--host-capacity', type=int, help='optional consistency check against authenticated host capacity')
	cycle.add_argument('--cycle-id', help='immutable controller cycle bound by overlap approvals')
	cycle.add_argument('--overlap-allowances', type=Path, help='JSON list of exact provider-comment allowance requests')
	cycle.add_argument('--replan-request', type=Path, help='JSON object containing the GitHub comment_id locator for an immutable trusted-owner AWF-ROUND-REPLAN event')
	# Keep legacy help/error output byte-identical on the dormant path. The
	# explicit new command is documented in the reporting operator contract.
	if 'ticket-create' in (sys.argv[1:] if argv is None else argv):
		create = sub.add_parser('ticket-create', help='Explicit controller ticket creation with optional usage forecast')
		create.add_argument('--request', type=Path, required=True)
		create.add_argument('--repository-root', type=Path, required=True)
	jira = sub.add_parser('jira-lifecycle', help='Read, optionally write once, and read back Jira lifecycle state')
	jira.add_argument('--contract', type=Path, required=True)
	jira.add_argument('--event', required=True)
	jira.add_argument('--facts', type=Path, required=True)
	jira.add_argument('--binding', type=Path, required=True)
	jira.add_argument('--issue-type', default='LEAF')
	jira.add_argument('--lifecycle-state')
	jira.add_argument('--producer-id', required=True)
	jira.add_argument('--run-id', required=True)
	jira.add_argument('--now', required=True)
	jira.add_argument('--evidence', action='append', default=[])
	jira.add_argument('--transition-id', required=True)
	jira.add_argument('--merge-result-id')
	merge = sub.add_parser('merge-observed', help='Validate merge and prior journaled Jira reconciliation, then count a fresh scope snapshot')
	merge.add_argument('--lifecycle-state', required=True)
	merge.add_argument('--lifecycle-facts', type=Path, required=True)
	merge.add_argument('--jira-progress', type=Path, required=True)
	merge.add_argument('--repository-root', type=Path, required=True)
	owner_prepare = sub.add_parser('owner-publication-prepare', help='Retain completed streams and emit one owner push command')
	owner_prepare.add_argument('--request', type=Path, required=True)
	owner_prepare.add_argument('--now', required=True)
	owner_resume = sub.add_parser('owner-publication-resume', help='Observe owner-pushed heads and resume draft PR creation')
	owner_resume.add_argument('--batch', required=True)
	owner_resume.add_argument('--now', required=True)
	owner_status = sub.add_parser('owner-publication-status', help='Read the retained handoff without a provider call')
	owner_status.add_argument('--batch', required=True)
	for command in ('batch-operation', 'batch-closeout'):
		batch = sub.add_parser(command, help='Use the reviewed retained W1 coordinator')
		batch.add_argument('--request', type=Path, required=True)
		batch.add_argument('--now', required=True)
	sub.add_parser('snapshot')
	args = parser.parse_args(argv)
	if args.command == 'planning-state':
		from agentic.continuous_controller import prune_production_planning_state
		output = prune_production_planning_state(args.state, worktree_roots=args.worktree_root, forget_sources=args.forget_source)
		print(json.dumps(output, indent=2))
		return 0
	if not args.streams and not args.command.startswith('owner-publication-'):
		parser.error('--stream is required for this command; supply each configured stream (for example --stream A)')
	config_path = args.project_config or default_root / '.agentic/PROJECT_CONFIG.yaml'
	config = load(config_path)
	if args.command == 'ticket-create':
		if args.repository_root.resolve() != default_root.resolve():
			raise ValidationError('Controller policy must use the controller own checkout, not a worker worktree')
		adapters = _load_reviewed_adapters(args.adapter_module, args.adapter_sha256, args.adapter_config)
		calls = _require_adapters(adapters, {'create_ticket', 'configure_usage'})
		from agentic.operating import read_operating
		operating = read_operating(default_root, config)
		from agentic.protected_settings import require_budget_policy
		require_budget_policy(operating)
		calls['configure_usage'](operating.config, repository_root=default_root, worktree_roots=args.worktree_root)
		output = calls['create_ticket'](load(args.request))
		print(json.dumps(output, indent=2))
		return 0
	configured_cadence = config.get('controller', {}).get('status_cadence_seconds', 600)
	cadence_seconds = args.cadence_seconds if args.cadence_seconds is not None else configured_cadence
	if not isinstance(cadence_seconds, int) or isinstance(cadence_seconds, bool) or cadence_seconds < 1:
		parser.error('controller.status_cadence_seconds must be a positive integer')
	if args.command.startswith('owner-publication-'):
		store = OwnerPublicationStore(args.state, worktree_roots=args.worktree_root)
	else:
		roots, owner_policy_options = args.worktree_root, {}
		jira_policy = config.get('jira')
		if isinstance(jira_policy, dict) and jira_policy.get('shared_owner_controller_actor_id') is not None:
			# The controller's own checkout is host context, never an adapter or
			# owner-record path. Include it in protected state containment too.
			roots = (*roots, default_root)
			owner_policy_options['accepted_policy_root'] = default_root
		store = ContinuousControllerStore(args.state, args.streams, cadence_seconds, worktree_roots=roots, periodic_status_enabled=not args.disable_periodic_status, migrate_cadence=args.migrate_status_cadence, **owner_policy_options)
	adapters = None
	if args.command in {'cycle', 'jira-lifecycle', 'merge-observed', 'owner-publication-prepare', 'owner-publication-resume', 'batch-operation', 'batch-closeout'}:
		adapters = _load_reviewed_adapters(args.adapter_module, args.adapter_sha256, args.adapter_config)
	if args.command == 'jira-identity-adopt':
		from agentic.continuous_controller import adopt_legacy_jira_identity
		output = adopt_legacy_jira_identity(store, config, expected_project_id=args.expected_project_id,
			expected_repository_id=args.expected_repository_id, operator=args.operator, now=args.now)
	elif args.command == 'jira-operation-resolve':
		from agentic.continuous_controller import resolve_jira_operation
		output = resolve_jira_operation(store, config, issue=args.issue, operation_id=args.operation_id,
			expected_intent_sha256=args.expected_intent_sha256, expected_project_id=args.expected_project_id,
			expected_repository_id=args.expected_repository_id, operator=args.operator, now=args.now,
			disposition=args.disposition, reason=args.reason, provenance=args.provenance)
	elif args.command == 'batch-operation':
		request = _batch_operation_request(load(args.request))
		calls = _require_adapters(adapters, {'batch_coordinator'})
		output = production_batch_operation(config=config, request=request, coordinator=calls['batch_coordinator'])
	elif args.command == 'batch-closeout':
		request = _batch_operation_request(load(args.request))
		calls = _batch_closeout_inputs(adapters, args.adapter_sha256, config)
		output = production_batch_closeout(store, config=config, request=request, now=args.now, **calls)
	elif args.command == 'owner-publication-prepare':
		calls = _require_adapters(adapters, {'authorize_owner_publication'})
		output = prepare_owner_publication(store, config, load(args.request), now=args.now, **calls)
	elif args.command == 'owner-publication-resume':
		calls = _require_adapters(adapters, {'observe_identity', 'observe_remote_heads', 'create_draft_pr', 'observe_draft_pr'})
		output = resume_owner_publication(store, args.batch, config, now=args.now, **calls)
	elif args.command == 'owner-publication-status':
		output = store.snapshot(args.batch, config)
	elif args.command == 'cycle':
		names = {'observe_inventory', 'observe_reservations', 'dispatch_ticket', 'observe_dispatch', 'deliver_status', 'observe_publication', 'observe_host_resources', 'verify_host_observation', 'observe_planning_backlog', 'verify_planning_backlog', 'observe_planning_events', 'verify_planning_events', 'verify_planning_owner'}
		overlap_requests = None
		if args.overlap_allowances is not None:
			overlap_requests = load(args.overlap_allowances)
			names.add('observe_overlap_allowance')
		if args.replan_request is not None:
			names.add('observe_replan_trigger')
		calls = _require_adapters(adapters, names)
		for name in ('observe_overlap_conflict', 'observe_overlap_sync_inventory', 'sync_writer', 'reconcile_overlap_sync', 'observe_dispatch_quiescence', 'observe_owner_ready', 'observe_review_candidate', 'deliver_review_batch', 'observe_review_delivery'):
			if callable(adapters.get(name)):
				calls[name] = adapters[name]
		for name in ('controller_clock', 'configure_usage', 'configure_reporting', 'observe_reporting_sources', 'verify_reporting_sources', 'verify_reporting_link'):
			if callable(adapters.get(name)):
				calls[name] = adapters[name]
		# Reviewed code registers the reporting port; configuration cannot supply
		# executable providers. An empty mapping keeps channel delivery OFF.
		providers = adapters.get('reporting_providers', {})
		if not isinstance(providers, dict) or not set(providers) <= {'teams', 'slack'}:
			raise ValidationError('Reviewed reporting providers must be a platform mapping')
		calls['reporting_providers'] = providers
		from agentic.operating import read_operating
		from agentic.protected_settings import refresh_default_policy, require_budget_policy
		if args.repository_root.resolve() != default_root.resolve():
			raise ValidationError('Controller policy must use the controller own checkout, not a worker worktree')
		adapter_jira = (load(args.adapter_config) if args.adapter_config is not None else {}).get('jira', {})
		policy_fetch = refresh_default_policy(default_root,
			credential_envs=(adapter_jira.get('token_env'), adapter_jira.get('email_env')))
		operating = read_operating(default_root, config)
		require_budget_policy(operating, refresh=policy_fetch)
		from agentic.store import Store
		planning_store = Store(args.state.with_suffix('.planning.sqlite3'), config['project']['id'], worktree_roots=args.worktree_root)
		provider = {'provider_id': 'reviewed-controller', 'implementation_sha256': args.adapter_sha256, 'verifier_implementation_sha256': args.adapter_sha256}
		# Both this CLI and workflow.py controller use the library's planning and
		# fresh launch checks. Critics can proceed while development is blocked.
		from agentic.baseline_review import BaselineGate
		calls['baseline_gate'] = BaselineGate(default_root, args.state.with_suffix('.baseline.json'),
			verify_owner_source=getattr(calls['dispatch_ticket'], 'verify_baseline_owner_source', None))
		output = production_controller_cycle(store, budget_ledger_path=args.budget_ledger, planning_state_store=planning_store, planning_config=config, planning_operating_snapshot=operating, planning_provider=provider, planning_resource_producer_sha256=args.adapter_sha256, project_config_sha256=fingerprint('accepted-project-config', config), operating_config_sha256=operating.operating_hash, controller_config=config['controller'], now=args.now, host_capacity=args.host_capacity, inventory_binding=load(args.inventory_binding), repository_root=args.repository_root, repository_head_sha=args.repository_head_sha, repository_tree_sha=args.repository_tree_sha, publication_config=config, cycle_id=args.cycle_id or fingerprint('controller-planning-cycle', {'binding': load(args.inventory_binding), 'head': args.repository_head_sha, 'now': args.now}), overlap_allowance_requests=overlap_requests, replan_request=load(args.replan_request) if args.replan_request is not None else None, **calls)
		output['protected_policy_fetch'] = policy_fetch
	elif args.command == 'jira-lifecycle':
		calls = _require_adapters(adapters, {'observe_provider_identity', 'observe_issue_identity', 'observe_issue_policy', 'read_current_status', 'write_transition', 'read_transition'})
		if callable(adapters.get('observe_jira_operation_identity')):
			calls['observe_jira_operation_identity'] = adapters['observe_jira_operation_identity']
		if callable(adapters.get('read_assignment')):
			calls['read_assignment'] = adapters['read_assignment']
		output = production_jira_lifecycle(store, config=config, contract=load(args.contract), event=args.event, facts=load(args.facts), binding=load(args.binding), issue_type=args.issue_type, state=args.lifecycle_state, producer_id=args.producer_id, run_id=args.run_id, now=args.now, evidence=args.evidence, transition_id=args.transition_id, merge_result_id=args.merge_result_id, **calls)
	elif args.command == 'merge-observed':
		names = {'fetch_scope_page'}
		if config.get('jira', {}).get('enabled') is True:
			names.update({'observe_provider_identity', 'observe_issue_identity', 'observe_issue_policy', 'read_current_status'})
		calls = _require_adapters(adapters, names)
		progress = _jira_progress_request(args.jira_progress)
		gate_names = {'observe_accepted_project_config', 'observe_closeout_record'}
		if config.get('jira', {}).get('enabled') is True:
			gate_names.add('observe_jira_reconciliation')
		gate_adapters = _require_adapters(adapters, gate_names)
		count_gate = _count_gate_inputs(progress['count_gate'], config=config, repository=args.repository_root, contracts=Contracts(default_root / '.agentic/schemas'), adapters=gate_adapters, adapter_sha256=args.adapter_sha256, observed_at=progress['observed_at'], store=store)
		if progress['jira_enabled'] is not config['jira']['enabled']:
			raise ValidationError('Post-merge Jira enablement differs from reviewed configuration')
		output = production_merge_observed(lifecycle_state=args.lifecycle_state, lifecycle_facts=load(args.lifecycle_facts), jira_progress={**progress, 'store': store, 'config': config, 'count_gate': count_gate, **calls})
	else:
		output = {'streams': store.snapshot(), 'baseline_review': store.baseline_status(), 'execution_authority': False}
	print(json.dumps(output, indent=2))
	return 0
if __name__ == '__main__':
	try:
		raise SystemExit(main())
	except ValidationError as exc:
		print(json.dumps({'status': 'REJECTED', 'reason': str(exc),
		                  'execution_authority': False}), file=sys.stderr)
		raise SystemExit(2)
