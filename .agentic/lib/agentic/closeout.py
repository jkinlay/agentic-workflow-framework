"""Closeout evidence bound to recorded Git objects, never to the working tree.

Identity fields come from the JSON record only. A Markdown rendering is derived
from the validated record and is never an input. Every object is resolved
through Git plumbing; an absent object fails closed and is named.
"""
from __future__ import annotations
from copy import deepcopy
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from . import ValidationError
from .canonical import fingerprint, fresh, now_text, timestamp
from .child_process import child_env, isolated_git_env
from .git_runtime import require_git_version, unsupported_merge_option

SHA = re.compile(r"^[0-9a-f]{40}$")
MAX_BOUND_FILES = 10000
MAX_REBASE_COMMITS = 1000


def git_environment():
    """No inherited GIT_* redirection, no replace refs, no lazy promisor fetches, no hooks."""
    return isolated_git_env()


def git_command(repository, *args):
    from .providers.github_status import host_executable
    executable = host_executable("git", Path(repository))
    return [executable, "--no-replace-objects", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
            "-c", "core.quotePath=false", "-c", "protocol.file.allow=never", "-C", str(repository), *args]


def run_git(repository, *args):
    command = git_command(repository, *args)
    environment = git_environment()
    try:
        if args[0] == "merge-tree":
            require_git_version(lambda: subprocess.run(
                command[:-len(args)] + ["--version"], capture_output=True, timeout=120,
                env=child_env(environment), stdin=subprocess.DEVNULL), executable=command[0])
        return subprocess.run(command, capture_output=True, timeout=120,
                              env=child_env(environment), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationError(f"git {args[0]} did not complete: {type(exc).__name__}") from exc


def git(repository, *args, binary=False):
    # Read-only plumbing only: cat-file, rev-parse, ls-tree and merge-base run no hooks.
    result = run_git(repository, *args)
    if result.returncode != 0:
        detail = re.sub(r"[^\x20-\x7e]", "?", result.stderr.decode("utf-8", "replace"))[:200]
        raise ValidationError(f"git {args[0]} failed with exit {result.returncode}: {detail}")
    return result.stdout if binary else result.stdout.decode("utf-8").strip()


def object_exists(repository, sha, kind):
    if not isinstance(sha, str) or not SHA.match(sha):
        raise ValidationError(f"{kind} is not a 40-hex Git object ID")
    probe = run_git(repository, "cat-file", "-t", sha)
    if probe.returncode != 0:
        raise ValidationError(f"{kind} {sha} is absent from the object store (shallow clone or unfetched history)")
    return probe.stdout.decode("utf-8").strip()


def read_commit(repository, sha):
    """Parents, tree and the author/message identity of a commit (committer excluded)."""
    raw = git(repository, "cat-file", "commit", sha, binary=True)
    header, _, message = raw.partition(b"\n\n")
    parents, tree, author = [], None, None
    for line in header.split(b"\n"):
        if line.startswith(b"parent "):
            parents.append(line[7:].decode("ascii"))
        elif line.startswith(b"tree "):
            tree = line[5:].decode("ascii")
        elif line.startswith(b"author "):
            author = line
    return parents, tree, (author, message)


def is_ancestor(repository, ancestor, descendant):
    result = run_git(repository, "merge-base", "--is-ancestor", ancestor, descendant)
    if result.returncode not in (0, 1):
        raise ValidationError(f"git merge-base failed with exit {result.returncode}")
    return result.returncode == 0


class MergeProbe:
    """Computes merge trees in a throwaway bare repository borrowing the objects read-only.

    The probe has no repository-local configuration, attributes or hooks (global
    and system configuration are already disabled), so no custom merge driver or
    filter can run, and new objects never enter the validated repository.
    """

    def __init__(self, repository):
        self.repository = repository
        self.scratch = None

    def __enter__(self):
        objects = git(self.repository, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        self.scratch = tempfile.TemporaryDirectory(prefix="awf-closeout-probe-")
        root = Path(self.scratch.name)
        git(root, "init", "--bare", "--quiet", "--template=", "probe.git")
        self.probe = root / "probe.git"
        (self.probe / "objects/info").mkdir(parents=True, exist_ok=True)
        (self.probe / "objects/info/alternates").write_text(objects + "\n", encoding="utf-8", newline="\n")
        return self

    def __exit__(self, *exc):
        self.scratch.cleanup()

    def merge_tree(self, onto, head, merge_base=None):
        extra = [f"--merge-base={merge_base}"] if merge_base else []
        result = run_git(self.probe, "merge-tree", "--write-tree", "--no-messages", *extra, onto, head)
        if result.returncode != 0 and unsupported_merge_option(result):
            raise ValidationError(f"git merge-tree unsupported option (exit {result.returncode}); upgrade the trusted Git executable to 2.40.0 or later; reviewed-tree equality is unverified")
        tree = result.stdout.split(b"\n", 1)[0].strip().decode("ascii", "replace")
        if result.returncode == 1 and SHA.fullmatch(tree):
            raise ValidationError(f"reviewed commit {head} does not apply cleanly onto {onto}; merge conflict; reviewed-tree equality is unverified")
        if result.returncode != 0:
            raise ValidationError(f"git merge-tree execution failed with exit {result.returncode}; reviewed-tree equality is unverified")
        if not SHA.fullmatch(tree):
            raise ValidationError("git merge-tree returned an invalid tree object ID; reviewed-tree equality is unverified")
        return tree


def integration_tree(repository, onto, head):
    """Tree of head integrated onto ``onto``."""
    if is_ancestor(repository, onto, head):
        return git(repository, "rev-parse", head + "^{tree}")
    with MergeProbe(repository) as probe:
        return probe.merge_tree(onto, head)


def validate_relationship(record, repository):
    """The merge commit must carry exactly the reviewed head integrated onto the recorded base.

    Fast-forward: the merge commit is the reviewed head. Merge commit: parents
    are exactly (base, reviewed head) and the tree is their merge. Squash: one
    commit on base whose tree is the reviewed head merged onto base. Rebase: a
    linear chain on base replaying each reviewed commit in order with the same
    author and message and the cherry-picked tree. Anything else fails closed.
    """
    head, base, merge = record["reviewed_head_sha"], record["base_sha"], record["merge_commit_sha"]
    if not is_ancestor(repository, base, merge):
        raise ValidationError(f"base_sha {base} is not an ancestor of merge_commit_sha {merge}")
    if merge == head:
        return "fast_forward"
    unrelated = ValidationError(f"merge_commit_sha {merge} does not merge reviewed_head_sha {head} onto base_sha {base}")
    mismatch = ValidationError(f"merge_commit_sha {merge} tree is not reviewed_head_sha {head} integrated onto base_sha {base}")
    parents, tree, _ = read_commit(repository, merge)
    if parents == [base, head]:
        if tree != integration_tree(repository, base, head):
            raise mismatch
        return "merge_commit"
    if parents == [base]:
        if tree != integration_tree(repository, base, head):
            raise mismatch
        return "squash"
    if len(parents) != 1:
        raise unrelated
    reviewed = git(repository, "rev-list", "--topo-order", f"--max-count={MAX_REBASE_COMMITS + 1}",
                   f"{base}..{head}").split()[::-1]
    if not 1 < len(reviewed) <= MAX_REBASE_COMMITS:
        raise unrelated
    chain, commit = [], merge
    while commit != base and len(chain) < len(reviewed):
        commit_parents, commit_tree, identity = read_commit(repository, commit)
        if len(commit_parents) != 1:
            raise unrelated
        chain.append((commit, commit_tree, identity))
        commit = commit_parents[0]
    if commit != base or len(chain) != len(reviewed):
        raise unrelated
    with MergeProbe(repository) as probe:
        onto = base
        for original, (rebased, rebased_tree, identity) in zip(reviewed, reversed(chain)):
            original_parents, _, original_identity = read_commit(repository, original)
            if len(original_parents) != 1 or identity != original_identity:
                raise unrelated
            # Cherry-pick semantics: the reviewed commit's own change replayed onto the previous step.
            if rebased_tree != probe.merge_tree(onto, original, merge_base=original_parents[0]):
                raise mismatch
            onto = rebased
    return "rebase"


def validate_closeout(record, repository, contracts=None, *, reference_reader=None):
    """Resolve commit -> tree -> path/blob -> content digest; fail closed on any gap."""
    from .references import snapshot
    record = snapshot(record)
    if contracts is not None:
        contracts.validate("closeout-record", record)
    from .references import require_record_references
    record = require_record_references("closeout-record", record, reference_reader)
    repository = Path(repository)
    report = {"record_id": record["record_id"], "pr_number": record["pr_number"], "checked": [], "working_tree_read": False}
    for field in ("reviewed_head_sha", "base_sha", "merge_commit_sha"):
        if object_exists(repository, record[field], field) != "commit":
            raise ValidationError(f"{field} {record[field]} is not a commit")
        report["checked"].append(field)
    report["merge_relationship"] = validate_relationship(record, repository)
    report["checked"].append("sha_relationship")
    tree = git(repository, "rev-parse", record["merge_commit_sha"] + "^{tree}")
    if tree != record["merge_tree_sha"]:
        raise ValidationError(f"merge_tree_sha {record['merge_tree_sha']} differs from the merge commit's tree {tree}")
    if object_exists(repository, record["merge_tree_sha"], "merge_tree_sha") != "tree":
        raise ValidationError("merge_tree_sha is not a tree")
    report["checked"].append("merge_tree_sha")
    if len(record["bound_files"]) > MAX_BOUND_FILES:
        raise ValidationError("closeout record binds more files than the validator accepts")
    listed = {}
    for entry in git(repository, "ls-tree", "-r", "-z", record["merge_tree_sha"], binary=True).split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        listed[path.decode("utf-8", "surrogateescape")] = meta.decode("ascii").split()[2]
    for item in record["bound_files"]:
        path = item["path"]
        if object_exists(repository, item["blob_sha"], f"blob for {path}") != "blob":
            raise ValidationError(f"{item['blob_sha']} is not a blob")
        if path not in listed:
            raise ValidationError(f"bound file {path!r} is absent from tree {record['merge_tree_sha']}")
        if listed[path] != item["blob_sha"]:
            raise ValidationError(f"bound file {path!r} resolves to blob {listed[path]}, record names {item['blob_sha']}")
        content = git(repository, "cat-file", "blob", item["blob_sha"], binary=True)
        digest = hashlib.sha256(content).hexdigest()
        if digest != item["sha256"]:
            raise ValidationError(f"bound file {path!r} blob content SHA-256 {digest} differs from record {item['sha256']}")
        report["checked"].append(path)
    report["status"] = "VALID"
    report["execution_authority"] = False
    return report


def render_markdown(record, *, reference_reader=None):
    """Derived rendering for humans; never parsed back."""
    from .references import citation_lines, require_record_references
    record = require_record_references("closeout-record", record, reference_reader)
    lines = [f"# Closeout PR #{record['pr_number']}", "",
             f"Reviewed head: `{record['reviewed_head_sha']}`", f"Base: `{record['base_sha']}`",
             f"Merge commit: `{record['merge_commit_sha']}` (tree `{record['merge_tree_sha']}`)", "",
             "| Path | Blob | SHA-256 |", "| --- | --- | --- |"]
    lines += [f"| `{item['path']}` | `{item['blob_sha']}` | `{item['sha256']}` |" for item in record["bound_files"]]
    lines += ["", f"Gate record: `{record['gate_record_id']}`; reviews: " + ", ".join(f"`{r}`" for r in record["review_record_ids"])
              + (f"; Jira transition: `{record['jira_transition_record_id']}`" if record["jira_transition_record_id"] else "; Jira transition: none"),
              "", "Derived from the validated closeout-record; this rendering is not an input to validation."]
    if "references" in record:
        lines += ["", *citation_lines(record)]
    return "\n".join(lines) + "\n"


def ordinary_closeout_guard(record, *, before_jira=None):
    """Refuse batch constituents before an ordinary closeout can touch Jira."""
    if (isinstance(record, dict)
            and record.get("closeout_kind") == "merged-via-batch"):
        raise ValidationError(
            "ordinary closeout refuses a merged-via-batch batch constituent")
    if before_jira is not None:
        if not callable(before_jira):
            raise ValidationError("ordinary closeout Jira hook must be callable")
        before_jira()
    return record


def _validate_batch_closeout(record):
    fields = {"format", "batch_id", "generation", "batch_branch",
              "target_branch", "batch_commit_sha", "controller_actor_id",
              "constituents"}
    if (not isinstance(record, dict) or set(record) != fields
            or record.get("format") != "awf-merge-train-closeout-1"):
        raise ValidationError("batch closeout contract has a non-closed shape")
    if (not isinstance(record["batch_id"], str) or not record["batch_id"].strip()
            or type(record["generation"]) is not int
            or record["generation"] <= 0
            or record["batch_branch"] != "batch/" + record["batch_id"]
            or record["target_branch"] != "main"
            or not isinstance(record["controller_actor_id"], str)
            or not record["controller_actor_id"].strip()
            or not SHA.fullmatch(record["batch_commit_sha"])):
        raise ValidationError("batch closeout identity is invalid")
    if not isinstance(record["constituents"], list) or not record["constituents"]:
        raise ValidationError("batch closeout has no constituents")
    seen = set()
    for item in record["constituents"]:
        if (not isinstance(item, dict)
                or set(item) != {"ticket", "pr_number", "head_sha"}
                or not isinstance(item["ticket"], str)
                or not item["ticket"].strip()
                or type(item["pr_number"]) is not int
                or item["pr_number"] <= 0
                or not SHA.fullmatch(item["head_sha"])
                or item["ticket"] in seen):
            raise ValidationError("batch closeout constituent is invalid")
        seen.add(item["ticket"])
    return record


def validate_retained_batch_candidate(candidate, *, repository_id, batch_id):
    """Validate doc 49's closed retained W1 boundary, never caller evidence."""
    fields = {'repository_id', 'batch_id', 'generation', 'pr', 'head', 'tree',
              'base', 'state', 'audit_sha256', 'sources'}
    if (not isinstance(candidate, dict) or set(candidate) != fields
            or type(candidate['repository_id']) is not int
            or candidate['repository_id'] != repository_id
            or candidate['batch_id'] != batch_id
            or type(candidate['generation']) is not int or candidate['generation'] < 1
            or type(candidate['pr']) is not int or candidate['pr'] < 1
            or candidate['state'] not in {'DRAFT', 'READY_AUTHORIZED', 'CI_GREEN', 'ABANDONED', 'MERGED_OBSERVED'}
            or not isinstance(candidate['audit_sha256'], str)
            or re.fullmatch('[0-9a-f]{64}', candidate['audit_sha256']) is None):
        raise ValidationError('invalid retained batch candidate identity')
    for field in ('head', 'tree', 'base'):
        if not isinstance(candidate[field], str) or SHA.fullmatch(candidate[field]) is None:
            raise ValidationError('invalid retained batch Git identity')
    sources = candidate['sources']
    if not isinstance(sources, list) or not 0 < len(sources) <= 1000:
        raise ValidationError('retained batch requires ordered sources')
    from .continuous_controller import _owned_path
    prs, issues = {candidate['pr']}, set()
    for source in sources:
        if (not isinstance(source, dict) or set(source) != {'pr', 'head', 'issue_key', 'paths'}
                or type(source['pr']) is not int or source['pr'] < 1 or source['pr'] in prs
                or not isinstance(source['head'], str) or SHA.fullmatch(source['head']) is None
                or not isinstance(source['issue_key'], str) or not source['issue_key']
                or source['issue_key'] in issues
                or not isinstance(source['paths'], list) or not source['paths']
                or any(not isinstance(path, str) for path in source['paths'])
                or len(set(source['paths'])) != len(source['paths'])):
            raise ValidationError('invalid retained batch source')
        for path in source['paths']:
            if _owned_path(path) != path or path.endswith(('/*', '/**')):
                raise ValidationError('retained batch path is not canonical')
        prs.add(source['pr'])
        issues.add(source['issue_key'])
    return candidate


def assemble_retained_batch_closeout(candidate, *, config, merge_observer_id,
                                     merge_observer_registry, now):
    """Authenticate exact main observation and assemble T11 inputs without writes."""
    from .integration_queue import _registered_provider_observation, _evidence_max_age
    github = config['github']
    validate_retained_batch_candidate(candidate, repository_id=github['repository_id'],
                                      batch_id=candidate['batch_id'])
    if candidate['state'] != 'MERGED_OBSERVED' or github.get('base_branch') != 'main':
        raise ValidationError('batch closeout requires retained MERGED_OBSERVED on exact main')
    provider = {key: github[key] for key in ('host', 'repository', 'repository_id')}
    provider['host'] = provider['host'].rstrip('/')
    request = {'operation': 'BATCH_MERGE', 'provider_identity': provider,
               'repository_identity': {key: github[key] for key in ('repository', 'repository_id')},
               'candidate': deepcopy(candidate), 'target_branch': 'main'}
    result = _registered_provider_observation(merge_observer_registry, merge_observer_id,
        request, 'exact main batch merge', now=now, max_age=_evidence_max_age(config))
    expected = {key: candidate[key] for key in ('repository_id', 'batch_id', 'generation',
                                                'pr', 'head', 'tree', 'base')}
    if (not isinstance(result, dict) or set(result) != set(expected) | {'target_branch', 'merge_commit_sha', 'observed_at'}
            or any(result[key] != value for key, value in expected.items())
            or result['target_branch'] != 'main' or result['merge_commit_sha'] != candidate['head']):
        raise ValidationError('batch closeout waits for authenticated exact batch commit on main')
    fresh(result['observed_at'], now, _evidence_max_age(config))
    batch = {'batch_id': candidate['batch_id'], 'pr_number': candidate['pr'],
             'merge_commit_sha': result['merge_commit_sha'], 'constituents': []}
    for source in candidate['sources']:
        batch['constituents'].append({'binding': {'issue_id': source['issue_key']},
            'pr_number': source['pr'], 'reviewed_head_sha': source['head'],
            'paths': deepcopy(source['paths']), 'closeout_kind': 'merged-via-batch',
            'batch_id': candidate['batch_id'], 'merge_commit_sha': result['merge_commit_sha']})
    observed = {'batch_id': candidate['batch_id'], 'target_branch': 'main',
                'merge_commit_sha': result['merge_commit_sha'], 'observed_at': result['observed_at']}
    return batch, observed


def _save_batch_progress(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def close_batch_constituents(record, *, observe_target, jira, progress_path):
    """Close constituents in batch order after observing the batch on main.

    The supplied Jira interface is deliberately controller-only and performs
    read/write/read for one ticket at a time.  Progress is durable; a mismatch
    stops before the next ticket and a later call resumes idempotently.
    """
    _validate_batch_closeout(record)
    if not callable(observe_target):
        raise ValidationError("batch target observer must be callable")
    observation = observe_target()
    if (not isinstance(observation, dict)
            or set(observation) != {"target_branch", "commit_sha"}
            or observation["target_branch"] != "main"
            or observation["commit_sha"] != record["batch_commit_sha"]):
        raise ValidationError(
            "batch closeout waits for the exact batch commit observed on main")
    if (not isinstance(jira, dict)
            or set(jira) != {"actor_id", "read", "write"}
            or jira["actor_id"] != record["controller_actor_id"]
            or not callable(jira["read"]) or not callable(jira["write"])):
        raise ValidationError(
            "batch constituent Jira writes require the configured controller")

    progress_path = Path(progress_path)
    record_sha = fingerprint("merge_train_batch_closeout", record)
    if progress_path.exists():
        try:
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError("batch closeout progress is unreadable") from exc
        if (not isinstance(progress, dict)
                or progress.get("format") != "awf-merge-train-closeout-progress-1"
                or progress.get("record_sha256") != record_sha
                or not isinstance(progress.get("completed_tickets"), list)):
            raise ValidationError("batch closeout progress belongs to another batch")
    else:
        progress = {
            "format": "awf-merge-train-closeout-progress-1",
            "record_sha256": record_sha,
            "batch_id": record["batch_id"],
            "generation": record["generation"],
            "completed_tickets": [],
            "mismatched_tickets": [],
            "inflight_ticket": None,
            "last_mismatch": None,
        }
        _save_batch_progress(progress_path, progress)

    completed = set(progress["completed_tickets"])
    closed = []
    for constituent in record["constituents"]:
        ticket = constituent["ticket"]
        closeout = {
            "ticket": ticket,
            "pr_number": constituent["pr_number"],
            "head_sha": constituent["head_sha"],
            "closeout_kind": "merged-via-batch",
            "batch_id": record["batch_id"],
            "generation": record["generation"],
            "batch_branch": record["batch_branch"],
            "batch_commit_sha": record["batch_commit_sha"],
            "target_branch": "main",
        }
        closed.append(closeout)
        if ticket in completed:
            continue
        before = jira["read"](ticket)
        exact_done = (isinstance(before, dict)
                      and before.get("ticket") == ticket
                      and before.get("status") == "Done"
                      and before.get("batch_id") == record["batch_id"]
                      and before.get("merge_commit_sha") ==
                      record["batch_commit_sha"])
        previously_uncertain = (
            ticket == progress.get("inflight_ticket")
            or ticket in progress.get("mismatched_tickets", []))
        if not exact_done and not previously_uncertain:
            transition = {
                "lifecycle_event": "JIRA_RECONCILED",
                "to_status": "Done",
                "closeout_kind": "merged-via-batch",
                "batch_id": record["batch_id"],
                "generation": record["generation"],
                "batch_commit_sha": record["batch_commit_sha"],
                "constituent_pr_number": constituent["pr_number"],
                "constituent_head_sha": constituent["head_sha"],
            }
            progress["inflight_ticket"] = ticket
            _save_batch_progress(progress_path, progress)
            try:
                jira["write"](ticket, transition)
            except (TimeoutError, ConnectionError, OSError):
                progress["last_mismatch"] = ticket
                _save_batch_progress(progress_path, progress)
                return {
                    "status": "STOPPED_UNKNOWN",
                    "ticket": ticket,
                    "closed": [item for item in closed[:-1]
                               if item["ticket"] in completed],
                    "batch_id": record["batch_id"],
                }
            after = jira["read"](ticket)
            exact_done = (isinstance(after, dict)
                          and after.get("ticket") == ticket
                          and after.get("status") == "Done"
                          and after.get("batch_id") == record["batch_id"]
                          and after.get("merge_commit_sha") ==
                          record["batch_commit_sha"])
        if not exact_done:
            progress["last_mismatch"] = ticket
            if ticket not in progress.get("mismatched_tickets", []):
                progress.setdefault("mismatched_tickets", []).append(ticket)
            _save_batch_progress(progress_path, progress)
            return {
                "status": "STOPPED_MISMATCH",
                "ticket": ticket,
                "closed": [item for item in closed[:-1]
                           if item["ticket"] in completed],
                "batch_id": record["batch_id"],
            }
        progress["completed_tickets"].append(ticket)
        progress["last_mismatch"] = None
        progress["inflight_ticket"] = None
        completed.add(ticket)
        _save_batch_progress(progress_path, progress)
    return {"status": "COMPLETE", "batch_id": record["batch_id"],
            "batch_commit_sha": record["batch_commit_sha"],
            "closed": closed, "closeout_kind": "merged-via-batch"}


def require_jira_reconciliation_before_counts(
        closeout_record, *, repository, project_config, contracts,
        project_config_selector=None, project_config_observer_registry=None,
        closeout_selector=None, closeout_observer_registry=None,
        jira_reconciliation_selector=None, jira_observer_registry=None, now=None,
        jira_owner_closure_scope=None, reference_reader=None):
    """Gate post-merge counts on the controller's observed Jira reconciliation.

    This is deliberately a pure hook: it neither writes Jira nor increments a
    count.  The controller may count the merge only after this returns PASS.
    Jira policy comes only from accepted PROJECT_CONFIG.  Enabled Jira is
    re-observed through a registered producer for the exact closeout binding;
    disabled Jira needs no synthetic transition record.
    """
    from .references import snapshot
    closeout_record = snapshot(closeout_record)
    if isinstance(closeout_record, dict) and ('batch_id' in closeout_record or 'constituents' in closeout_record):
        raise ValidationError('batch progress cannot authorize counts; independent constituent reconciliation remains required')
    ordinary_closeout_guard(closeout_record)
    if contracts is None:
        raise ValidationError("post-merge counting requires the framework contract registry")
    from .integration_queue import (
        _accepted_project_config, _evidence_max_age,
        _registered_provider_observation)
    from .lifecycle import definition
    from .policy import validate_config
    now = now or now_text()
    timestamp(now)
    project_config, project_config_observation = _accepted_project_config(
        project_config, project_config_selector,
        project_config_observer_registry, now=now, return_attestation=True)
    validate_config(project_config, definition(), contracts)
    from .shared_owner_policy import _refuse_hidden_opt_out
    _refuse_hidden_opt_out(project_config, repository)
    contracts.validate("closeout-record", closeout_record)
    from .references import require_record_references
    closeout_record = require_record_references("closeout-record", closeout_record, reference_reader)
    if (not isinstance(closeout_selector, dict) or
            set(closeout_selector) != {"producer_id"} or
            closeout_selector["producer_id"] != closeout_record["producer_id"]):
        raise ValidationError("closeout producer must be selected by its exact registered identity")
    github = project_config["github"]
    project = project_config["project"]
    accepted_policy_sha256 = project_config_observation["policy_sha256"]
    binding = closeout_record["binding"]
    if (binding["project_id"] != project["id"] or
            binding["repository_id"] != github["repository_id"] or
            binding["policy_hash"] != accepted_policy_sha256):
        raise ValidationError(
            "closeout binding differs from accepted project, repository, or policy authority")
    closeout_request = {
        "operation": "CLOSEOUT_RECORD",
        "provider_identity": {"host": github["host"].rstrip("/"),
                              "repository": github["repository"],
                              "repository_id": github["repository_id"]},
        "repository_identity": {"repository": github["repository"],
                                "repository_id": github["repository_id"]},
        "source_identity": "protected_controller_closeout",
        "accepted_policy_sha256": accepted_policy_sha256,
        "record_id": closeout_record["record_id"],
        "record_sha256": fingerprint("closeout_record", closeout_record),
        "binding": deepcopy(binding),
        "pr_number": closeout_record["pr_number"],
        "reviewed_head_sha": closeout_record["reviewed_head_sha"],
        "merge_commit_sha": closeout_record["merge_commit_sha"],
        "gate_record_id": closeout_record["gate_record_id"],
        "review_record_ids": deepcopy(closeout_record["review_record_ids"]),
    }
    closeout_observed, closeout_observation = _registered_provider_observation(
        closeout_observer_registry, closeout_selector["producer_id"],
        closeout_request, "closeout producer", now=now,
        max_age=_evidence_max_age(project_config), return_attestation=True)
    if (not isinstance(closeout_observed, dict) or
            set(closeout_observed) != {"record", "merge_result_id", "merge_observed_at"} or
            closeout_observed["record"] != closeout_record):
        raise ValidationError("closeout producer did not authenticate the exact record bytes")
    merge_result_id = closeout_observed["merge_result_id"]
    if not isinstance(merge_result_id, str) or not merge_result_id:
        raise ValidationError("closeout producer did not authenticate a merge result identity")
    merge_observed_at = closeout_observed["merge_observed_at"]
    if timestamp(merge_observed_at) > timestamp(closeout_record["created_at"]):
        raise ValidationError("closeout record predates its authenticated merge observation")
    closeout_validation = validate_closeout(closeout_record, repository, contracts,
        **({"reference_reader": reference_reader} if "references" in closeout_record else {}))
    jira = project_config["jira"]
    jira_enabled = jira["enabled"]
    if not isinstance(jira_enabled, bool):
        raise ValidationError("accepted configuration has invalid Jira enablement")
    ticket = closeout_record["binding"]["issue_id"]
    transition = closeout_record.get("jira_transition_record_id")
    jira_observation = None
    if jira_enabled:
        if jira.get("lifecycle_writes", {}).get("done") is not True:
            raise ValidationError(
                "accepted configuration disables the Done lifecycle write; post-merge counts remain blocked")
        expected_done = jira["status_map"]["done"]
        if (not isinstance(expected_done, str) or not expected_done.strip() or
                not isinstance(jira_reconciliation_selector, dict) or
                set(jira_reconciliation_selector) != {"producer_id"}):
            raise ValidationError(
                "Jira-enabled post-merge count requires a jira-transition observer selection")
        if not isinstance(transition, str) or not transition.strip():
            raise ValidationError("closeout does not resolve its JIRA_RECONCILED record")
        expected_provider = {
            "cloud_id": jira["cloud_id"],
            "site": jira["site"],
            "project_id": jira["provider_project_id"],
            "project_key": jira["project_key"],
            "controller_actor_id": jira["controller_actor_id"],
        }
        request = {
            "operation": "JIRA_RECONCILIATION",
            "provider_identity": deepcopy(expected_provider),
            "source_identity": "jira_issue_transition_and_readback",
            "binding": deepcopy(closeout_record["binding"]),
            "issue_id": ticket,
            "transition_record_id": transition,
            "expected_status_id": expected_done,
        }
        observed, jira_observation = _registered_provider_observation(
            jira_observer_registry, jira_reconciliation_selector["producer_id"],
            request, "Jira reconciliation", now=now,
            max_age=_evidence_max_age(project_config), return_attestation=True)
        if not isinstance(observed, dict) or set(observed) not in ({"record"}, {"record", "owner_closure"}):
            raise ValidationError("Jira reconciliation observation has a non-closed shape")
        record = observed["record"]
        contracts.validate("jira-transition", record)
        if (not isinstance(transition, str) or not transition.strip() or
                record["record_id"] != transition):
            raise ValidationError("closeout does not resolve its JIRA_RECONCILED record")
        from .continuous_controller import jira_reconciliation_binding_matches, validate_jira_owner_closure
        if not jira_reconciliation_binding_matches(record["binding"], closeout_record["binding"]):
            raise ValidationError("JIRA_RECONCILED record is not bound to the closeout candidate")
        if record["lifecycle_event"] != "JIRA_RECONCILED":
            raise ValidationError("closeout transition is not the JIRA_RECONCILED lifecycle event")
        if record["status"] != "SUCCEEDED":
            raise ValidationError("JIRA_RECONCILED transition did not succeed")
        if (record["to_status_id"] != expected_done or
                record["jira_provider"] != expected_provider):
            raise ValidationError(
                "JIRA_RECONCILED record does not prove the configured Done transition")
        if (record["producer_id"] != jira["controller_actor_id"] or
                record["merge_result_id"] != merge_result_id):
            raise ValidationError(
                "JIRA_RECONCILED record is not the controller transition for this merge result")
        transition_time = timestamp(record["created_at"])
        if transition_time < timestamp(merge_observed_at):
            raise ValidationError("JIRA_RECONCILED transition predates the authenticated merge")
        read_back = record["read_back"]
        owner_actor = None
        if "owner_closure" in observed:
            # Only trusted runtime wiring supplies a scope, after the registered
            # provider observation and receipt have been authenticated above.
            # Without it the shared-account validator still refuses context.
            scope = (jira_owner_closure_scope(observed)
                     if jira_owner_closure_scope is not None else nullcontext())
            with scope:
                validate_jira_owner_closure(observed, request, now=now)
            if timestamp(observed["owner_closure"]["transition_at"]) < timestamp(merge_observed_at):
                raise ValidationError("Owner Done transition predates the authenticated merge")
            owner_actor = observed["owner_closure"]["actor"]
        if (read_back["observed_status"] != expected_done or
                read_back["observed_actor"] != (owner_actor or jira["controller_actor_id"]) or
                read_back["observed_at"] is None):
            raise ValidationError("JIRA_RECONCILED record lacks a successful target-status readback")
        readback_time = timestamp(read_back["observed_at"])
        if readback_time < transition_time:
            raise ValidationError("Jira terminal readback predates its reconciliation transition")
        try:
            fresh(read_back["observed_at"], now, _evidence_max_age(project_config))
        except ValidationError as exc:
            raise ValidationError(
                "Jira terminal readback is stale or implausibly future-dated") from exc
        if timestamp(jira_observation["observed_at"]) < readback_time:
            raise ValidationError("Jira observation receipt predates the terminal readback")
    elif transition is not None or jira_reconciliation_selector is not None:
        raise ValidationError("disabled Jira cannot claim a transition record")
    return {
        "status": "PASS",
        "count_allowed": True,
        "jira_reconciled": bool(transition),
        "ticket": ticket,
        "pr_number": closeout_record["pr_number"],
        "reviewed_head_sha": closeout_record["reviewed_head_sha"],
        "merge_commit_sha": closeout_record["merge_commit_sha"],
        "closeout_validation": closeout_validation,
        "closeout_observation": closeout_observation,
        "project_config_observation": project_config_observation,
        "jira_observation": jira_observation,
        "execution_authority": False,
    }
