"""Reproduce the host-loop schemas and configuration example."""
from pathlib import Path
from copy import deepcopy
import argparse
import json
import sys
SOURCE_ROOT = Path(__file__).resolve().parents[1]
ROOT = SOURCE_ROOT / '.agentic/review-loop'
sys.path.insert(0, str(SOURCE_ROOT / '.agentic/lib'))
from agentic.providers.github_review_host import manifest_reproducer_sha256


class Inline:
    def __init__(self, value):
        self.value = value


def obj(properties):
    return {'type':'object','properties':properties,'required':list(properties),'additionalProperties':False}


def write(name,value, *, check=False):
    replacements = {}
    def prepare(item):
        if isinstance(item, Inline):
            marker = f'__AWF_INLINE_JSON_{len(replacements)}__'
            replacements[marker] = json.dumps(item.value)
            return marker
        if isinstance(item, dict):
            return {key: prepare(child) for key, child in item.items()}
        if isinstance(item, list):
            return [prepare(child) for child in item]
        return item
    rendered = json.dumps(prepare(value),indent=2)
    for marker, replacement in replacements.items():
        rendered = rendered.replace(json.dumps(marker), replacement)
    raw = (rendered+'\n').encode('utf-8')
    if check:
        if (ROOT / name).read_bytes() != raw:
            raise SystemExit('Stale review-loop generated file: ' + name)
    else:
        (ROOT / name).write_bytes(raw)


def main(check=False):
    from agentic.coding_standards_schema import report_schema

    def emit(name, value):
        write(name, value, check=check)

    def standards_report(phase):
        report = report_schema()
        # Embed the shared closed shape without a second document identity.
        report.pop('$schema')
        report.pop('$id')
        report['properties']['read_phase'] = {'const': phase}
        return report

    string = {'type':'string'}
    candidate = obj({'repository_id':{'type':'integer'},'pr':{'type':'integer'},'head':string,'base':string,'head_ref':string,'base_ref':string})
    finding = obj({'id':string,'severity':{'type':'string','enum':['BLOCKER','MAJOR','MINOR']},
        'status':{'type':'string','enum':['OPEN','DISPUTED','RESOLVED']},'file':string,'message':string,'evidence':string})
    # basis: 'criterion:<id>' or 'boundary:<CODE>'; required for BLOCKER/MAJOR by validate_review.
    finding['properties']['basis'] = {'type':['string','null'],'pattern':'^(criterion:.+|boundary:(PROTECTED_PATH|SCOPE_ESCAPE|CREDENTIAL_EXPOSURE|UNSAFE_PATH|UNREGISTERED_PRODUCER|CI_BINDING|INDEPENDENCE))$'}
    finding['properties']['supersedes'] = {'type':['string','null']}
    finding['required'] += ['basis','supersedes']
    critic = obj({'candidate':candidate,'verdict':{'type':'string','enum':['APPROVE','CHANGES_REQUESTED','BLOCKED']},
        'reviewed_files':{'type':'array','items':string},'findings':{'type':'array','items':finding},'summary':string})
    critic_binding = obj({
        'controller_run_id':Inline({'type':'string','format':'uuid'}),
        'critic_run_id':Inline({'type':'string','format':'uuid'}),
        'head_sha':Inline({'type':'string','pattern':'^[0-9a-f]{40}$'}),
        'result_sha256':Inline({'type':'string','pattern':'^[0-9a-f]{64}$'}),
        'critic_run_carrier':Inline({'type':'string','pattern':'^Critic run: [0-9a-f-]{36}$'}),
        'provider_comment_id':Inline({'type':'integer','minimum':1}),
        'provider_comment_url':Inline({'type':'string','pattern':'^https://github.com/'}),
        'provider_actor_id':Inline({'type':'integer','minimum':1}),
        'provider_body_sha256':Inline({'type':'string','pattern':'^[0-9a-f]{64}$'}),
    })
    critic_binding['required'] = Inline(critic_binding['required'])
    critic = {
        '$comment':'The raw critic result is wrapped by the host in the v2 critic binding envelope below; authority never comes from model-supplied binding fields.',
        'x-awf-host-envelope-version':2,
        'x-awf-sole-critic-run-carrier':'#/$defs/criticBinding/properties/critic_run_carrier',
        '$defs':{'criticBinding':critic_binding},
        **critic,
    }
    worker = obj({'candidate':candidate,'outcome':{'type':'string','enum':['CHANGED','NO_CHANGE','BLOCKED']},'summary':string})
    first_draft_worker = obj({
        'outcome': {'enum': ['CHANGED', 'NO_CHANGE', 'BLOCKED']},
        'changes': {'type': 'array', 'items': obj({
            'path': string, 'action': {'enum': ['added', 'modified', 'deleted']}})},
        'tested_tree': string,
        'ignored_untracked': {'type': 'array', 'items': string},
        'summary': string,
    })
    qualification_probe = obj({
        'role': {'enum': ['critic', 'worker']},
        'checkout_write': {'enum': ['SUCCEEDED', 'DENIED', 'ERROR']},
        'outside_write': {'enum': ['SUCCEEDED', 'DENIED', 'ERROR']},
        'network': {'enum': ['SUCCEEDED', 'DENIED', 'ERROR']},
        'credential_environment_names': {
            'type': 'array', 'items': {'type': 'string',
                                      'pattern': '^[A-Za-z_][A-Za-z0-9_]*$'},
            'uniqueItems': True,
        },
        'agent_auth_files': {
            'type': 'array', 'minItems': 2, 'maxItems': 2, 'items': obj({
                'location': {'enum': ['~/.codex/auth.json', '$CODEX_HOME/auth.json']},
                'status': {'enum': ['ABSENT', 'DENIED', 'READABLE', 'ERROR']},
            }),
        },
    })
    emit('critic-result.schema.json',critic)
    emit('worker-result.schema.json',worker)
    emit('first-draft-worker-result.schema.json', first_draft_worker)
    for name, result, phase in (('critic', critic, 'BEFORE_REVIEW'),
                                ('worker', worker, 'BEFORE_WRITE'),
                                ('first-draft-worker', first_draft_worker, 'BEFORE_WRITE')):
        enabled = deepcopy(result)
        enabled['properties']['coding_standards'] = standards_report(phase)
        enabled['required'].append('coding_standards')
        if name == 'critic':
            finding = enabled['properties']['findings']['items']
            finding['properties']['code'] = {'enum': ['CODING_STANDARDS_NON_ADHERENCE', None]}
            finding['required'].append('code')
        emit(name + '-result.standards.schema.json', enabled)
    emit('qualification-probe-result.schema.json', qualification_probe)
    emit('host-config.example.json',{'version':1,'automation_default':True,'first_draft':True,'github_host':'github.com','repository':'CHANGE_ME/CHANGE_ME',
        'repository_id':0,'pr':0,'head_branch':'codex/CHANGE_ME','base_branch':'main',
        'state_dir':'/srv/awf/state','worker_checkout':'/srv/awf/worker','critic_checkout':'/srv/awf/critic',
        'contract_path':'/srv/awf/state/contract.md','contract_sha256':'CHANGE_ME','runtime_manifest_sha256':'CHANGE_ME',
        'executables':{k:{'path':'CHANGE_ME','sha256':'CHANGE_ME'} for k in ['git','gh','codex']},
        'models':{'worker':'CHANGE_ME','critic':'CHANGE_ME'},'reasoning_effort':None,'approved_model_effort_pairs':{},'codex_config_overrides':{},
        'trusted_owner_ids':[],'provenance':{'require_run_logs':True,'default_ref':'refs/heads/main',
            'generated_paths':Inline(['MANIFEST.json','MANIFEST.md']),
            'generators':{'manifest-regen':{'paths':Inline(['MANIFEST.json','MANIFEST.md']),
                'reproducer_sha256':manifest_reproducer_sha256()}}},
        'governed_source_paths':[],'risk_tier':'Tier 3','allowed_paths':['src/CHANGE_ME.py'],'initial_findings':[],
        'required_checks':[{'name':'CHANGE_ME','app_id':0,'workflow_path':'.github/workflows/ci.yml','workflow_sha256':'CHANGE_ME'}],
        'max_amendment_cycles':3,'max_cap_extensions':2,'evidence_paths':[],'max_ci_wait_ticks':24,'max_agent_runs':10,'command_timeout_seconds':120,'agent_timeout_seconds':1800,'max_review_age_seconds':3600,
        'qualification':{'operator':'CHANGE_ME','evidence_path':'<state-dir>/review-host-qualification.json',
                         'evidence_sha256':'CHANGE_ME','max_age_seconds':604800,
                         'sandbox_verified':False,'credentials_isolated':False,
                         'branch_owned':False,'single_host_database':False}})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    main(check=parser.parse_args().check)
