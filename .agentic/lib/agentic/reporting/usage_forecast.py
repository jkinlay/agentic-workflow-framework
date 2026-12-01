"""Dormant v1 forecast method; generic assumptions, then comparable history.

Default ROUGH tokens/hour apply only with no comparable history. The first
finished comparable ticket supplies a weighted measured rate, labelled ROUGH
until the measured threshold. Generic rates are not calibration evidence,
confidence intervals or admission estimates. Zero/unknown effort and unknown
actuals cannot train it. Only supplied history strictly before the forecast is
eligible. Callers authenticate evidence;
these pure builders only check consistency and retain reproducible sample IDs.
"""
from copy import deepcopy
from fractions import Fraction

from ..canonical import timestamp
from .delivery import require
from .metrics import ratio
from .usage_contracts import (DIFFICULTIES, closed, validate_context, effort_seconds, integer,
    record_digest, revision_header, text, validate_estimate, validate_forecast, validate_membership)

SAMPLE_KEYS = {'kind', 'version', 'sample_id', 'scope', 'difficulty', 'comparison_key',
               'effort_seconds', 'actual_tokens', 'completed_at', 'estimate_id',
               'estimate_digest', 'evidence_id'}


def forecast_settings(*, measured_threshold=10, rough_rates=None):
    value = dict(kind='forecast_settings', version=1, measured_threshold=measured_threshold,
                 rough_rates=dict(zip(DIFFICULTIES, (10000, 25000, 50000, 100000, 200000)))
                 if rough_rates is None else deepcopy(rough_rates))
    return validate_settings(value)


def validate_settings(value):
    closed(value, {'kind', 'version', 'measured_threshold', 'rough_rates'})
    require(value['kind'] == 'forecast_settings' and type(value['version']) is int and value['version'] == 1,
            'USAGE_FORECAST_SETTINGS_VERSION')
    integer(value['measured_threshold'], 1)
    closed(value['rough_rates'], set(DIFFICULTIES))
    for rate in value['rough_rates'].values():
        integer(rate, 1)
    return deepcopy(value)


def history_sample(*, sample_id, estimate, completed_at, actual_tokens, evidence_id):
    """Actuals are supplied complete ticket totals, never reservations/provenance.

    Caller must use a complete finished ticket from the canonical usage core
    and independently retain its evidence. Unknown/unfinished samples may be
    retained but are ineligible; this record alone authenticates nothing.
    """
    item = validate_estimate(estimate)
    if completed_at is not None:
        require(timestamp(completed_at) >= timestamp(item['made_at']), 'USAGE_HISTORY_TIME')
    return validate_sample(dict(kind='usage_history_sample', version=1, sample_id=sample_id,
        scope=item['scope'], difficulty=item['difficulty'], comparison_key=item['comparison_key'],
        effort_seconds=effort_seconds(item), actual_tokens=actual_tokens, completed_at=completed_at,
        estimate_id=item['record_id'], estimate_digest=record_digest(item), evidence_id=evidence_id))


def validate_sample(value):
    closed(value, SAMPLE_KEYS)
    require(value['kind'] == 'usage_history_sample' and type(value['version']) is int and value['version'] == 1,
            'USAGE_HISTORY_VERSION')
    validate_context(value['scope'])
    require(value['difficulty'] is None or value['difficulty'] in DIFFICULTIES, 'USAGE_HISTORY_DIFFICULTY')
    for key in ('sample_id', 'comparison_key', 'estimate_id', 'evidence_id'):
        text(value[key])
    from .usage_contracts import digest
    digest(value['estimate_digest'])
    for key in ('actual_tokens', 'effort_seconds'):
        if value[key] is not None:
            integer(value[key])
    if value['completed_at'] is not None:
        timestamp(value['completed_at'])
    return deepcopy(value)


def _samples(sources, estimate, made_at):
    unique, tickets, ticket_keys, eligible = {}, {}, set(), []
    for source in sources:
        sample = validate_sample(source)
        identity = sample['sample_id']
        require(identity not in unique or unique[identity] == sample, 'USAGE_HISTORY_CONFLICT')
        if identity in unique:
            continue
        unique[identity] = sample
        scope = sample['scope']
        ticket = tuple(scope[k] for k in ('project_id', 'repository_id', 'tenant_id', 'issue_id'))
        ticket_key = tuple(scope[k] for k in ('project_id', 'repository_id', 'tenant_id', 'ticket_id'))
        if (all(scope[k] == estimate['scope'][k] for k in ('project_id', 'repository_id', 'tenant_id'))
                and scope['issue_id'] != estimate['scope']['issue_id']
                and scope['ticket_id'] != estimate['scope']['ticket_id']
                and sample['difficulty'] == estimate['difficulty']
                and sample['comparison_key'] == estimate['comparison_key']
                and sample['effort_seconds'] is not None and sample['effort_seconds'] > 0
                and sample['actual_tokens'] is not None and sample['completed_at'] is not None
                and timestamp(sample['completed_at']) < timestamp(made_at)):
            require(ticket not in tickets and ticket_key not in ticket_keys, 'USAGE_HISTORY_TICKET_DUPLICATE')
            tickets[ticket] = identity
            ticket_keys.add(ticket_key)
            eligible.append(sample)
    return sorted(eligible, key=lambda item: item['sample_id'])


def token_forecast(*, record_id, estimate, made_at, membership, settings, samples=(), previous=()):
    item, policy = validate_estimate(estimate), validate_settings(settings)
    require(timestamp(item['made_at']) <= timestamp(made_at), 'USAGE_FORECAST_ESTIMATE_TIME')
    value = revision_header('token_forecast', record_id, item['scope'], made_at, previous, validate_forecast)
    seconds = effort_seconds(item)
    eligible = _samples(samples, item, made_at)
    method, rate, selected = 'UNAVAILABLE', None, []
    basis = 'Time estimate or difficulty unavailable; unknown is not zero'
    if seconds is not None and item['difficulty'] is not None:
        if eligible:
            method = 'MEASURED' if len(eligible) >= policy['measured_threshold'] else 'ROUGH'
            selected = eligible
            rate = Fraction(sum(s['actual_tokens'] for s in selected) * 3600,
                            sum(s['effort_seconds'] for s in selected))
            basis = ('History from ' if method == 'MEASURED' else 'Labelled rough figure from ')
            basis += str(len(selected)) + ' finished comparable measured tickets; sum tokens / sum effort hours; before cutoff'
        else:
            method = 'ROUGH'
            rate = Fraction(policy['rough_rates'][item['difficulty']])
            basis = 'Labelled rough figure: generic assumed tokens/hour by difficulty; no project calibration'
    amount = Fraction(seconds, 3600) * rate if rate is not None else None
    value.update(estimate_id=item['record_id'], estimate_digest=record_digest(item), effort_seconds=seconds,
        membership=validate_membership(membership), method=method, method_version='hourly-difficulty-1',
        basis=basis, tokens=-(-amount.numerator // amount.denominator) if amount is not None else None,
        rate_tokens_per_hour=ratio(rate) if rate is not None else None,
        sample_ids=[s['sample_id'] for s in selected], sample_digests=[record_digest(s) for s in selected],
        sample_count=len(selected), calibration_cutoff=made_at, settings_digest=record_digest(policy),
        measured_threshold=policy['measured_threshold'])
    return validate_forecast(value)
