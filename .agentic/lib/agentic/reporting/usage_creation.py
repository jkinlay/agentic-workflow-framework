"""Dormant ticket-creation preparation and receipt-bound forecast coordinator.

Trusted infrastructure supplies cohort and creation verifiers; serialized input
cannot install them. Measured eligible cohorts provide every numerical rate.
Before the history threshold the legacy result uses a labelled measured rate.
The live opt-in route uses illustrative generic rates only with zero measured
samples, labelling that fallback explicitly. History changes future forecasts or appended revisions only.
Preparation can use provisional issue/key identifiers. Binding substitutes the
observed identity, preserving prepared time, estimate and numerical forecast.
No Jira calls, intake hooks, ledger writes, adapter enablement or admission occur.
"""
from copy import deepcopy
from fractions import Fraction

from ..canonical import canonical, timestamp
from .delivery import require
from .metrics import ratio
from .usage_contracts import (closed, integer, record_digest, revision_header, validate_context,
    validate_estimate, validate_forecast, validate_membership, effort_seconds)
from .usage_forecast import _samples
from .usage_store import migrate


def _verify(verifier, request, code):
    require(callable(verifier), code + '_VERIFIER_REQUIRED')
    response = deepcopy(verifier(deepcopy(request)))
    closed(response, {'status', 'request', 'evidence_id'})
    from .usage_contracts import text
    text(response['evidence_id'])
    require(response['status'] == 'VERIFIED' and canonical(response['request']) == canonical(request),
            code + '_VERIFIER_MISMATCH')
    return response['evidence_id']


class CreationCoordinator:
    def __init__(self, store, *, verify_cohort=None, verify_creation=None, measured_threshold=10, generic_fallback=False):
        integer(measured_threshold, 1)
        self.store, self.verify_cohort, self.verify_creation = store, verify_cohort, verify_creation
        self.measured_threshold = measured_threshold
        require(type(generic_fallback) is bool, 'USAGE_GENERIC_FALLBACK')
        self.generic_fallback = generic_fallback

    def preview(self, *, estimate, membership, made_at, samples=(), previous=()):
        """Pure forecast preparation; an injected verifier authenticates rate evidence."""
        item = validate_estimate(estimate)
        require(timestamp(item['made_at']) <= timestamp(made_at), 'USAGE_CREATION_ESTIMATE_TIME')
        selected = _samples(samples, item, made_at)
        evidence = None
        if selected:
            evidence = _verify(self.verify_cohort, dict(kind='measured_forecast_cohort', version=1,
                scope=item['scope'], difficulty=item['difficulty'], comparison_key=item['comparison_key'],
                cutoff=made_at, samples=selected), 'USAGE_COHORT')
        inputs = dict(samples=selected, evidence_id=evidence, measured_threshold=self.measured_threshold)
        if self.generic_fallback:
            inputs['generic_fallback'] = True
        identity = 'forecast-' + record_digest(dict(estimate=item, membership=membership, made_at=made_at,
                                                    inputs=inputs))
        value = revision_header('token_forecast', identity, item['scope'], made_at, previous, validate_forecast)
        seconds = effort_seconds(item)
        rate = None
        method, basis = 'UNAVAILABLE', 'No eligible verified measured cohort rate; unknown is not zero'
        if seconds is not None and item['difficulty'] is not None and selected:
            rate = Fraction(sum(s['actual_tokens'] for s in selected) * 3600,
                            sum(s['effort_seconds'] for s in selected))
            method = 'MEASURED' if len(selected) >= self.measured_threshold else 'ROUGH'
            basis = ('History from ' if method == 'MEASURED' else 'Labelled rough figure from ')
            basis += str(len(selected)) + ' finished comparable measured tickets; sum tokens / sum effort hours'
        if self.generic_fallback and not selected and seconds is not None and item['difficulty'] is not None:
            from .usage_forecast import forecast_settings
            rate = Fraction(forecast_settings()['rough_rates'][item['difficulty']])
            method, basis = 'ROUGH', 'Labelled rough figure: generic assumed tokens/hour by difficulty; no project calibration'
        amount = Fraction(seconds, 3600) * rate if rate is not None else None
        history = selected if rate is not None else []
        value.update(estimate_id=item['record_id'], estimate_digest=record_digest(item),
            effort_seconds=seconds, membership=validate_membership(membership), method=method,
            method_version='hourly-difficulty-1', basis=basis,
            tokens=-(-amount.numerator // amount.denominator) if amount is not None else None,
            rate_tokens_per_hour=ratio(rate) if rate is not None else None,
            sample_ids=[s['sample_id'] for s in history], sample_digests=[record_digest(s) for s in history],
            sample_count=len(history), calibration_cutoff=made_at, settings_digest=record_digest(inputs),
            measured_threshold=self.measured_threshold)
        return dict(kind='creation_forecast_preparation', version=1, estimate=item,
                    forecast=validate_forecast(value), rate_inputs=inputs)

    def prepare(self, **arguments):
        """Durably retain the first preparation before the provider creation call."""
        value = self.preview(**arguments)
        require(value['estimate']['revision'] == value['forecast']['revision'] == 1,
                'USAGE_CREATION_FIRST_REQUIRED')
        migrate(self.store.path, worktree_roots=self.store.worktree_roots)
        return self.store.retain_preparation(value)

    def bind(self, receipt):
        """Bind only an independently observed ticket_created receipt, idempotently."""
        receipt = deepcopy(receipt)
        closed(receipt, {'kind', 'version', 'creation_id', 'preparation_digest', 'scope',
                         'created_at', 'observed_at', 'evidence_id'})
        require(receipt['kind'] == 'ticket_created' and type(receipt['version']) is int
                and receipt['version'] == 1, 'USAGE_CREATION_RECEIPT_REQUIRED')
        scope = validate_context(receipt['scope'])
        require(scope['creation_id'] == receipt['creation_id'], 'USAGE_CREATION_ID')
        self.store.recover()
        prepared = self.store.preparation(receipt['creation_id'])
        require(prepared is not None and record_digest(prepared) == receipt['preparation_digest'],
                'USAGE_CREATION_PREPARATION_MISMATCH')
        provisional = prepared['estimate']['scope']
        require(all(scope[k] == provisional[k] for k in
                    ('project_id', 'repository_id', 'tenant_id', 'creation_id')), 'USAGE_CREATION_SCOPE')
        require(not any(s['scope']['issue_id'] == scope['issue_id']
                        or s['scope']['ticket_id'] == scope['ticket_id']
                        for s in prepared['rate_inputs']['samples']), 'USAGE_CREATION_SELF_TRAINING')
        require(timestamp(prepared['forecast']['made_at']) <= timestamp(receipt['created_at'])
                <= timestamp(receipt['observed_at']), 'USAGE_CREATION_TIME')
        from .usage_contracts import text
        text(receipt['evidence_id'])
        _verify(self.verify_creation, dict(receipt=receipt, preparation=prepared), 'USAGE_CREATION')
        estimate, forecast = deepcopy(prepared['estimate']), deepcopy(prepared['forecast'])
        estimate['scope'], forecast['scope'] = scope, deepcopy(scope)
        forecast['estimate_digest'] = record_digest(estimate)
        return self.store.bind(receipt, estimate, forecast)

    def revise(self, *, estimate, membership, made_at, samples=()):
        """Append a forecast; exact retries return their retained original record."""
        self.store.recover()
        snapshot = self.store.snapshot()
        chain = [r for r in snapshot['forecasts'] if r['scope'] == estimate['scope']]
        require(chain, 'USAGE_CREATION_BINDING_REQUIRED')
        preview = self.preview(estimate=estimate, membership=membership, made_at=made_at, samples=samples)
        for existing in chain:
            if existing['record_id'] == preview['forecast']['record_id']:
                candidate = self.preview(estimate=estimate, membership=membership, made_at=made_at,
                    samples=samples, previous=chain[:existing['revision'] - 1])['forecast']
                require(candidate == existing, 'USAGE_CREATION_REVISION_CONFLICT')
                return self.store.append(estimate, existing, calibration=preview['rate_inputs'])
        revision = self.preview(estimate=estimate, membership=membership, made_at=made_at,
                                samples=samples, previous=chain)
        return self.store.append(estimate, revision['forecast'], calibration=revision['rate_inputs'])
