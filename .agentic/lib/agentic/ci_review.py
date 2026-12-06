"""Mandatory pre-review CI admission from retained, collector-bound evidence."""
from pathlib import Path

from . import ValidationError
from .canonical import fresh, fingerprint, unique
from .contracts import Contracts
from .gates import expected_binding, local_ci_parity, required_ci_status


class CIAppIdentityUnavailable(ValidationError):
    """A required live check cannot yet be bound to its pinned GitHub App."""


def status(context, *, trusted_producers=None):
    """Recompute exact-head status, never trusting a caller's green boolean.

    The controller supplies already collected records. This function performs
    no provider calls and can run before a controller write transaction.
    """
    from .lifecycle import definition
    try:
        if not isinstance(context, dict) or not {'config', 'bundle', 'now'} <= context.keys():
            raise ValidationError('CI requires retained configuration, candidate and observation context')
        config, bundle, now = (context[k] for k in ('config', 'bundle', 'now'))
        contracts = Contracts(Path(__file__).resolve().parents[2] / 'schemas')
        for name, schema in (('candidate', 'candidate'), ('worker', 'worker-result'),
                             ('ci', 'ci-evidence'), ('contract', 'ticket-contract')):
            contracts.validate(schema, bundle[name])
        binding = expected_binding(config, definition(), bundle)
        candidate, ci, worker = (bundle[k] for k in ('candidate', 'ci', 'worker'))
        contract = bundle['contract']
        if (any(contract[k] != binding[k] for k in (
                'project_id', 'repository_id', 'issue_id', 'requirements_hash', 'policy_hash'))
                or contract['target_base_branch'] != candidate['target_base_branch']):
            raise ValidationError('CI contract differs from accepted policy or requirements')
        if any(candidate[k] != config['github'][field] for k, field in (
                ('host', 'host'), ('repository', 'repository'), ('repository_id', 'repository_id'),
                ('target_base_branch', 'base_branch'), ('merge_method', 'merge_method'))):
            raise ValidationError('CI candidate differs from accepted repository/target policy')
        if worker['binding'] != binding or ci['binding'] != binding:
            raise ValidationError('CI observation or worker belongs to another head or policy')
        unique(bundle['runs'], 'run_id', 'CI producer run')
        runs = {run['run_id']: run for run in bundle['runs']}
        for record, role in ((ci, 'collector'), (worker, 'worker')):
            if (trusted_producers is not None
                    and record['producer_id'] not in trusted_producers.get(role, ())):
                raise ValidationError(f'UNREGISTERED_PRODUCER: {role} identity is not enrolled')
            run = runs.get(record['run_id'])
            if not run:
                raise ValidationError('CI evidence has an unregistered producer')
            contracts.validate('run-attestation', run)
            if (run['role'] != role or run['status'] != 'COMPLETE'
                    or run['producer_id'] != record['producer_id'] or run['binding'] != binding):
                raise ValidationError('CI producer role, identity or candidate differs')
            fresh(record['created_at'], now, config['validation']['max_evidence_age_seconds'])
        if ci['collector_attestation_id'] != runs[ci['run_id']]['record_id']:
            raise ValidationError('CI collector attestation differs')
        registry = {entry['uri']: entry for entry in bundle['evidence_registry']}
        for check in ci['checks']:
            for uri in check['evidence']:
                if uri not in registry:
                    raise ValidationError('CI evidence reference is not retained')
                from .canonical import timestamp
                if timestamp(registry[uri]['retained_until']) <= timestamp(now):
                    raise ValidationError('CI evidence retention expired')
        result = required_ci_status(config, candidate, ci, now, repository=context.get('repository'),
                                    strict_freshness=False)
        parity, problems = local_ci_parity(config, bundle['contract'], worker, ci)
        result['problems'].extend(problems)
        if not parity or result['history_problems']:
            result['status'] = 'FAILED'
        result['observation_sha256'] = fingerprint('review-ci-observation', ci)
        return result
    except (KeyError, TypeError, IndexError, ValidationError) as exc:
        raise ValidationError(f'CI admission refused: {exc}') from exc


def admit(context, *, head_sha=None, candidate=None, candidate_binding=None):
    result = status(context)
    from .canonical import candidate_id
    from .lifecycle import definition
    if candidate is not None and result['candidate_id'] != candidate_id(candidate):
        raise ValidationError('CI admission refused: observation is for another canonical candidate')
    if candidate_binding is not None and candidate_binding != expected_binding(
            context['config'], definition(), context['bundle']):
        raise ValidationError('CI admission refused: canonical candidate binding differs')
    if head_sha is not None and result['head_sha'] != head_sha:
        raise ValidationError('CI admission refused: observation is for another head')
    if result['status'] != 'PASS':
        raise ValidationError(f"CI admission refused: {result['status']} head={result['head_sha']} "
                              f"passed={result['passed']} failed={result['failed']} pending={result['pending']}")
    return result
