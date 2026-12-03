#!/usr/bin/env python3
"""Run the automatic host review loop for one explicitly enrolled PR."""
from pathlib import Path
import sys
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT / '.agentic/lib'))
from agentic.child_process import scrub_process_env, render_bounded_diagnostic
scrub_process_env()

import argparse
import json
from agentic.installer import verify_installed
from agentic.safeio import read_bounded_json
from agentic.review_loop import (LoopStore, complete_first_draft,
    confirm_first_draft_publication, enroll, pause, record_first_draft_publication,
    record_first_draft_publication_plan, require_first_draft_config_binding,
    resume, resume_first_draft, tick, require)
from agentic.coding_standards_host import require_current_admission
from agentic.review_first_draft import (publish_codex_tested_tree,
    publish_tested_tree, render_first_draft_body, republish_prepared_tree,
    run_first_draft, canonical_first_draft_title,
    validate_first_draft_body_inputs)
from agentic.review_qualification import collect_qualification
from agentic.providers.github_review_host import HostDriver, load_config
from agentic.interaction import loop_next_step, next_step, render_markdown, rejected_next_step

DISPOSITION_INPUT_MAXIMUM = 65_536


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--format',choices=['json','markdown'],default='json')
    sub = parser.add_subparsers(dest='command',required=True)
    for name in ['check','enroll','tick','status']:
        sub.add_parser(name)
    p = sub.add_parser('qualify')
    p.add_argument('--confirm-disposable-pr', action='store_true', required=True,
                   help='Confirm the configured open PR exists only for live host qualification')
    p = sub.add_parser('pause')
    p.add_argument('--reason',required=True)
    p = sub.add_parser('resume')
    p.add_argument('--reconciled-run',required=True,help='Exact retained inflight UUID, or none; first inspect and stop any orphan processes and reconcile Git')
    p.add_argument('--disposition',type=Path,help='Owner cap disposition JSON (decision, disposition_id, owner, open_finding_ids, successor_ticket); required after REVIEW_CAP_REACHED')
    p = sub.add_parser('first-draft')
    p.add_argument('--title', required=True)
    args = parser.parse_args(argv)
    store = None
    try:
        digest = verify_installed(ROOT)
        config = load_config(args.config, ROOT,
                             require_qualification=args.command != 'qualify')
        if args.command == 'first-draft':
            args.title = canonical_first_draft_title(args.title)
        require(config['runtime_manifest_sha256'] == digest, 'Runtime is not the enrolled approved release')
        driver = HostDriver.from_project(config,ROOT)
        if args.command != 'qualify':
            require_current_admission(None, driver, effect=lambda: driver.register_provenance_runtime())
        store = LoopStore(config['state_dir'])
        if args.command == 'qualify':
            value = collect_qualification(
                config, driver, store,
                confirm_disposable_pr=args.confirm_disposable_pr)
            value['next_step'] = next_step(
                'Inspect the retained probes. Only after PASS, pin evidence_sha256 '
                'and set all four qualification flags true; this command never edits configuration.')
        elif args.command == 'check':
            candidate = require_current_admission(None, driver, effect=lambda: driver.snapshot())
            require_current_admission(None, driver, effect=lambda: driver.preflight(candidate))
            value = {'status':'PREFLIGHT_PASSED','candidate':candidate,'live_model_tested':False,'scheduler_tested':False,
                'next_step':next_step('Complete any outstanding host qualification, then enroll the owned PR and schedule bounded ticks within the existing authorized scope.')}
        elif args.command == 'enroll':
            candidate = require_current_admission(None, driver, effect=lambda: driver.snapshot())
            require_current_admission(None, driver, effect=lambda: driver.preflight(candidate))
            value = enroll(store,config,candidate)
        elif args.command == 'tick':
            value = tick(store,config,driver)
        elif args.command == 'status':
            first_key = f"{config['repository_id']}:0"
            reserved = store.db.execute('SELECT 1 FROM prs WHERE key=?', (first_key,)).fetchone()
            value = store.get(first_key if reserved else config['key'])
        elif args.command == 'first-draft':
            require(config.get('first_draft') is True and config['pr'] == 0,
                    'first-draft requires an unbound first-draft host configuration')
            tier = config.get('risk_tier')
            require(tier in {1, 2, 3, 'Tier 1', 'Tier 2', 'Tier 3'}, 'A reviewed first-draft risk tier is required')
            contract = require_current_admission(None, driver, effect=lambda: driver.verified_contract_text())
            validate_first_draft_body_inputs(
                contract, risk_tier=tier,
                worker_model=config['models']['worker'],
                reasoning_effort=(config.get('reasoning_effort') or {}).get(
                    'worker', 'default'),
                branch=config['head_branch'])
            reserved = store.db.execute('SELECT 1 FROM prs WHERE key=?',
                                        (f"{config['repository_id']}:0",)).fetchone()
            prior = None
            writer_reservation_id = None
            writer_codex_run_id = None
            if reserved:
                reserved_state = store.get(f"{config['repository_id']}:0")
                require_first_draft_config_binding(
                    reserved_state, config, allow_bound_pr=config['pr'] > 0)
                git_controls = reserved_state.get('first_draft_git_controls')
                require(isinstance(git_controls, dict),
                        'Reserved first draft has no durable Git-control baseline')
                inflight = reserved_state.get('inflight')
                if isinstance(inflight, dict) and reserved_state.get('first_draft_worker_receipt') is not None:
                    require_current_admission((getattr(driver, 'standards_evidence', None), inflight['id'], 'worker'))
                require_current_admission(None, driver, effect=lambda: driver.require_first_draft_git_controls(git_controls))
                prior = reserved_state.get('first_draft_publication')
                prior_receipt = reserved_state.get('first_draft_worker_receipt')
                prior_plan = reserved_state.get('first_draft_publication_plan')
                inflight = reserved_state.get('inflight')
                if isinstance(inflight, dict):
                    writer_reservation_id = inflight.get('id')
                    if prior_receipt is not None:
                        writer_codex_run_id = require_current_admission(None, driver, effect=lambda: driver.codex_run_id(writer_reservation_id))
            else:
                git_controls = require_current_admission(None, driver, effect=lambda: driver.first_draft_git_controls())
                prior_receipt = None
                prior_plan = None
            provider_base = require_current_admission(None, driver, effect=lambda: driver.provider_base())
            require(prior is None or prior.get('base') == provider_base,
                    'Provider base moved after the recorded first-draft publication')
            local_base = require_current_admission(None, driver, effect=lambda: driver.git(driver.worker, 'rev-parse', config['base_branch']))
            require(local_base == provider_base, 'Worker checkout base does not match the provider base snapshot')
            if prior is None and prior_receipt is None:
                require_current_admission(None, driver, effect=lambda: driver.require_clean_first_draft_checkout())
                require(require_current_admission(None, driver, effect=lambda: driver.git(driver.worker, 'symbolic-ref', '--short', 'HEAD'))
                        == config['head_branch'],
                        'First-draft worker checkout is not on the configured head branch')
                require(require_current_admission(None, driver, effect=lambda: driver.git(driver.worker, 'rev-parse', 'HEAD')) == provider_base,
                        'First-draft worker HEAD does not equal the provider base')
            require_current_admission(None, driver, effect=lambda: driver.bind_reviewed_policy({'base': provider_base}))
            standards_evidence = getattr(driver, 'standards_evidence', lambda *_: {})
            def worker(run_id=None):
                nonlocal writer_reservation_id, writer_codex_run_id
                writer_reservation_id = run_id
                receipt = require_current_admission(None, driver, effect=lambda: driver.first_draft_worker(
                    run_id=run_id, expected_git_controls=git_controls))
                writer_codex_run_id = require_current_admission(None, driver, effect=lambda: driver.codex_run_id(run_id))
                return receipt
            def git_guard():
                require_current_admission(None, driver, effect=lambda: driver.require_first_draft_git_controls(git_controls))
            def provenance_check(base, head):
                require(writer_reservation_id is not None,
                        'First-draft provenance has no reserved controller run id')
                require_current_admission(None, driver, effect=lambda: driver.register_commit_run_log(writer_reservation_id, head))
                return require_current_admission(None, driver, effect=lambda: driver.validate_local_provenance(
                    base, head,
                    observation=require_current_admission(None, driver, effect=lambda: driver.collect_default_branch_observation())))
            class GitAdapter:
                admission_driver = driver
                def run(self, *git_args):
                    return require_current_admission(None, driver, effect=lambda: driver.git(driver.worker, *git_args))
            def publisher(receipt):
                require(writer_reservation_id is not None,
                        'First-draft publisher has no reserved controller run id')
                require(writer_codex_run_id is not None,
                        'First-draft publisher has no authenticated Codex execution identity')
                body = render_first_draft_body(contract, risk_tier=tier,
                    worker_model=config['models']['worker'],
                    reasoning_effort=(config.get('reasoning_effort') or {}).get('worker', 'default'),
                    branch=config['head_branch'], tested_tree=receipt['tested_tree'])
                require_current_admission(None, driver, effect=lambda: git_guard())
                current_provider_base = require_current_admission(None, driver, effect=lambda: driver.provider_base())
                require(current_provider_base == provider_base, 'Provider base branch moved during first-draft execution')
                return require_current_admission(None, driver, effect=lambda: publish_codex_tested_tree(driver.worker, provider_base,
                    config['head_branch'], receipt, body=body, commit_message=args.title,
                    codex_run_id=writer_codex_run_id,
                    git=GitAdapter(), allowed_paths=config['allowed_paths'],
                    mapping_path=Path(config['state_dir']) / 'publication-deny.json',
                    title=args.title, git_guard=git_guard,
                    **standards_evidence(writer_reservation_id, 'worker'),
                    publication_plan=prior_plan,
                    provenance_check=provenance_check,
                    prepare_plan=lambda plan:
                        record_first_draft_publication_plan(store, config, plan),
                    prepare_publication=lambda publication:
                        record_first_draft_publication(store, config, publication)))
            def republisher(publication):
                return require_current_admission(None, driver, effect=lambda: republish_prepared_tree(driver.worker, publication,
                    git=GitAdapter(),
                    mapping_path=Path(config['state_dir']) / 'publication-deny.json',
                    git_guard=git_guard))
            def observe(publication):
                require(publication['title'] == args.title,
                        'Retry title does not match the durably recorded first-draft publication')
                require_current_admission(None, driver, effect=lambda: git_guard())
                created = require_current_admission(None, driver, effect=lambda: driver.create_draft_pr(title=publication['title'], body=publication['body'],
                    head=config['head_branch'], base=config['base_branch']))
                return require_current_admission(None, driver, effect=lambda: driver.observe_created_pr(created, body=publication['body'], risk_tier=tier))
            value = require_current_admission(None, driver, effect=lambda: run_first_draft(store, config, worker=worker, publisher=publisher,
                                    republisher=republisher, observe_pr=observe,
                                    git_controls=git_controls,
                                    standards_evidence=standards_evidence))
        elif args.command == 'pause':
            value = pause(store,config['key'],args.reason)
        else:
            first_key = f"{config['repository_id']}:0"
            reserved = store.db.execute('SELECT 1 FROM prs WHERE key=?', (first_key,)).fetchone()
            if config.get('first_draft') is True and reserved:
                require(args.disposition is None,
                        'A first-draft reservation cannot consume an amendment-cap disposition')
                first_state = store.get(first_key)
                require_first_draft_config_binding(
                    first_state, config, allow_bound_pr=config['pr'] > 0)
                git_controls = first_state.get('first_draft_git_controls')
                require(isinstance(git_controls, dict),
                        'Reserved first draft has no durable Git-control baseline')
                require_current_admission(None, driver, effect=lambda: driver.require_first_draft_git_controls(git_controls))
                publication = first_state.get('first_draft_publication')
                expected_body = publication.get('body_sha256') if isinstance(publication, dict) else None
                reconciled = require_current_admission(None, driver, effect=lambda: driver.reconcile_created_pr(
                    expected_body_sha256=expected_body, publication=publication))
                if reconciled is None:
                    value = resume_first_draft(store, config, args.reconciled_run)
                elif isinstance(reconciled, str):
                    if reconciled == 'PUSHED':
                        confirm_first_draft_publication(store, config, publication,
                                                        reconciled=True)
                    value = resume_first_draft(store, config, args.reconciled_run,
                                               publication_status=reconciled)
                else:
                    value = complete_first_draft(store, config, reconciled,
                                                 reconciled_run=args.reconciled_run)
            else:
                candidate = require_current_admission(None, driver, effect=lambda: driver.snapshot())
                require_current_admission(None, driver, effect=lambda: driver.preflight(candidate))
                disposition = read_bounded_json(
                    args.disposition, maximum=DISPOSITION_INPUT_MAXIMUM,
                    expected_type=dict) if args.disposition else None
                value = resume(store,config,candidate,args.reconciled_run,disposition)
        if 'phase' in value:
            value['next_step']=loop_next_step(value)
        print(json.dumps(value,indent=2) if args.format=='json' else render_markdown(value))
        return 2 if (value.get('phase') == 'PAUSED'
                     or value.get('result') == 'FAIL') else 0
    except Exception as exc:
        reason=render_bounded_diagnostic(f'{type(exc).__name__}: {exc}', code='DIAGNOSTIC_INVALID')
        value={'status':'REJECTED','reason':reason,'merge_authorized':False,'next_step':rejected_next_step(reason)}
        print(json.dumps(value,indent=2) if args.format=='json' else render_markdown(value),file=sys.stderr)
        return 2
    finally:
        if store:
            store.close()


if __name__ == '__main__':
    raise SystemExit(require_current_admission(None, None, effect=lambda: main()))
