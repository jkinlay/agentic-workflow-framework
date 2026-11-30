"""Mechanical consistency of recorded Jira plan review; no authority granted."""
from .jira_plan import PlanError, validate_schema


class ReviewError(ValueError):
    pass


def evaluate_review(record):
    """Evaluate supplied marks/findings; cannot authenticate owner decisions."""
    try:
        validate_schema(record, 'jira-plan-review', 'J-12')
    except PlanError as exc:
        raise ReviewError(str(exc)) from exc
    marks = {r['criterion_id']: r['mark'] for r in record['marks']}
    if set(marks) != {f'J-{i:02}' for i in range(1, 13)}:
        raise ReviewError('exactly one mark per criterion required')
    findings = record['findings']
    if len({f['id'] for f in findings}) != len(findings):
        raise ReviewError('duplicate finding identifiers')
    for row in findings:
        if row['status'] != 'OPEN' and row['resolution'] is None:
            raise ReviewError('closed finding requires attributed reason and evidence')
    failed_findings = any(
        (f['severity'] == 'BLOCKER' and f['status'] != 'FIXED') or
        (f['severity'] == 'MAJOR' and f['status'] not in ('FIXED', 'OWNER_ACCEPTED')) or
        (f['criterion_id'] == 'BOUNDARY' and f['severity'] in ('BLOCKER', 'MAJOR')
         and f['status'] != 'FIXED') for f in findings)
    exempt = set()
    for key in marks:
        outstanding = [f for f in findings if f['criterion_id'] == key
                       and f['status'] != 'FIXED']
        if outstanding and all(f['severity'] == 'MAJOR' and
                               f['status'] == 'OWNER_ACCEPTED' for f in outstanding):
            exempt.add(key)
    eights = [key for key, mark in marks.items() if mark == 8 and key not in exempt]
    marks_pass = (all(m < 8 if key in exempt else m >= 8 for key, m in marks.items())
        and len(eights) <= 1
        and not any(f['criterion_id'] in eights and f['severity'] == 'MAJOR'
                    and f['status'] == 'OPEN' for f in findings))
    passed = marks_pass and not failed_findings
    return {'format': 'awf-jira-plan-review-result-1', 'execution_authority': False,
        'gate': 'PASS' if passed else 'FAIL', 'round': record['round'],
        'next_action': 'OWNER_REVIEW' if passed else (
            'OWNER_DECISION_REQUIRED' if record['round'] == 3 else 'AMEND_AND_REVIEW')}
