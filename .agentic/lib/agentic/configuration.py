"""Shared adoption validation diagnostics; acceptance does not enable automation."""
from __future__ import annotations

import json
import stat
from pathlib import Path
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from . import ValidationError, VERSION
from .canonical import validate_value

FLAGS = {
    '$.project.id': 'bootstrap generates a stable UUID4; preserve the installation receipt',
    '$.project.name': '--project-name', '$.project.short_name': '--project-short-name',
    '$.github.repository': '--github-repo', '$.github.repository_id': '--repository-id',
    '$.github.base_branch': '--default-branch', '$.jira.site': '--jira-site',
    '$.jira.project_key': '--jira-key', '$.validation.commands': '--test-command',
}

PROJECT_LAUNCH_SURFACES = "PROJECT_LAUNCH_SURFACES.json"
_PROJECT_LAUNCH_SURFACES_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["version", "scripts"],
    "properties": {
        "version": {"const": 1},
        "scripts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "mechanism"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "mechanism": {
                        "enum": [
                            "sanitized_process_start",
                            "scrubbed_python_entrypoint",
                            "delegated_launcher",
                        ]
                    },
                    "entry_point": {"type": "string", "minLength": 1},
                    "delegate": {"type": "string", "minLength": 1},
                },
                "allOf": [
                    {
                        "if": {"properties": {"mechanism": {"const": "delegated_launcher"}}},
                        "then": {"required": ["delegate"], "not": {"required": ["entry_point"]}},
                        "else": {"required": ["entry_point"], "not": {"required": ["delegate"]}},
                    }
                ],
            },
        },
    },
}


def valid_workflow_blob_sha(value):
    """Return whether *value* is a usable SHA-1 Git blob object ID.

    The project-config schema learns this optional field in the shared
    generator phase.  Keeping the primitive validation here lets the gate
    consume in-memory reviewed configurations defensively during that staged
    rollout, without treating a malformed content pin as a legacy config.
    """
    return (isinstance(value, str) and len(value) == 40
            and value != "0" * 40
            and all(character in "0123456789abcdef" for character in value))


def json_path(parts):
    result = '$'
    for part in parts:
        result += f'[{part}]' if isinstance(part, int) else (
            '.' + part if part.isidentifier() else '[' + json.dumps(part) + ']')
    return result


def issue(path, reason):
    flag = FLAGS.get(path)
    if path.startswith('$.validation.commands'):
        flag = '--test-command'
    if path.startswith('$.specialist_reviews.') and path.endswith('.reviewer_identity'):
        flag = '--codeowner for unresolved defaults, or edit .agentic/PROJECT_CONFIG.yaml'
    return {'path': path, 'reason': reason,
            'flag': flag or 'edit ' + path + ' in .agentic/PROJECT_CONFIG.yaml'}


def placeholder_issues(value, parts=()):
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            found.extend(placeholder_issues(child, (*parts, key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(placeholder_issues(child, (*parts, index)))
    elif isinstance(value, str):
        path = json_path(parts)
        reason = ('unresolved placeholder' if 'CHANGE_ME' in value or 'SET_BY_BOOTSTRAP' in value else
                  'whitespace-only value' if value and not value.strip() else
                  'zero UUID placeholder' if path == '$.project.id' and value == '00000000-0000-0000-0000-000000000000' else
                  'zero commit SHA placeholder' if parts and parts[-1] == 'workflow_sha' and value == '0' * 40 else
                  'zero workflow blob SHA placeholder' if parts and parts[-1] == 'workflow_blob_sha' and value == '0' * 40 else None)
        if reason:
            found.append(issue(path, reason))
    return found


def load_project_launch_surfaces(root):
    """Load the optional project-owned launch list through its closed schema."""
    path = Path(root) / PROJECT_LAUNCH_SURFACES
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValidationError(
            f"Project launch-surface list {PROJECT_LAUNCH_SURFACES} is unavailable: {exc}"
        ) from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValidationError(
            f"Project launch-surface list {PROJECT_LAUNCH_SURFACES} is malformed: "
            "expected a regular JSON file"
        )
    try:
        from .canonical import load
        value = load(path)
    except (OSError, UnicodeError, ValidationError) as exc:
        raise ValidationError(
            f"Project launch-surface list {PROJECT_LAUNCH_SURFACES} is malformed: {exc}"
        ) from exc
    errors = sorted(
        Draft202012Validator(_PROJECT_LAUNCH_SURFACES_SCHEMA).iter_errors(value),
        key=lambda error: str(list(error.absolute_path)),
    )
    if errors:
        error = errors[0]
        raise ValidationError(
            f"Project launch-surface list {PROJECT_LAUNCH_SURFACES} is malformed at "
            f"{json_path(error.absolute_path)}: {error.message}"
        )
    return value["scripts"]


def validate_publication_project_config(config, contracts):
    """Validate the optional publication surface, including exact baseline pins."""
    if not isinstance(config, dict):
        raise ValidationError("Project configuration must be an object")
    if "publication" not in config:
        return
    publication = config["publication"]
    schema = contracts.schemas['project-config']['properties']['publication']
    validator = Draft202012Validator(schema, registry=contracts.registry,
                                     format_checker=contracts.formats)
    errors = list(validator.iter_errors(publication))
    if errors:
        raise ValidationError("Project publication declarations: " + errors[0].message)
    # Runtime validation also enforces unique paths and canonical metadata.
    from .publication import _validate_large_file_allowances, _validate_safe_regex
    _validate_large_file_allowances(publication.get("large_file_allowances", []))
    for item in publication.get("deny_regexes", []):
        _validate_safe_regex(item["pattern"], "Project publication declarations")


def coding_standards_proposal_issue(config, project_root=None):
    """Inspect an optional local proposal, never accepted policy or enrollment.

    Without a project root only the spelling can be checked. With a root,
    pinned no-follow reads enforce containment and the reader's content caps.
    Discard parser/file exceptions: they may contain private names or bytes.
    """
    if not isinstance(config, dict) or config.get('coding_standards_file') is None:
        return None
    try:
        from .coding_standards import CodingStandardsError, configured_path, inspect_blob
    except (ImportError, OSError, SyntaxError):
        return issue('$.coding_standards_file',
                     'CODING_STANDARDS_VALIDATOR_UNAVAILABLE; restore the verified AWF runtime')
    from .safeio import SnapshotSizeError, Tree
    reason = None
    try:
        path = configured_path(config)
        if project_root is not None:
            with Tree(project_root) as tree:
                raw = tree.read(path, maximum=32768)
            inspect_blob(path, '100644', raw)
    except CodingStandardsError as exc:
        reason = exc.code
    except SnapshotSizeError:
        reason = 'CODING_STANDARDS_TOO_LARGE'
    except (ValidationError, OSError, ValueError, UnicodeError):
        reason = 'CODING_STANDARDS_UNSAFE_OR_UNAVAILABLE'
    return issue('$.coding_standards_file', reason) if reason else None


def inspect_config(config, workflow, contracts, project_instructions=None, project_root=None):
    from .policy import PROTECTED_PATHS, policy_hash, safe_path
    problems, warnings = [], []
    if project_instructions is not None:
        from .review_policy import BOUNDARY_SENTENCE, project_instructions_errors
        for sentence in project_instructions_errors(project_instructions):
            problems.append(issue('PROJECT_INSTRUCTIONS.md', f'contradicts the mandatory boundary rule ("{BOUNDARY_SENTENCE}"): "{sentence}"'))
    if isinstance(config, dict) and isinstance(config.get('validation'), dict):
        indexes = config['validation'].get('lint_command_indexes')
        if isinstance(indexes, list):
            for position, index in enumerate(indexes):
                if type(index) is not int:
                    problems.append(issue(f'$.validation.lint_command_indexes[{position}]',
                        'lint command index must be an integer'))
    try:
        validate_value(config)
    except ValidationError as exc:
        problems.append(issue('$', str(exc)))
    validator = Draft202012Validator(contracts.schemas['project-config'], registry=contracts.registry,
                                     format_checker=contracts.formats)
    # This dormant proposal is validated separately from the live catalog.
    # Keep the original bytes in the policy hash; do not enroll or add defaults.
    schema_config = config
    if isinstance(config, dict) and 'coding_standards_file' in config:
        schema_config = {key: value for key, value in config.items() if key != 'coding_standards_file'}
        proposal_issue = coding_standards_proposal_issue(config, project_root)
        if proposal_issue is not None:
            problems.append(proposal_issue)
    schema_errors = sorted(validator.iter_errors(schema_config), key=lambda error: str(list(error.absolute_path)))
    for error in schema_errors:
        if error.validator == 'required' and isinstance(error.instance, dict):
            for key in error.validator_value:
                if key not in error.instance:
                    problems.append(issue(json_path((*error.absolute_path, key)), 'required value is missing'))
        else:
            problems.append(issue(json_path(error.absolute_path), error.message))
    problems.extend(placeholder_issues(schema_config))
    # Null is allowed in inert release forms, but adoption always needs the real
    # repository identity. Report it even when another field has a schema error.
    github = config.get('github') if isinstance(config, dict) else None
    if isinstance(github, dict) and 'repository_id' in github and github['repository_id'] is None:
        problems.append(issue('$.github.repository_id', 'numeric repository identity is unresolved'))
    ci = config.get('validation', {}).get('required_ci_checks') if isinstance(config, dict) and isinstance(config.get('validation'), dict) else None
    ci_gate = 'CONFIGURED' if isinstance(ci, list) and ci and not any(
        item['path'].startswith('$.validation.required_ci_checks') for item in problems) else 'NOT_CONFIGURED'
    if ci_gate == 'NOT_CONFIGURED':
        warnings.append({'path': '$.validation.required_ci_checks', 'code': 'CI_NOT_CONFIGURED',
                         'message': 'Adoption may proceed; configure pinned CI before live enablement or gate readiness.'})
    from .shared_owner_policy import shared_owner_warnings
    warnings.extend(shared_owner_warnings(config))
    # Schema errors are complete; semantic checks require the closed, typed shape.
    if not schema_errors and isinstance(config, dict):
        try:
            validate_publication_project_config(config, contracts)
        except ValidationError as exc:
            problems.append(issue('$.publication', str(exc)))
        def require(condition, path, reason):
            if not condition:
                problems.append(issue(path, reason))
        for position, index in enumerate(config['validation'].get('lint_command_indexes', [])):
            require(index < len(config['validation']['commands']),
                    f'$.validation.lint_command_indexes[{position}]',
                    'lint command index must refer to an existing validation command')
        from .shared_owner_policy import (configured_shared_owner_actor_id, SETTING_PATH,
                                         configured_shared_jira_actor_id, JIRA_SETTING_PATH)
        for validator, setting_path in ((configured_shared_owner_actor_id, SETTING_PATH),
                                        (configured_shared_jira_actor_id, JIRA_SETTING_PATH)):
            try:
                validator(config)
            except ValidationError as exc:
                problems.append(issue(setting_path, str(exc)))
        for validator, setting_path in ((configured_shared_owner_actor_id, SETTING_PATH),
                                        (configured_shared_jira_actor_id, JIRA_SETTING_PATH)):
            try:
                if validator(config) is not None and project_root is not None:
                    from .shared_owner_policy import require_whole_repository
                    require_whole_repository(project_root, setting_path=setting_path)
            except ValidationError as exc:
                if not any(item['path'] == setting_path for item in problems):
                    problems.append(issue(setting_path, str(exc)))
        require(type(config['github']['repository_id']) is int and config['github']['repository_id'] > 0,
                '$.github.repository_id', 'numeric repository identity is unresolved')
        if not isinstance(workflow, dict):
            problems.append(issue('$.template.expected_workflow_version', 'verified workflow must be an object'))
            workflow = {}
        require(workflow.get('template_version') == VERSION and workflow.get('version') == 3,
                '$.template.expected_workflow_version', 'workflow version must match the verified release with schema revision 3')
        require(workflow.get('live_side_effects_supported') is False, '$.controller', 'workflow cannot enable live reference side effects')
        from .lifecycle import validate_workflow
        try:
            validate_workflow(workflow)
        except ValidationError as exc:
            problems.append(issue('$.template.expected_workflow_version', str(exc)))
        require({'BLOCKER', 'MAJOR'}.issubset(config['critic']['blocking_severities']),
                '$.critic.blocking_severities', 'BLOCKER and MAJOR must always block')
        require(set(PROTECTED_PATHS).issubset(config['scope']['protected_paths']),
                '$.scope.protected_paths', 'baseline protected paths cannot be removed')
        jira = config['jira']
        enabled = jira.get('enabled', True)
        if not enabled:
            identity_keys = ('cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id')
            require(all(jira.get(key) is None for key in identity_keys), '$.jira',
                    'disabled Jira uses null connector, site, project, and actor identity')
        scope = jira['scope']
        if enabled and any(jira.get(key) is None for key in
                           ('cloud_id', 'provider_project_id', 'controller_actor_id')):
            warnings.append({'path': '$.jira', 'code': 'JIRA_IDENTITY_UNBOUND',
                             'message': 'Jira reads and unrelated work may continue; writes are refused until immutable cloud, project, and actor identities are owner-bound.'})
        github_identity = config.get('github', {})
        if (github_identity.get('expected_actor_id') is None and
                github_identity.get('auth_profile') is None):
            warnings.append({'path': '$.github', 'code': 'GITHUB_IDENTITY_UNBOUND',
                             'message': 'Repository changes are refused until an expected GitHub actor ID or authentication profile is configured and observed.'})
        if enabled and not scope['allow_entire_project'] and not any(scope[k] for k in ('included_epics', 'labels_any', 'components_any')):
            warnings.append({'path': '$.jira.scope', 'code': 'JIRA_SCOPE_NOT_CONFIGURED',
                             'message': 'No Jira ticket is in scope; configure explicit selectors before Jira work.'})
        for key in ('included_epics', 'labels_any', 'components_any'):
            for index, value in enumerate(scope[key]):
                require(bool(value.strip()), f'$.jira.scope.{key}[{index}]', 'empty/whitespace Jira selector')
        execution = config['execution']
        from .child_process import ChildEnvironmentError, validate_child_env_strip_extra
        try:
            validate_child_env_strip_extra(execution.get('child_env_strip_extra', []))
        except ChildEnvironmentError as exc:
            problems.append(issue('$.execution.child_env_strip_extra', str(exc)))
        if 'model_routing' in execution:
            from .model_routing import policy_from_config
            try:
                policy_from_config(config)
            except (ValueError, TypeError, KeyError) as exc:
                problems.append(issue('$.execution.model_routing', 'invalid model routing policy: ' + str(exc)))
        require(execution['max_parallel_tickets_per_stream'] <= execution['max_parallel_tickets'],
                '$.execution.max_parallel_tickets_per_stream', 'per-stream limit exceeds project limit')
        daily_cost = execution['daily_project_cost_microusd']
        ticket_cost = execution['max_cost_microusd_per_ticket']
        require(daily_cost is None or ticket_cost is None or daily_cost >= ticket_cost,
                '$.execution.max_cost_microusd_per_ticket', 'ticket cost cap exceeds daily project cap')
        require(not execution['host_broker']['enabled'] or bool(execution['host_broker']['broker_id'].strip()),
                '$.execution.host_broker.broker_id', 'enabled broker needs an identity')
        require('{ticket}' in config['github']['branch_pattern'], '$.github.branch_pattern', 'branch pattern must include {ticket}')
        owners = config['merge_gate']['trusted_owner_ids']
        if not owners:
            warnings.append({'path': '$.merge_gate.trusted_owner_ids', 'code': 'OWNER_GATE_NOT_CONFIGURED',
                             'message': 'Adoption may proceed; configure actual trusted numeric owner IDs before merge authorization.'})
        else:
            require(config['merge_gate']['high_risk_owner_quorum'] <= len(owners),
                    '$.merge_gate.high_risk_owner_quorum', 'owner quorum exceeds trusted owners')
        origins = [('$.github.host', config['github']['host'])]
        # A fresh requested-on integration has no service to validate yet. Only
        # the entirely unbound form is inert; partial or malformed sites retain
        # the existing HTTPS-origin validation and all live identity guards.
        jira_fully_unbound = all(jira.get(key) is None for key in
            ('cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id'))
        if enabled and not jira_fully_unbound:
            origins.append(('$.jira.site', jira['site']))
        for path, value in origins:
            try:
                parsed = urlsplit(value)
                valid = parsed.scheme == 'https' and parsed.hostname and not (parsed.username or parsed.password or parsed.query or parsed.fragment) and parsed.path in ('', '/')
            except (ValueError, TypeError):
                valid = False
            require(valid, path, 'service identity must be an HTTPS origin without credentials/query/fragment')
        names = set()
        for index, check in enumerate(ci):
            require(check['name'] not in names, f'$.validation.required_ci_checks[{index}].name', 'duplicate CI check name')
            names.add(check['name'])
            try:
                safe_path(check['workflow_path'])
            except ValidationError as exc:
                problems.append(issue(f'$.validation.required_ci_checks[{index}].workflow_path', str(exc)))
        for role, policy in execution['roles'].items():
            require(policy['model'] in policy['approved_model_ids'], f'$.execution.roles.{role}.model', 'model is absent from approved_model_ids')
        for flag in ('security', 'schema_or_migration', 'public_api', 'data_loss', 'concurrency', 'production'):
            require(any(flag in domain['risk_flags'] for domain in config['specialist_reviews'].values()),
                    '$.specialist_reviews', f'risk flag {flag} has no required specialist mapping')
        tiers = execution.get('risk_tiers')
        if tiers is not None:
            require(bool(tiers['tier1_eligible_paths']), '$.execution.risk_tiers.tier1_eligible_paths', 'Tier 1 needs at least one eligible path pattern, or remove risk_tiers')
            require(not set(tiers['tier1_eligible_paths']) & (set(PROTECTED_PATHS) | set(config['scope']['protected_paths'])),
                    '$.execution.risk_tiers.tier1_eligible_paths', 'protected paths are always Tier 2')
            require(set(tiers['tier1_review']['specialist_when_touching']) <= set(config['specialist_reviews']),
                    '$.execution.risk_tiers.tier1_review.specialist_when_touching', 'names an unconfigured specialist domain')
        jira_cfg = config['jira']
        if enabled and 'lifecycle_writes' in jira_cfg:
            require(all(isinstance(v, bool) for v in jira_cfg['lifecycle_writes'].values()), '$.jira.lifecycle_writes', 'lifecycle writes are booleans')
        resources = execution['host_broker'].get('resources', {})
        require(not resources or execution['host_broker']['enabled'], '$.execution.host_broker.resources', 'named resources bind only when the broker is enabled')
    # Keep separate reasons on the same path while suppressing duplicate schema reports.
    problems = sorted({(item['path'], item['reason']): item for item in problems}.values(), key=lambda item: (item['path'], item['reason']))
    if any(item['path'].startswith('$.validation.required_ci_checks') for item in problems):
        ci_gate = 'NOT_CONFIGURED'
    return {'status': 'REJECTED' if problems else 'ACCEPTED',
            'policy_sha256': None if problems else policy_hash(config, workflow),
            'unresolved': problems, 'ci_gate': ci_gate, 'warnings': warnings, 'execution_authority': False}


def require_enablement_config(config, workflow, contracts):
    report = inspect_config(config, workflow, contracts)
    if report['status'] != 'ACCEPTED':
        raise ValidationError('Configuration is not accepted: ' + '; '.join(item['path'] + ': ' + item['reason'] for item in report['unresolved']))
    if report['ci_gate'] != 'CONFIGURED':
        raise ValidationError('$.validation.required_ci_checks: CI_NOT_CONFIGURED; configure pinned CI before live enablement')
    if not config['merge_gate']['trusted_owner_ids']:
        raise ValidationError('$.merge_gate.trusted_owner_ids: OWNER_GATE_NOT_CONFIGURED')
    github = config['github']
    if github.get('expected_actor_id') is None and github.get('auth_profile') is None:
        raise ValidationError('$.github: GITHUB_IDENTITY_UNBOUND; configure an expected immutable actor ID or authentication profile before enablement')
    return report
