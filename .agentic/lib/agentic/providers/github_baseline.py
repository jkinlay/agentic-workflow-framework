"""Shared read-only authentication of baseline owner comments on GitHub."""
import re

from .. import ValidationError
from ..canonical import canonical, sha256
from ..child_process import HOST_PROVIDER_RUNNER_POLICY


def _require(condition, message):
    if not condition:
        raise ValidationError(message)


def verify_owner_source(root, host_config, source, expected, provider_read):
    """Re-read accepted policy and authenticate its exact immutable comment."""
    from ..baseline_review import accepted_context, identity
    from ..canonical import now_text
    context = accepted_context(root)
    config = context['config']
    _require(expected['repository'] == identity(config)
            and expected['configuration_sha256'] == sha256(canonical(config))
            and host_config['repository'] == config['github']['repository']
            and host_config['repository_id'] == config['github']['repository_id']
            and config['github']['host'] == 'https://github.com',
            'Baseline owner repository/configuration binding differs')
    _require(type(source['actor_id']) is int
            and source['actor_id'] in config['merge_gate']['trusted_owner_ids']
            and source['actor_id'] != config['github'].get('expected_actor_id'),
            'Baseline signer is not a distinct trusted owner')
    comment_id = source['source_id']
    _require(isinstance(comment_id, str) and re.fullmatch('[1-9][0-9]{0,19}', comment_id),
            'Baseline owner source must name a numeric GitHub issue-comment ID')
    budget = HOST_PROVIDER_RUNNER_POLICY.make_budget('baseline-owner-source', operation_limit=2)
    repository = provider_read('', operation_budget=budget)
    _require(isinstance(repository, dict)
            and type(repository.get('id')) is int
            and repository['id'] == host_config['repository_id'],
            'GitHub repository identity mismatch')
    comment = provider_read(f'issues/comments/{comment_id}', operation_budget=budget)
    _require(isinstance(comment, dict)
            and type(comment.get('id')) is int and str(comment['id']) == comment_id
            and isinstance(comment.get('user'), dict)
            and type(comment['user'].get('id')) is int
            and comment['user']['id'] == source['actor_id'] == expected['actor_id']
            and comment.get('body') == source['raw_body']
            and sha256(source['raw_body'].encode()) == expected['raw_body_sha256']
            and comment.get('created_at') == source['created_at']
            and comment.get('updated_at') == source['updated_at'] == source['created_at']
            and isinstance(comment.get('html_url'), str)
            and re.fullmatch(re.escape(f'https://github.com/{host_config["repository"]}/')
                + r'(?:issues|pull)/[1-9][0-9]*#issuecomment-' + comment_id,
                comment['html_url']),
            'Baseline owner source is not independently authenticated')
    _require(accepted_context(root) == context,
            'Baseline owner policy changed during authentication')
    return {**expected, 'status': 'VERIFIED', 'source_id': comment_id,
            'immutable': True, 'observed_at': now_text()}
