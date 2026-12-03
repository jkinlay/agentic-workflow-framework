from __future__ import annotations
import base64
from copy import deepcopy
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from email.utils import parsedate_to_datetime
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.parse import quote, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from urllib.error import URLError
from agentic import ValidationError
from agentic.coding_standards_host import AdmissionDriver, require_current_admission
from agentic.canonical import canonical, fingerprint, load_yaml, now_text, sha256, timestamp, jira_timestamp
from agentic.continuous_controller import validate_ticket_record, JiraTransitionNotAttempted
from agentic.safeio import require_record_bytes
from agentic.providers.codex_token_limiter import codex_usage_complete
MAX_OUTPUT = 1024 * 1024
MAX_PAGES = 20
MAX_SECONDS = 120
MAX_JIRA_PAGE = 100
_CODEX_CONFIG_SOURCE = 'AWF isolated CODEX_HOME/config.toml'
_CODEX_SANDBOX_ERROR = 'Codex sandbox setup failed; config source: ' + _CODEX_CONFIG_SOURCE + '. The user desktop-app config is not inherited; inspect the isolated home and Codex diagnostics for an unexpected user-app file reference.'
from agentic.child_process import safe_adapter_env as _safe_env
_TICKET_BODY_FIELDS = {'ticket', 'priority', 'disposition', 'actor', 'reason', 'next_action', 'resume_trigger', 'paths', 'dependencies_satisfied', 'budget_available', 'cap_available', 'review_independent', 'exact_tuple', 'activity', 'verification_gate', 'reviewer_completion', 'open_findings', 'jira_status'}
_STAGE_ROLES = {'implementation': 'writer', 'independent-review': 'critic'}

def _require(condition, message):
	if not condition:
		raise ValidationError(message)

def _text(value, name, *, maximum=4096):
	_require(isinstance(value, str) and 0 < len(value) <= maximum and (not any((ord(char) < 32 for char in value))), name + ' is invalid')
	return value

def _absolute(value, name):
	path = Path(_text(value, name))
	_require(path.is_absolute(), name + ' must be absolute')
	return path

class _Clock:

	def now(self):
		return now_text()

	def monotonic(self):
		return time.monotonic()

class _TerminalRunFailure(ValidationError):
	"""A failed command with independently observed, nonce-bound terminal proof."""
	def __init__(self, message, observation):
		super().__init__(message)
		self.observation = deepcopy(observation)

class _SubprocessRunner:

	def __init__(self, credential_envs=(), *, record_dir=None):
		self._credential_envs = credential_envs
		self._processes = {}
		self._overlap_operations = {}
		self._budget_record_dir = None if record_dir is None else Path(record_dir)

	def _budget_record(self, binding):
		from agentic.budget_enrollment import validate_binding
		validate_binding(binding)
		_require(self._budget_record_dir is not None and re.fullmatch(r'[A-Za-z0-9_.-]+', binding['dispatch_id'])
			and binding['dispatch_id'] not in {'.', '..'}, 'Budget dispatch record identity is unavailable')
		record = _read_record(self._budget_record_dir / (binding['dispatch_id'] + '.json'))
		_require(record.get('format') == 'awf-reference-dispatch-2'
			and record.get('dispatch_id') == binding['dispatch_id'] and record.get('ticket') == binding['ticket_id']
			and record.get('launch_nonce') == binding['run_id'] == binding['session_id']
			and record.get('role') == {'worker': 'writer', 'critic': 'critic'}.get(binding['role']),
			'Budget enrollment differs from the durable host dispatch')
		return record

	def observe_enrollment(self, binding):
		# session_id is the allocated host launch session, never a predicted
		# Codex thread. Completion binds it to the observed process/thread.
		self._budget_record(binding)
		return deepcopy(binding)

	def configure_token_limiter(self, factory):
		_require(callable(factory), 'Trusted token limiter factory required')
		self._token_limiter_factory = factory

	def bind_budget_reservation(self, admission):
		from agentic.providers.codex_subprocess_limiter import enrolled_limiter
		record = self._budget_record(admission['binding'])
		limiter = enrolled_limiter(self, admission['binding'], record['worktree'])
		_require(limiter is not None, 'BUDGET_NOT_READY: trusted_host_enrollment unavailable')
		return limiter.reserve(admission['binding'], admission['reservation'])

	def observe_budget_admission(self, binding, selected):
		from agentic.budgeting import subprocess_budget_request
		record = self._budget_record(binding)
		argv = record['argv']
		_require(argv[argv.index('--model') + 1] == selected['model']
			and 'model_reasoning_effort=' + selected['reasoning_effort'] in argv,
			'Budget route differs from prepared subprocess arguments')
		worker_context = None
		if binding['role'] == 'critic':
			writers = []
			for path in self._budget_record_dir.glob('*.json'):
				prior = _read_record(path)
				if prior.get('format') == 'awf-reference-dispatch-2' and prior.get('ticket') == binding['ticket_id'] and prior.get('role') == 'writer' and prior.get('session_id'):
					writers.append(prior)
			if writers:
				worker_context = max(writers, key=lambda row: (row.get('created_at', ''), row['dispatch_id']))['session_id']
		request = subprocess_budget_request(binding, worker_context_id=worker_context, stream=record.get('stream'))
		from agentic.providers.codex_subprocess_limiter import enrolled_limiter
		if getattr(self, '_token_limiter_factory', None) is not None:
			try:
				limiter = enrolled_limiter(self, binding, record['worktree'])
				return limiter.admission(binding, selected, request, argv=argv, cwd=record['worktree'])
			except (ValidationError, OSError):
				# Unavailable qualification is an unenforced capability, never
				# an accounting-only refusal. Enforced admission refuses below.
				pass
		# The CLI exposes usage after completion, not a verified total-token
		# limiter/estimate. Accounting proceeds UNKNOWN; enforcement refuses.
		return {'request': request, 'capabilities': {'models': {
			selected['model']: [selected['reasoning_effort']]}}, 'limits_enforced': False}

	def observe_budget_outcome(self, admission, observation):
		binding = admission['binding']
		record = self._budget_record(binding)
		proof = _read_record(Path(record['terminal_proof_path']))
		session = proof.get('session_id')
		context_known = isinstance(session, str) and bool(session.strip())
		# A zero exit proves termination, not a successful AWF startup. Retain
		# nonce-attributed usage when no Codex thread was ever observed.
		success = context_known and proof.get('status') == 'COMPLETED' and proof.get('returncode') == 0
		_require(proof == observation and proof.get('terminal') is True
			and (success or proof.get('status') in {'COMPLETED', 'FAILED', 'TIMED_OUT'})
			and proof.get('pid') == record.get('pid') and proof.get('launch_nonce') == binding['run_id']
			and (context_known or not success and session is None),
			'Budget usage differs from observed process/session completion')
		success = success and record.get('session_id', session) == session
		argv = record['argv']
		model = argv[argv.index('--model') + 1]
		efforts = [item.split('=', 1)[1] for item in argv if item.startswith('model_reasoning_effort=')]
		_require(len(efforts) == 1, 'Budget outcome has no unique observed launch effort')
		from agentic.budgeting import subprocess_budget_outcome
		if admission.get('limiter_plan'):
			from agentic.providers.codex_subprocess_limiter import enrolled_limiter
			limiter = enrolled_limiter(self, binding, record['worktree'])
			outcome = limiter.complete(admission['limiter_plan'], actual_tokens=proof.get('actual_tokens'),
				lower_bound_tokens=proof.get('lower_bound_tokens'), success=success)
			proof = dict(proof, actual_tokens=outcome['actual_tokens'])
		return subprocess_budget_outcome(binding, dict(model=model, reasoning_effort=efforts[0]),
			session_id=session, actual_tokens=proof.get('actual_tokens'), success=success,
			failure_kind='infrastructure' if proof.get('diagnostic') == 'SANDBOX_SETUP_CONFIG_ERROR'
				or proof.get('status') == 'TIMED_OUT' else 'unknown')

	def bind_overlap_operations(self, **operations):
		_require(all((callable(value) for value in operations.values())), 'Production overlap operations are incomplete')
		self._overlap_operations = dict(operations)

	def observe_overlap_conflict(self, gate):
		operation = self._overlap_operations.get('observe_overlap_conflict')
		_require(callable(operation), 'Production overlap conflict observer is unavailable')
		return operation(gate)

	def sync_writer(self, payload):
		operation = self._overlap_operations.get('sync_writer')
		_require(callable(operation), 'Production overlap sync executor is unavailable')
		return operation(payload)

	def observe_overlap_sync_inventory(self, gate):
		operation = self._overlap_operations.get('observe_overlap_sync_inventory')
		_require(callable(operation), 'Production post-sync PR observer is unavailable')
		return operation(gate)
	_WATCHER = '\nimport hashlib\nimport json\nimport os\nimport subprocess\nimport sys\nimport tempfile\nimport threading\nfrom types import SimpleNamespace\nimport time\n\nspec_path = sys.argv[1]\nMAX_RECORD = 1_048_576\ndef require_record(raw):\n    if len(raw) > MAX_RECORD:\n        raise ValueError("RECORD_SIZE: watcher record exceeds byte bound")\n    return raw\n\nwith open(spec_path, "rb") as stream:\n    raw = require_record(stream.read(MAX_RECORD + 1))\nspec = json.loads(raw.decode("utf-8"))\n\ndef durable(path, value):\n    raw = require_record((json.dumps(value, sort_keys=True, separators=(",", ":")) + "\\n").encode("utf-8"))\n    directory = os.path.dirname(path) or "."\n    fd, temporary = tempfile.mkstemp(prefix=".awf-durable-", dir=directory)\n    try:\n        with os.fdopen(fd, "wb") as stream:\n            stream.write(raw)\n            stream.flush()\n            os.fsync(stream.fileno())\n        os.replace(temporary, path)\n    finally:\n        try:\n            os.unlink(temporary)\n        except FileNotFoundError:\n            pass\n\npid = os.getpid()\nnonce = spec["launch_nonce"]\nhandoff = spec["handoff_path"]\nproof = spec["terminal_proof_path"]\nstartup_proof = spec["startup_proof_path"]\ndurable(handoff, {"pid": pid, "launch_nonce": nonce, "status": "LAUNCHED"})\nstartup_lock = threading.Lock()\nstartup_recorded = False\nsession_id = None\nusage_tokens = 0\nusage_seen = False\nusage_known = True\nusage_unfinished = False\nusage_open = False\nusage_thread = False\nusage_completions = set()\nstdout_finished = False\nstdout_read_error = False\n\ndef unique_event(pairs):\n    result = {}\n    for key, value in pairs:\n        if key in result:\n            raise ValueError("duplicate event key")\n        result[key] = value\n    return result\n\ndef publish_startup(value):\n    global startup_recorded\n    with startup_lock:\n        if startup_recorded:\n            return\n        durable(startup_proof, value)\n        startup_recorded = True\n\ncode = None\nstatus = "COMPLETED"\ndiagnostic = None\ntry:\n    child = subprocess.Popen(spec["argv"], cwd=spec["cwd"], env=spec["env"],\n                             shell=False, stdin=subprocess.PIPE,\n                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n    stderr_tail = bytearray()\n    stderr_limit = spec["max_stderr_bytes"]\n    markers = ("setup refresh had errors", "helper_unknown_error", "os error 32",\n               "winerror 32", "invalid transport", "being used by another process")\n\n    def drain_stderr():\n        global stdout_read_error\n        while True:\n            if spec.get("budget_accounting"):\n                try:\n                    chunk = child.stderr.read1(8192)\n                except BaseException:\n                    stdout_read_error = True\n                    return\n            else:\n                chunk = child.stderr.read1(8192)\n            if not chunk:\n                return\n            stderr_tail.extend(chunk)\n            if len(stderr_tail) > stderr_limit:\n                del stderr_tail[:-stderr_limit]\n            lowered = bytes(stderr_tail).decode("utf-8", "replace").casefold()\n            if any(marker in lowered for marker in markers):\n                publish_startup({"pid": pid, "launch_nonce": nonce,\n                                 "status": "FAILED", "terminal": False,\n                                 "diagnostic": "SANDBOX_SETUP_CONFIG_ERROR",\n                                 "config_source": spec["config_source"]})\n\n    def drain_stdout():\n        global session_id, usage_tokens, usage_seen, usage_known, usage_unfinished, usage_open, usage_thread, stdout_finished, stdout_read_error\n        while True:\n            if spec.get("budget_accounting"):\n                try:\n                    line = child.stdout.readline(spec["max_output_bytes"] + 1)\n                except BaseException:\n                    stdout_read_error = True\n                    usage_known = False\n                    return\n            else:\n                line = child.stdout.readline(spec["max_output_bytes"] + 1)\n            if not line:\n                if spec.get("budget_accounting"):\n                    stdout_finished = line == b""\n                return\n            if len(line) > spec["max_output_bytes"]:\n                if spec.get("budget_accounting"):\n                    usage_known = False\n                continue\n            try:\n                event = json.loads(line.decode("utf-8", "strict"),\n                    object_pairs_hook=unique_event if spec.get("budget_accounting") else None)\n            except (UnicodeDecodeError, ValueError if spec.get("budget_accounting") else json.JSONDecodeError):\n                if spec.get("budget_accounting"):\n                    usage_known = False\n                continue\n            if spec.get("budget_accounting"):\n                kind = event.get("type") if isinstance(event, dict) else None\n                # A parsed final JSON object needs no newline at EOF.\n                # Usage is published only after child.wait() and stdout EOF.\n                if kind == "thread.started":\n                    if spec.get("budget_enforcement"):\n                        usage_known &= not usage_thread\n                    usage_thread = True\n                elif kind == "turn.started":\n                    usage_known &= not usage_open and (usage_thread or not spec.get("budget_enforcement"))\n                    usage_open, usage_unfinished = True, True\n                elif kind == "turn.completed":\n                    identity = hashlib.sha256(json.dumps(event, sort_keys=True,\n                        separators=(",", ":")).encode("utf-8")).digest()\n                    usage_duplicate = identity in usage_completions\n                    usage_known &= not usage_duplicate\n                    usage_known &= (not spec.get("budget_enforcement") or\n                        usage_thread and usage_open\n                        and len(usage_completions) * len(identity) < MAX_RECORD)\n                    usage_open, usage_unfinished = False, False\n                elif kind in ("item.started", "item.updated", "item.completed"):\n                    usage_known &= usage_open or not spec.get("budget_enforcement")\n                    usage_unfinished = True\n                elif kind == "error" and not usage_unfinished:\n                    pass\n                else:\n                    usage_known = False\n            if spec.get("budget_accounting") and isinstance(event, dict) and event.get("type") == "turn.completed":\n                usage_seen = True\n                usage = event.get("usage")\n                if (not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0\n                        for key in ("input_tokens", "output_tokens"))):\n                    usage_known = False\n                elif not usage_duplicate:\n                    if len(usage_completions) * len(identity) < MAX_RECORD:\n                        usage_completions.add(identity)\n                        usage_tokens += usage["input_tokens"] + usage["output_tokens"]\n                        if usage_tokens > 2**63 - 1:\n                            usage_known = False\n                    else:\n                        usage_known = False\n            # Codex JSON mode emits this only after isolated configuration has\n            # been accepted and the execution thread has been initialized.\n            if (isinstance(event, dict) and event.get("type") == "thread.started"\n                    and isinstance(event.get("thread_id"), str) and event["thread_id"].strip()):\n                session_id = event["thread_id"]\n                publish_startup({"pid": pid, "launch_nonce": nonce,\n                                 "status": "STARTED", "terminal": False,\n                                 "session_id": session_id})\n\n    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)\n    stdout_thread = threading.Thread(target=drain_stdout, daemon=True)\n    stderr_thread.start()\n    stdout_thread.start()\n    try:\n        try:\n            child.stdin.write(spec["stdin"].encode("utf-8"))\n        except BrokenPipeError:\n            pass\n        finally:\n            child.stdin.close()\n        child.wait(timeout=spec["timeout"])\n        code = child.returncode\n        stderr_thread.join()\n        stdout_thread.join()\n        lowered = bytes(stderr_tail).decode("utf-8", "replace").casefold()\n        if code and any(marker in lowered for marker in markers):\n            diagnostic = "SANDBOX_SETUP_CONFIG_ERROR"\n    except subprocess.TimeoutExpired:\n        status = "TIMED_OUT"\n        child.kill()\n        child.wait()\n        if spec.get("budget_accounting"):\n            code = child.returncode\n        stderr_thread.join()\n        stdout_thread.join()\nexcept Exception:\n    status = "FAILED"\nvalue = {"pid": pid, "launch_nonce": nonce, "status": status,\n         "returncode": code, "terminal": True}\nif spec.get("budget_accounting"):\n    transport = SimpleNamespace(returncode=code, stdout_eof=stdout_finished,\n        stdout_read_error=stdout_read_error, completion_error=status == "FAILED")\n    value["actual_tokens"] = usage_tokens if codex_usage_complete(transport,\n        usage_complete=usage_seen and usage_known and not usage_unfinished and not usage_open) else None\n    value["lower_bound_tokens"] = usage_tokens if 0 <= usage_tokens <= 2**63 - 1 else None\nif session_id is not None:\n    value["session_id"] = session_id\nif diagnostic is not None:\n    value["diagnostic"] = diagnostic\n    value["config_source"] = spec["config_source"]\ndurable(proof, value)\npublish_startup(value)\n'
	_WATCHER = inspect.getsource(codex_usage_complete) + _WATCHER

	def run(self, argv, *, cwd, env, timeout, max_bytes, stdin=None):
		_require(stdin is None or isinstance(stdin, str), 'External command stdin is invalid')
		input_bytes = None if stdin is None else stdin.encode('utf-8')
		_require(input_bytes is None or len(input_bytes) <= 2 * MAX_OUTPUT, 'External command stdin exceeded its byte bound')
		try:
			result = require_current_admission(None, None, effect=lambda: subprocess.run(argv, cwd=str(cwd), env=env, shell=False,
				stdin=subprocess.DEVNULL if input_bytes is None else None, input=input_bytes,
				capture_output=True, timeout=timeout))
		except (OSError, subprocess.TimeoutExpired) as exc:
			raise ValidationError('External command failed or timed out') from exc
		if result.returncode != 0:
			raise ValidationError('External command returned a non-zero exit')
		if len(result.stdout) > max_bytes or len(result.stderr) > max_bytes:
			raise ValidationError('External command output exceeded its byte bound')
		try:
			return result.stdout.decode('utf-8', 'strict')
		except UnicodeDecodeError as exc:
			raise ValidationError('External command output was not UTF-8') from exc

	def merge_file(self, current, base, other, *, union=False):
		"""Run Git's bounded three-way file merge without touching a repository."""
		_require(all((isinstance(value, bytes) and len(value) <= MAX_OUTPUT
					  for value in (current, base, other))), 'Overlap merge inputs exceed their byte bound')
		# Git rejects binary inputs with exit 255 instead of reporting a
		# conflict. Preserve that genuine conflict for the sync writer; when
		# resolving, its one-path commit deterministically copies the left
		# head (``other``) onto the target/right head.
		if any((b'\0' in value for value in (current, base, other))):
			return {'status': 'CONFLICT', 'content': other if union else b''}
		with tempfile.TemporaryDirectory(prefix='awf-overlap-merge-') as directory:
			paths = [Path(directory) / name for name in ('current', 'base', 'other')]
			for path, value in zip(paths, (current, base, other)):
				path.write_bytes(value)
			argv = ['git', 'merge-file', '--stdout']
			if union:
				argv.append('--union')
			argv.extend((str(path) for path in paths))
			try:
				result = require_current_admission(None, None, effect=lambda: subprocess.run(argv, cwd=directory, env=_safe_env(*self._credential_envs), shell=False,
								capture_output=True, timeout=30))
			except (OSError, subprocess.TimeoutExpired) as exc:
				raise ValidationError('Three-way overlap merge failed or timed out') from exc
		_require(result.returncode in {0, 1}, 'Three-way overlap merge could not evaluate the bound file versions')
		_require(len(result.stdout) <= MAX_OUTPUT and len(result.stderr) <= MAX_OUTPUT,
				 'Three-way overlap merge output exceeded its byte bound')
		return {'status': 'MERGEABLE' if result.returncode == 0 else 'CONFLICT',
				'content': result.stdout}

	def launch(self, argv, *, cwd, env, timeout, stdin, handoff_path, terminal_proof_path, launch_nonce):
		# The handoff uses dispatch.handoff.json, beside dispatch.json.
		budget_path = Path(handoff_path).with_name(Path(handoff_path).name.removesuffix('.handoff.json') + '.json')
		admission = _read_record(budget_path).get('budget_admission') if budget_path.is_file() else None
		if admission is not None and admission.get('limiter_plan'):
			from agentic.providers.codex_subprocess_limiter import enrolled_limiter
			limiter = enrolled_limiter(self, admission['binding'], cwd)
			_require(limiter is not None and tuple(argv[:len(limiter.command)]) == limiter.command,
				'Budget launch executable changed')
			argv = [*limiter.command, *require_current_admission(None, None, effect=lambda: limiter.launch(admission['limiter_plan'],
				argv=list(argv[len(limiter.command):]), cwd=cwd))]
		_write_record(Path(handoff_path), {'launch_nonce': launch_nonce, 'status': 'STARTING'})
		spec_path = Path(handoff_path).with_suffix('.launch.json')
		terminal_path = Path(terminal_proof_path)
		startup_path = terminal_path.with_name(terminal_path.name.removesuffix('.terminal.json') + '.startup.json')
		budget_record = Path(handoff_path).with_name(Path(handoff_path).name.removesuffix('.handoff.json') + '.json')
		accounting = budget_record.is_file() and _read_record(budget_record).get('budget_admission') is not None
		spec = {'budget_accounting': accounting, 'argv': list(argv), 'cwd': str(cwd), 'env': dict(env), 'stdin': stdin, 'timeout': timeout, 'max_output_bytes': MAX_OUTPUT, 'max_stderr_bytes': MAX_OUTPUT, 'config_source': _CODEX_CONFIG_SOURCE, 'launch_nonce': launch_nonce, 'handoff_path': str(handoff_path), 'startup_proof_path': str(startup_path), 'terminal_proof_path': str(terminal_proof_path)}
		if admission and admission.get('limiter_plan'):
			spec['budget_enforcement'] = True
		_write_record(spec_path, spec)
		watcher_executable = getattr(sys, '_base_executable', sys.executable) if os.name == 'nt' else sys.executable
		try:
			process = require_current_admission(None, None, effect=lambda: subprocess.Popen([watcher_executable, '-B', '-c', self._WATCHER, str(spec_path)], cwd=str(cwd), env=env, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
		except OSError as exc:
			raise ValidationError('Codex detached launch failed') from exc
		_require(type(process.pid) is int and process.pid > 0, 'Codex detached launch returned no process identity')
		handoff = {'pid': process.pid, 'launch_nonce': launch_nonce, 'status': 'LAUNCHED'}
		# Popen has already established the watcher identity, so persist it
		# without depending on child scheduling. The watcher makes the same
		# write on entry to preserve recovery if the parent stops first.
		_write_record(Path(handoff_path), handoff)
		self._processes[handoff['pid']] = process
		return {'pid': handoff['pid'], 'launch_nonce': launch_nonce, 'handoff_path': str(handoff_path), 'startup_proof_path': str(startup_path), 'terminal_proof_path': str(terminal_proof_path), 'status': 'LAUNCHED'}

	def observe(self, record, *, timeout):
		pid = record.get('pid')
		if not isinstance(pid, int) or pid <= 0:
			raise ValidationError('Detached run record has no process identity')
		proof_path = record.get('terminal_proof_path')
		_require(isinstance(proof_path, str), 'Detached run has no terminal-proof path')
		proof = Path(proof_path)
		if not proof.is_file() and self._processes.get(pid) is None:
			raise ValidationError('Detached Codex terminal outcome was not proven')
		deadline = time.monotonic() + timeout + 2
		while not proof.is_file() and time.monotonic() <= deadline:
			process = self._processes.get(pid)
			if process is not None:
				process.poll()
			time.sleep(0.01)
		if not proof.is_file():
			if self._processes.get(pid) is None:
				raise ValidationError('Detached Codex terminal outcome was not proven')
			raise ValidationError('Detached Codex run timed out before durable terminal proof')
		process = self._processes.pop(pid, None)
		if process is not None:
			try:
				process.wait(timeout=2)
			except subprocess.TimeoutExpired:
				pass
		value = _read_record(proof)
		_require(value.get('pid') == pid and value.get('launch_nonce') == record.get('launch_nonce'), 'Detached terminal proof is bound to a different process')
		failed = value.get('terminal') is True and (
			value.get('status') in {'FAILED', 'TIMED_OUT'} or
			value.get('status') == 'COMPLETED' and type(value.get('returncode')) is int and value['returncode'] != 0)
		if failed:
			message = (_CODEX_SANDBOX_ERROR if value.get('diagnostic') == 'SANDBOX_SETUP_CONFIG_ERROR' else
				'Detached Codex run timed out' if value.get('status') == 'TIMED_OUT' else
				'Detached Codex run returned a non-zero exit' if value.get('returncode') is not None else
				'Detached Codex launch failed')
			raise _TerminalRunFailure(message, value)
		if value.get('diagnostic') == 'SANDBOX_SETUP_CONFIG_ERROR':
			raise ValidationError(_CODEX_SANDBOX_ERROR)
		if value.get('status') == 'TIMED_OUT':
			raise ValidationError('Detached Codex run timed out')
		_require(value.get('status') == 'COMPLETED' and value.get('terminal') is True, 'Detached Codex terminal outcome was not proven')
		if value.get('returncode') != 0:
			raise ValidationError('Detached Codex run returned a non-zero exit')
		return value

	def observe_startup(self, record, *, timeout):
		pid = record.get('pid')
		if not isinstance(pid, int) or pid <= 0:
			raise ValidationError('Detached run record has no process identity')
		proof_path = record.get('startup_proof_path')
		_require(isinstance(proof_path, str), 'Detached run has no startup-proof path')
		proof = Path(proof_path)
		process = self._processes.get(pid)
		if not proof.is_file() and process is None:
			raise ValidationError('Detached Codex startup outcome was not proven')
		deadline = time.monotonic() + timeout + 2
		while not proof.is_file() and time.monotonic() <= deadline:
			if process is not None:
				process.poll()
			time.sleep(0.01)
		if not proof.is_file():
			raise ValidationError('Detached Codex startup outcome was not proven')
		value = _read_record(proof)
		_require(value.get('pid') == pid and value.get('launch_nonce') == record.get('launch_nonce'), 'Detached startup proof is bound to a different process')
		if value.get('terminal') is True:
			return self.observe(record, timeout=0)
		if value.get('diagnostic') == 'SANDBOX_SETUP_CONFIG_ERROR':
			if process is not None and hasattr(process, 'wait'):
				try:
					process.wait(timeout=2)
				except subprocess.TimeoutExpired:
					pass
				else:
					self._processes.pop(pid, None)
			raise ValidationError(_CODEX_SANDBOX_ERROR)
		if value.get('status') == 'STARTED' and value.get('terminal') is False:
			return {'status': 'RUNNING', 'terminal': False, 'pid': value['pid'], 'launch_nonce': value['launch_nonce'], 'session_id': value.get('session_id')}
		raise ValidationError('Detached Codex startup outcome was not proven')

	def observe_quiescence(self, record):
		pid = record.get('pid')
		proof_path = record.get('terminal_proof_path')
		_require(isinstance(pid, int) and pid > 0 and isinstance(proof_path, str), 'Detached dispatch has no terminal-proof identity')
		proof = Path(proof_path)
		if proof.is_file():
			return self.observe(record, timeout=0)
		process = self._processes.get(pid)
		if process is not None and process.poll() is None:
			return {'status': 'RUNNING', 'terminal': False, 'pid': pid, 'launch_nonce': record.get('launch_nonce'), 'session_id': record.get('session_id')}
		raise ValidationError('Detached dispatch terminal outcome is unobserved')

class _JiraTimeout(ValidationError):
	pass

class _RefuseRedirects(HTTPRedirectHandler):
	def redirect_request(self, req, fp, code, msg, headers, newurl):
		raise ValidationError('Jira redirects are forbidden') from None

# Keep one injectable opener entry point; never install process-global handlers.
urlopen = build_opener(_RefuseRedirects()).open

class _HttpTransport:

	def request(self, method, url, *, headers, body, timeout, max_bytes):
		request = Request(url, data=body, headers=headers, method=method)
		try:
			with urlopen(request, timeout=timeout) as response:
				status = response.status
				_require(not 300 <= status < 400, 'Jira redirects are forbidden')
				raw = response.read(max_bytes + 1)
		except Exception as exc:
			if isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
				raise _JiraTimeout('Jira HTTP request timed out') from None
			raise ValidationError('Jira HTTP request failed or timed out; redirects forbidden') from None
		if len(raw) > max_bytes:
			raise ValidationError('Jira response exceeded its byte bound')
		try:
			return (status, raw.decode('utf-8', 'strict'))
		except UnicodeDecodeError as exc:
			raise ValidationError('Jira response was not UTF-8') from None

def _invoke(obj, method, *args, **kwargs):
	function = getattr(obj, method, None)
	_require(callable(function), 'Injected ' + method + ' operation is unavailable')
	try:
		return function(*args, **kwargs)
	except ValidationError:
		raise
	except Exception as exc:
		raise ValidationError('Injected external operation failed or timed out') from exc

def _normalize_command_result(value):
	if isinstance(value, str):
		return value
	if isinstance(value, bytes):
		try:
			return value.decode('utf-8', 'strict')
		except UnicodeDecodeError as exc:
			raise ValidationError('External command output was not UTF-8') from exc
	if isinstance(value, dict):
		if value.get('returncode', 0) != 0:
			raise ValidationError('External command returned a non-zero exit')
		output = value.get('stdout', value.get('output'))
		_require(isinstance(output, (str, bytes)), 'External command output is missing')
		return _normalize_command_result(output)
	if isinstance(value, (tuple, list)) and len(value) >= 2:
		if value[0] != 0:
			raise ValidationError('External command returned a non-zero exit')
		return _normalize_command_result(value[1])
	raise ValidationError('External command returned an unparsable result')

def _json_output(value):
	try:
		if isinstance(value, (dict, list)):
			result = value
		else:
			result = json.loads(value)
	except (TypeError, ValueError, json.JSONDecodeError, RecursionError) as exc:
		raise ValidationError('External provider output was not valid JSON') from exc
	_require(isinstance(result, (dict, list)), 'External provider output must be a JSON object or array')
	return result

def _clock_text(clock, value=None):
	value = require_current_admission(None, None, effect=lambda: _invoke(clock, 'now')) if value is None else value
	timestamp(value)
	return value

def _disjoint(first, second):
	first = first.resolve()
	second = second.resolve()
	return first != second and first not in second.parents and (second not in first.parents)

def _private_mode(path, name, maximum):
	if os.name == 'nt':
		return
	try:
		mode = path.stat().st_mode & 511
	except OSError as exc:
		raise ValidationError(name + ' permissions are unavailable') from exc
	_require(mode & ~maximum == 0, name + ' permissions are too broad')

def _single_link(path, name):
	try:
		links = path.stat().st_nlink
	except OSError as exc:
		raise ValidationError(name + ' identity is unavailable') from exc
	_require(links == 1, name + ' must not be hard-linked')

def _managed_codex_config(windows_sandbox):
	return ('approval_policy = "never"\n\n[sandbox_workspace_write]\nnetwork_access = false\n\n[windows]\nsandbox = "' + windows_sandbox + '"\n').encode('utf-8')

def _write_private(path, data):
	temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
	descriptor = None
	try:
		descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
		with os.fdopen(descriptor, 'wb') as stream:
			descriptor = None
			stream.write(data)
			stream.flush()
			os.fsync(stream.fileno())
		os.replace(temporary, path)
	except OSError as exc:
		raise ValidationError('AWF isolated Codex config could not be made durable') from exc
	finally:
		if descriptor is not None:
			os.close(descriptor)
		try:
			temporary.unlink()
		except OSError:
			pass

def _prepare_codex_home(home, windows_sandbox):
	_require(home.is_dir() and (not home.is_symlink()), 'codex.isolated_home must be an existing dedicated directory')
	_private_mode(home, 'codex.isolated_home', 448)
	auth = home / 'auth.json'
	_require(auth.is_file() and (not auth.is_symlink()), 'Codex auth is unavailable in codex.isolated_home/auth.json')
	_single_link(auth, 'Codex isolated auth')
	_private_mode(auth, 'Codex isolated auth', 384)
	try:
		with auth.open('rb') as stream:
			_require(bool(stream.read(1)), 'Codex isolated auth is empty')
	except OSError as exc:
		raise ValidationError('Codex isolated auth is unreadable') from exc
	expected = _managed_codex_config(windows_sandbox)
	config_path = home / 'config.toml'
	if config_path.exists():
		_require(config_path.is_file() and (not config_path.is_symlink()), 'AWF isolated Codex config source is not a regular file')
		_single_link(config_path, 'AWF isolated Codex config source')
		try:
			actual = config_path.read_bytes()
		except OSError as exc:
			raise ValidationError('AWF isolated Codex config source is unreadable') from exc
		_require(actual == expected, 'AWF isolated Codex config source contains non-AWF settings')
	else:
		_write_private(config_path, expected)
	_private_mode(config_path, 'AWF isolated Codex config', 384)

def _sandbox_setup_failure(value):
	lowered = str(value).casefold()
	return any((marker in lowered for marker in ('setup refresh had errors', 'helper_unknown_error', 'os error 32', 'winerror 32', 'invalid transport', 'being used by another process', 'codex sandbox setup failed')))

def _sha256_file(path):
	try:
		digest = sha256(path.read_bytes())
	except (OSError, ValueError) as exc:
		raise ValidationError('Pinned executable is unreadable') from exc
	return digest

def _executable(value, name):
	_require(isinstance(value, dict) and set(value) == {'path', 'sha256'}, name + ' must contain only path and sha256')
	path = _absolute(value['path'], name + '.path')
	_require(re.fullmatch('[0-9a-f]{64}', value['sha256']) is not None, name + '.sha256 must be a lowercase SHA-256')
	_require(path.suffix.lower() not in {'.cmd', '.bat', '.ps1', '.sh'}, name + ' must pin a native executable')
	return {'path': path, 'sha256': value['sha256']}

def _verify_executable(item):
	_require(item['path'].is_file(), 'Pinned executable is missing')
	_require(_sha256_file(item['path']) == item['sha256'], 'Pinned executable hash mismatch')

def _read_record(path):
	try:
		with path.open('rb') as stream:
			raw = require_record_bytes(stream.read(MAX_OUTPUT + 1))
		value = json.loads(raw.decode('utf-8'))
	except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
		raise ValidationError('Detached run record is unavailable or invalid') from exc
	_require(isinstance(value, dict), 'Detached run record is not an object')
	return value

def _write_record(path, value):
	data = require_record_bytes(canonical(value) + b'\n')
	temporary = path.with_suffix('.tmp')
	try:
		temporary.write_bytes(data)
		os.replace(temporary, path)
	except OSError as exc:
		raise ValidationError('Detached run record could not be made durable') from exc

def _validated_dispatch_payload(payload, *, observation=False):
	_require(isinstance(payload, dict), 'Dispatch payload is missing')
	_require(payload.get('dispatch_schema_version') == 2, 'Legacy or unsupported dispatch payload version is refused')
	required = {'dispatch_schema_version', 'dispatch_id', 'stream', 'ticket', 'exact_tuple', 'dispatch_nonce', 'prepared_at', 'begun_at', 'paths', 'actor', 'next_action', 'role', 'lifecycle_stage', 'lane_start_waivers'}
	_require(required <= set(payload), 'Dispatch payload is incomplete')
	allowed = required | {'worktree', 'overlap_sync_evidence', 'codex_skill_selection', 'coding_standards_admission'}
	if observation:
		allowed |= {'reconcile_nonce', 'reconcile_at', 'terminal_observation'}
	_require(set(payload) <= allowed, 'Dispatch payload has unknown or legacy fields')
	_require(isinstance(payload['lane_start_waivers'], list) and payload['lane_start_waivers'] == sorted(payload['lane_start_waivers']) and len(payload['lane_start_waivers']) == len(set(payload['lane_start_waivers'])) and all((isinstance(item, str) and re.fullmatch('[0-9a-f]{64}', item) for item in payload['lane_start_waivers'])), 'Dispatch lane-start waiver binding is malformed')
	if observation:
		_require(('reconcile_nonce' in payload) == ('reconcile_at' in payload), 'Dispatch reconciliation identity is partial')
	return payload

def _record_receipt(payload, observed_at, session_id, dispatch_state, *, reconcile=False):
	fields = ['dispatch_schema_version', 'dispatch_id', 'stream', 'ticket', 'exact_tuple', 'dispatch_nonce', 'prepared_at', 'begun_at', 'role', 'lifecycle_stage', 'lane_start_waivers']
	if reconcile:
		fields += ['reconcile_nonce', 'reconcile_at']
	result = {key: payload[key] for key in fields}
	result.update(status='ACCEPTED', dispatch_state=dispatch_state, terminal=dispatch_state == 'TERMINAL', observed_at=observed_at, session_id=session_id)
	return result

def _worktree(root, candidate):
	root = root.resolve()
	_require(root.is_absolute() and root.is_dir(), 'Declared Codex worktree root is unavailable')
	path = (root if candidate is None else _absolute(candidate, 'worktree')).resolve()
	_require(path == root or root in path.parents, 'Codex worktree is outside the declared root')
	_require(path.is_dir(), 'Codex worktree is unavailable')
	return path

def _blocked_ticket_record(record, parsed, role, stage, reason):
	ticket = parsed.get('ticket') if isinstance(parsed, dict) else None
	if not isinstance(ticket, str) or not ticket.strip() or len(ticket) > 256 or any((ord(char) < 32 for char in ticket)):
		ticket = 'github-issue-' + str(record['number'])
	return {'ticket': ticket, 'priority': record['number'], 'disposition': 'BLOCKED', 'actor': 'controller', 'reason': 'Malformed ticket record: ' + reason, 'next_action': 'Correct the named ticket record without granting authority in its body', 'resume_trigger': 'a fresh authenticated inventory contains a valid ticket record', 'paths': [], 'dependencies_satisfied': False, 'budget_available': False, 'cap_available': False, 'review_independent': False, 'exact_tuple': fingerprint('controller-malformed-ticket', {'provider_id': record['id'], 'provider_node_id': record['node_id'], 'body_sha256': hashlib.sha256(str(record.get('body')).encode('utf-8')).hexdigest()}), 'activity': 'repair malformed ticket record', 'verification_gate': 'REFUSED', 'reviewer_completion': {'required': 0, 'completed': 0, 'acceptable': 0, 'failed': 0, 'stale': 0, 'outstanding': 0}, 'open_findings': 1, 'jira_status': 'UNOBSERVED', 'dispatch_role': role, 'lifecycle_stage': stage}

def _validate_ticket_records(items):
	_require(isinstance(items, list) and len(items) <= 1000, 'GitHub inventory is not a bounded list')
	result, provider_ids, node_ids, numbers, tickets = ([], set(), set(), set(), set())
	for record in items:
		_require(isinstance(record, dict) and {'id', 'number', 'node_id', 'state', 'labels', 'body'} <= set(record), 'GitHub inventory provider record is missing authenticated identity')
		_require(type(record['id']) is int and record['id'] > 0 and (type(record['number']) is int) and (record['number'] > 0) and isinstance(record['node_id'], str) and record['node_id'].strip() and (record['state'] == 'open') and ('pull_request' not in record), 'GitHub inventory provider identity or lifecycle state is corrupt')
		_require(record['id'] not in provider_ids and record['node_id'] not in node_ids and (record['number'] not in numbers), 'GitHub inventory contains duplicate provider identities')
		provider_ids.add(record['id'])
		node_ids.add(record['node_id'])
		numbers.add(record['number'])
		labels = record['labels']
		_require(isinstance(labels, list) and all((isinstance(label, dict) and isinstance(label.get('name'), str) for label in labels)), 'GitHub inventory provider labels are corrupt')
		stage_labels = [label['name'][len('awf-stage:'):] for label in labels if label['name'].startswith('awf-stage:')]
		_require(len(stage_labels) == 1 and stage_labels[0] in _STAGE_ROLES, 'GitHub inventory lacks one authenticated lifecycle-stage label')
		label_stage = stage_labels[0]
		stage = label_stage.replace('-', '_')
		role = _STAGE_ROLES[label_stage]
		parsed, problem = (None, None)
		if not isinstance(record['body'], str):
			problem = 'issue body is not JSON text'
		else:
			try:
				parsed = json.loads(record['body'])
			except (ValueError, json.JSONDecodeError):
				problem = 'issue body is not valid JSON'
		if problem is None and (not isinstance(parsed, dict) or set(parsed) != _TICKET_BODY_FIELDS):
			body_fields = set(parsed) if isinstance(parsed, dict) else set()
			reserved = sorted(body_fields & {'code_needed', 'dispatch_role', 'lifecycle_stage', 'role'})
			problem = 'forged body authority field(s) ' + ', '.join(reserved) if reserved else 'issue body does not match the ticket data contract'
		if problem is None:
			ticket = {**parsed, 'dispatch_role': role, 'lifecycle_stage': stage}
			try:
				validate_ticket_record(ticket)
			except (ValidationError, TypeError) as exc:
				problem = str(exc)
		if problem is not None:
			ticket = _blocked_ticket_record(record, parsed, role, stage, problem)
		_require(ticket['ticket'] not in tickets, 'GitHub inventory contains duplicate ticket identities')
		tickets.add(ticket['ticket'])
		result.append(ticket)
	return result

def _page_items(response, *, key, page_size):
	_require(isinstance(response, dict) and set(response) <= {key, 'complete', 'next_page'}, 'Paged GitHub response has an invalid shape')
	items = response.get(key)
	_require(isinstance(items, list), 'Paged GitHub response has no item list')
	complete = response.get('complete')
	next_page = response.get('next_page')
	if complete is True:
		_require(next_page is None, 'Complete GitHub response has a next page')
	elif complete is False:
		_require(isinstance(next_page, int) and next_page > 0, 'Incomplete GitHub response has no next page')
	else:
		raise ValidationError('GitHub response did not prove completeness')
	return (items, complete is True, next_page)

def _append_page(path, page_number, page_size):
	path = re.sub('([?&])per_page=[^&]*', '\\1', path)
	separator = '&' if '?' in path else '?'
	return path + separator + 'page=' + str(page_number) + '&per_page=' + str(page_size)

def _build(config):
	_require(isinstance(config, dict), 'Reference adapter configuration must be an object')
	for key in ('codex', 'github', 'jira', 'outbox'):
		_require(isinstance(config.get(key), dict), 'Reference adapter configuration is missing ' + key)
	codex = config['codex']
	_require(set(codex) >= {'executable', 'roles', 'isolated_home', 'windows_sandbox', 'worktree_root', 'run_record_directory'}, 'Codex adapter configuration is incomplete')
	codex_executable = _executable(codex['executable'], 'codex.executable')
	worktree_root = _absolute(codex['worktree_root'], 'codex.worktree_root')
	from agentic.coding_standards_host import AdmissionDriver, require_current_admission
	# The checkout container is not a project root. Dispatch/recovery binds
	# the validated checkout before any run effect; unbound provider reads
	# have no project admission to inherit from that container.
	admission_driver = AdmissionDriver(None, config, registration_key='_standards_host')
	dispatch_drivers = {}

	def dispatch_admission_driver(dispatch_id, worktree):
		# Each run keeps its own trusted root and observation. The live config
		# still supplies identity and registration at every effect boundary.
		if dispatch_id not in dispatch_drivers:
			dispatch_drivers[dispatch_id] = AdmissionDriver(worktree, config, registration_key='_standards_host')
		driver = dispatch_drivers[dispatch_id]
		_require(driver.root == worktree, 'CODING_STANDARDS_READ_REPLAY')
		return driver

	record_dir = _absolute(codex['run_record_directory'], 'codex.run_record_directory')
	isolated_home = _absolute(codex['isolated_home'], 'codex.isolated_home').resolve()
	windows_sandbox = _text(codex['windows_sandbox'], 'codex.windows_sandbox')
	_require(windows_sandbox in {'elevated', 'unelevated'}, 'codex.windows_sandbox is forbidden')
	_require(record_dir != worktree_root and worktree_root not in record_dir.parents, 'codex.run_record_directory must be outside codex.worktree_root')
	_require(_disjoint(isolated_home, worktree_root) and _disjoint(isolated_home, record_dir), 'codex.isolated_home must be outside worktrees and run records')
	_require(isolated_home != (Path.home() / '.codex').resolve(), 'codex.isolated_home must not be the user Codex home')
	roles = codex['roles']
	_require(isinstance(roles, dict) and set(roles) == {'writer', 'critic'}, 'Codex roles must define writer and critic')
	role_config = {}
	for role in ('writer', 'critic'):
		value = roles[role]
		_require(isinstance(value, dict) and set(value) == {'model', 'reasoning_effort', 'sandbox'}, 'Codex role configuration is incomplete')
		model = _text(value['model'], role + '.model')
		effort = _text(value['reasoning_effort'], role + '.reasoning_effort')
		sandbox = _text(value['sandbox'], role + '.sandbox')
		_require(sandbox in {'read-only', 'workspace-write'}, role + '.sandbox is forbidden')
		if role == 'critic':
			_require(sandbox == 'read-only', 'Critic sandbox must be read-only')
		role_config[role] = {'model': model, 'reasoning_effort': effort, 'sandbox': sandbox}
	timeout = codex.get('timeout_seconds', 900)
	_require(type(timeout) is int and 1 <= timeout <= 86400, 'Codex timeout is invalid')
	github = config['github']
	required_github = {'host', 'repository', 'repository_id', 'project_id', 'scope_sha256', 'base_branch', 'branch_pattern', 'expected_actor_id', 'auth_profile', 'executable'}
	_require(required_github <= set(github), 'GitHub adapter configuration is incomplete')
	_require(github['host'] == 'https://github.com', 'Only github.com is supported')
	_require(isinstance(github['repository_id'], int) and github['repository_id'] > 0, 'GitHub repository_id must be positive')
	_require(isinstance(github['expected_actor_id'], int) and github['expected_actor_id'] > 0, 'GitHub expected_actor_id must be positive')
	_text(github['auth_profile'], 'github.auth_profile')
	_text(github['repository'], 'github.repository')
	_text(github['project_id'], 'github.project_id')
	_require(re.fullmatch('[0-9a-f]{64}', github['scope_sha256']) is not None, 'github.scope_sha256 must be a lowercase SHA-256')
	_text(github['base_branch'], 'github.base_branch')
	_text(github['branch_pattern'], 'github.branch_pattern')
	gh_executable = _executable(github['executable'], 'github.executable')
	gh_page_size = github.get('page_size', 100)
	_require(type(gh_page_size) is int and 1 <= gh_page_size <= 100, 'GitHub page_size is invalid')
	jira = config['jira']
	required_jira = {'enabled', 'cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id', 'token_env', 'credential_type', 'merged_status_id', 'merged_transition_id'}
	_require(required_jira <= set(jira), 'Jira adapter configuration is incomplete')
	_require(type(jira['enabled']) is bool, 'jira.enabled must be boolean')
	for key in ('cloud_id', 'site', 'provider_project_id', 'project_key', 'controller_actor_id', 'merged_status_id', 'merged_transition_id'):
		_text(jira[key], 'jira.' + key)
	token_env = jira['token_env']
	_require(isinstance(token_env, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,127}', token_env) and (token_env not in {'GH_TOKEN', 'GITHUB_TOKEN'}), 'jira.token_env is invalid')
	credential_type = jira['credential_type']
	_require(isinstance(credential_type, str) and credential_type in {'oauth', 'scoped_api_token', 'unscoped_api_token'}, 'jira.credential_type is unsupported')
	email_env = jira.get('email_env')
	if credential_type == 'oauth':
		_require('email_env' not in jira, 'OAuth must not configure an email credential')
	else:
		_require(isinstance(email_env, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,127}', email_env) and
			email_env not in {token_env, 'GH_TOKEN', 'GITHUB_TOKEN'}, 'jira.email_env is missing or invalid')
	site = jira['site']
	try:
		origin = urlsplit(site)
		port = origin.port
	except ValueError:
		raise ValidationError('jira.site must be a credential-free HTTPS origin') from None
	_require(origin.scheme == 'https' and origin.netloc and origin.hostname and not origin.path and
		not any(char in site for char in '@?#\\') and not any(char.isspace() for char in site) and
		origin.username is None and (port is None or 1 <= port <= 65535),
		'jira.site must be a credential-free HTTPS origin without path, query or fragment')
	rest_base = site if credential_type == 'unscoped_api_token' else 'https://api.atlassian.com/ex/jira/' + quote(jira['cloud_id'], safe='')
	page_size = jira.get('page_size', MAX_JIRA_PAGE)
	_require(type(page_size) is int and 1 <= page_size <= MAX_JIRA_PAGE, 'Jira page_size is invalid')
	outbox = config['outbox']
	_require(set(outbox) == {'directory'}, 'outbox configuration must contain only directory')
	outbox_dir = _absolute(outbox['directory'], 'outbox.directory')
	_require(outbox_dir != worktree_root and worktree_root not in outbox_dir.parents, 'outbox.directory must be outside codex.worktree_root')
	_require(_disjoint(isolated_home, outbox_dir), 'codex.isolated_home must be outside the outbox')
	default_runner = config.get('_runner') is None
	runner = config.get('_runner') or _SubprocessRunner((token_env, email_env), record_dir=record_dir)
	http = config.get('_http_transport') or _HttpTransport()
	clock = config.get('_clock') or _Clock()
	_require(callable(getattr(clock, 'now', None)) and callable(getattr(clock, 'monotonic', None)), 'Clock injection is incomplete')

	budgeting = None
	usage_services = None

	def configure_usage(operating, **_context):
		nonlocal usage_services
		from agentic.reporting.usage_live import configure_usage_services
		from agentic.reporting.usage_factory import build_usage_services
		def identity():
			accepted = require_current_admission(None, admission_driver, effect=lambda: jira_scope_config())
			return dict(project_id=accepted['project']['id'], repository_id=str(accepted['github']['repository_id']),
				tenant_id=accepted['jira']['cloud_id'])
		roots = (worktree_root, *_context.get('worktree_roots', ()),
			*([_context['repository_root']] if _context.get('repository_root') is not None else []),
			*(budgeting.worktree_roots if budgeting is not None else ()))
		usage_services = configure_usage_services(operating,
			(lambda: config['_usage_services']) if config.get('_usage_services') is not None else
			lambda: build_usage_services(config.get('usage'), operating, clock=lambda: _clock_text(clock),
				worktree_roots=roots, identity=identity, jira_enabled=jira['enabled'], verify_creation=verify_usage_creation))
		if usage_services is not None:
			if budgeting is not None and budgeting.database is not None:
				_require(Path(usage_services.ledger).resolve() == budgeting.database.path.resolve()
					and Path(usage_services.enrollments).resolve() == budgeting.registry.path.resolve(), 'USAGE_CANONICAL_LEDGER_MISMATCH')
			usage_services.observe_assignee = observe_usage_assignee
			usage_services.verify_assignee = verify_usage_assignee
		return usage_services

	def verify_usage_creation(request):
		receipt = request['receipt']
		value = read_planning_evidence('usage-creation', receipt['evidence_id'])
		_require(value['receipt'] == {k: v for k, v in receipt.items() if k != 'evidence_id'},
			'USAGE_CREATION_EVIDENCE_MISMATCH')
		return dict(status='VERIFIED', request=deepcopy(request), evidence_id=receipt['evidence_id'])

	def create_ticket(request):
		"""Explicit controller creation; prepare before POST, bind observed receipt.

		A durable intent fences uncertain provider outcomes. Never repeat a POST
		after failure/timeout; restore its response/readback before reconciliation.
		Reporting OFF uses the same creation response and no usage store/source.
		"""
		from agentic.reporting.usage_contracts import closed, record_digest, validate_estimate, validate_membership
		closed(request, {'operation_id', 'fields', 'preparation'})
		_text(request['operation_id'], 'Ticket creation operation', maximum=256)
		policy = require_current_admission(None, admission_driver, effect=lambda: jira_scope_config())
		_require(jira['enabled'] is True and policy['jira']['enabled'] is True, 'JIRA_DISABLED')
		from agentic.provider_identity import require_jira_write_identity
		require_jira_write_identity(policy, require_current_admission(None, admission_driver, effect=lambda: provider_identity()))
		fields = request['fields']
		_require(isinstance(fields, dict) and {'project', 'issuetype', 'summary'} <= set(fields)
			<= {'project', 'issuetype', 'summary', 'description', 'labels', 'components', 'parent', 'assignee', 'timetracking'},
			'Ticket creation fields are invalid')
		_require(fields['project'] == {'id': jira['provider_project_id']} and fields['issuetype'] == {'name': 'Task'},
			'Ticket creation requires the accepted project and a leaf Task')
		_text(fields['summary'], 'Ticket creation summary')
		# Admit the requested fields under the existing selectors before POST.
		# This is an intent check, not an observation of a nonexistent issue.
		# Actual provider scope is checked again before binding its receipt.
		selectors = policy['jira']['scope']
		_require(not selectors['additional_jql'], 'Ticket creation requires qualified additional-JQL scope evidence')
		labels, components = fields.get('labels', []), fields.get('components', [])
		_require(isinstance(labels, list) and isinstance(components, list), 'Ticket creation selectors are invalid')
		for label in labels:
			_text(label, 'Ticket creation label', maximum=256)
		_require(len(labels) == len(set(labels)), 'Ticket creation labels are duplicated')
		component_ids = []
		for component in components:
			_require(isinstance(component, dict) and set(component) == {'id'}, 'Ticket creation component needs an ID')
			component_ids.append(_text(component['id'], 'Ticket creation component ID', maximum=256))
		_require(len(component_ids) == len(set(component_ids)), 'Ticket creation components are duplicated')
		epics, seen = [], set()
		parent = fields.get('parent') if selectors['included_epics'] and not selectors['allow_entire_project'] else None
		for _ in range(16):
			if parent is None:
				break
			_require(isinstance(parent, dict) and set(parent) == {'key'} and isinstance(parent['key'], str)
				and re.fullmatch(re.escape(jira['project_key']) + r'-[1-9][0-9]*', parent['key'])
				and parent['key'] not in seen, 'Ticket creation parent scope is invalid')
			key = parent['key']
			seen.add(key)
			ancestor = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(key, safe='') + '?fields=project,parent,issuetype'))
			data = ancestor.get('fields', {})
			_require(ancestor.get('key') == key and isinstance(ancestor.get('id'), str)
				and data.get('project', {}).get('id') == jira['provider_project_id']
				and data['project'].get('key') == jira['project_key'], 'Ticket creation parent belongs to another project')
			kind = data.get('issuetype', {})
			_require(isinstance(kind, dict) and isinstance(kind.get('name'), str), 'Ticket creation parent type is unavailable')
			if kind.get('hierarchyLevel') == 1 or kind['name'].casefold() == 'epic':
				epics.append(key)
				break
			parent = data.get('parent')
		else:
			raise ValidationError('Ticket creation ancestry exceeded its 16-issue bound')
		from agentic.policy import inside_scope
		_require(inside_scope(dict(project_key=jira['project_key'], epic_ids=epics, labels=labels,
			component_ids=component_ids), policy), 'Ticket creation scope is not admitted')
		path = record_dir / ('ticket-create-' + record_digest(request['operation_id']) + '.json')
		digest = record_digest(request)
		if path.exists():
			old = _read_record(path)
			_require(old['request_digest'] == digest, 'Ticket creation retry differs from retained intent')
			_require(old['status'] == 'OBSERVED', 'Ticket creation outcome unknown; reconcile without another POST')
			if usage_services is not None and old.get('usage_receipt') is not None:
				usage_services.creation.bind(old['usage_receipt'])
			return old['response']
		prepared = None
		if usage_services is not None:
			arguments = deepcopy(request['preparation'])
			closed(arguments, {'estimate', 'membership', 'made_at'})
			estimate = validate_estimate(arguments['estimate'])
			validate_membership(arguments['membership'])
			_require(estimate['scope']['creation_id'] == request['operation_id']
				and estimate['scope']['project_id'] == policy['project']['id']
				and estimate['scope']['repository_id'] == str(policy['github']['repository_id'])
				and estimate['scope']['tenant_id'] == jira['cloud_id'], 'USAGE_CREATION_SCOPE')
			arguments['samples'] = usage_services.measured_samples()
			prepared = usage_services.creation.prepare(**arguments)
		try:
			fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
			with os.fdopen(fd, 'wb') as stream:
				stream.write(canonical(dict(status='INTENT', request_digest=digest)) + b'\n')
				stream.flush()
				os.fsync(stream.fileno())
		except FileExistsError:
			raise ValidationError('Ticket creation intent already exists; reconcile without another POST') from None
		response = require_current_admission(None, admission_driver, effect=lambda: jira_json('POST', '/rest/api/3/issue', dict(fields=fields)))
		_require(isinstance(response, dict) and isinstance(response.get('id'), str)
			and isinstance(response.get('key'), str) and re.fullmatch(re.escape(jira['project_key']) + r'-[1-9][0-9]*', response['key']),
			'Ticket creation response identity is unavailable')
		# Retain the returned identity before readback: unknown outcomes never
		# cause a duplicate creation on retry.
		_write_record(path, dict(status='CREATED', request_digest=digest, response=response))
		observed = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(response['key'], safe='') + '?fields=project,created'))
		_require(observed.get('id') == response['id'] and observed.get('key') == response['key']
			and observed.get('fields', {}).get('project', {}).get('id') == jira['provider_project_id'],
			'Ticket creation readback differs from response')
		_require(require_current_admission(None, admission_driver, effect=lambda: observe_issue_policy(response['key']))['issue_type'] == 'LEAF', 'Ticket creation readback is not a leaf issue')
		receipt = None
		if prepared is not None:
			scope = dict(prepared['estimate']['scope'], issue_id=response['id'], ticket_id=response['key'])
			created_at = jira_timestamp(observed['fields']['created']).isoformat().replace('+00:00', 'Z')
			receipt = dict(kind='ticket_created', version=1, creation_id=request['operation_id'],
				preparation_digest=record_digest(prepared), scope=scope, created_at=created_at, observed_at=_clock_text(clock))
			evidence_id, _digest = retain_planning_evidence('usage-creation', dict(kind='usage-creation', receipt=receipt))
			receipt['evidence_id'] = evidence_id
		_write_record(path, dict(status='OBSERVED', request_digest=digest, response=response, usage_receipt=receipt))
		if receipt is not None:
			usage_services.creation.bind(receipt)
		return response

	def configure_budgeting(context=None, *, path=None, governance=None, operating=None, repository_root=None, worktree_roots=(), legacy_store=None):
		nonlocal budgeting, usage_services
		# Every cycle configures budgeting, including OFF transitions. Revoke
		# the prior cycle usage port before any possible new dispatch.
		usage_services = None
		from agentic.budgeting import ControllerBudgeting
		_require(context is not None or repository_root is not None,
			'Budget construction requires the trusted controller repository root')
		budgeting = context if context is not None else ControllerBudgeting(
			path, governance, operating, runner, repository_root=repository_root,
			worktree_roots=(*worktree_roots, worktree_root),
			legacy_store=legacy_store, credential_envs=(token_env, email_env))
		_require(isinstance(budgeting, ControllerBudgeting), 'Budget context must come from the trusted controller')
		return budgeting

	def complete_run(record, result, *, failed=False):
		"""Settle terminal proof even when identity completion itself refuses."""
		admission = record.get('budget_admission')
		error = None
		try:
			try:
				if budgeting is not None and record.get('operational_binding'):
					budgeting.operations.validate_completion(record['operational_binding'], result.get('session_id'))
			except BaseException:
				failed = True
				raise
			finally:
				if admission is not None:
					_require(budgeting is not None, 'Retained budget admission requires its canonical budget context')
					settlement = budgeting.complete(admission, result, failed=failed)
					_require(settlement['accepted'], 'Budget routing settlement quarantined this dispatch')
		except BaseException as exc:
			error = exc
			failed = True
			raise
		finally:
			try:
				if budgeting is not None and record.get('operational_binding'):
					budgeting.operations.finish(record['operational_binding'], result.get('session_id'), not failed)
			except BaseException:
				failed = True
				if error is None:
					raise
			finally:
				if failed:
					record.update(status='FAILED', terminal_failure=result, observed_at=_clock_text(clock))
					_write_record(record_dir / (record['dispatch_id'] + '.json'), record)

	def admit_run(record, selected):
		"""Shared admission for writers, critics and explicitly unbudgeted probes.

		Operational records are always in record_dir, including OFF failures;
		neither their durability nor recovery admission depends on a ledger.
		"""
		for path in record_dir.glob('*.json'):
			prior = _read_record(path)
			if (prior.get('format') != 'awf-reference-dispatch-2'
					or prior.get('ticket') != record['ticket'] or prior.get('role') != record['role']
					or prior['dispatch_id'] == record['dispatch_id']):
				continue
			if prior.get('status') == 'LAUNCHED' and Path(prior['terminal_proof_path']).is_file():
				try:
					prior_driver = restore_dispatch_admission(prior, prior)
					require_current_admission(None, prior_driver, effect=lambda: observe_run('observe', prior, timeout=0))
				except _TerminalRunFailure:
					prior = _read_record(path)
			if (prior.get('status') == 'FAILED' and not (budgeting is not None
					and budgeting.operational_failure_resolved(prior.get('budget_admission'), prior.get('operational_binding')))):
				raise ValidationError('resolve non-reasoning failure before retry: unknown')
		if budgeting is not None and record['role'] == 'probe':
			budgeting.admit(dict(project_id=budgeting.governance['project']['id'], ticket_id=record['ticket'],
				run_id=record['launch_nonce'], dispatch_id=record['dispatch_id'],
				session_id=record['launch_nonce'], role='critic'), selected, stream=record['stream'], enrolled=False)
		if budgeting is not None and record['role'] in {'writer', 'critic'}:
			binding = {'project_id': budgeting.governance['project']['id'], 'ticket_id': record['ticket'],
				'run_id': record['launch_nonce'], 'dispatch_id': record['dispatch_id'],
				'session_id': record['launch_nonce'], 'role': 'worker' if record['role'] == 'writer' else 'critic'}
			record['operational_binding'] = binding
			_write_record(record_dir / (record['dispatch_id'] + '.json'), record)
			if binding['role'] == 'critic':
				budgeting.operations.worker_contexts(binding)
			admission = budgeting.admit(binding, selected, stream=record['stream'])
			if admission is not None:
				record['budget_admission'] = admission
				_write_record(record_dir / (record['dispatch_id'] + '.json'), record)

		if usage_services is not None and record['role'] in {'writer', 'critic'}:
			try:
				usage_services.start(dict(run_id=record['launch_nonce'], ticket=record['ticket']))
			except Exception:
				# Reporting is observational. Missing start evidence leaves this
				# run unattributed; it cannot strand an admitted dispatch. Retain
				# a fixed diagnostic, never source exceptions or private paths.
				record['usage_start'] = dict(status='UNATTRIBUTED', run_id=record['launch_nonce'],
					reason='USAGE_START_UNAVAILABLE')
				_write_record(record_dir / (record['dispatch_id'] + '.json'), record)

	def observe_run(method, record, **kwargs):
		admission_driver = restore_dispatch_admission(record, record)
		try:
			result = require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, method, record, **kwargs))
			if result.get('terminal') is True and result.get('status') == 'COMPLETED' and result.get('returncode') == 0:
				session_id = result.get('session_id')
				if not (isinstance(session_id, str) and session_id.strip() and len(session_id) <= 512
						and not any(ord(char) < 32 for char in session_id)):
					# Classify before success/settlement in every mode, including
					# restart observation. Terminal usage still belongs to this run.
					raise _TerminalRunFailure('Dispatch startup did not prove an observed session identity', result)
		except _TerminalRunFailure as exc:
			# Failure remains an error to dispatch/recovery, but terminal usage is
			# settled exactly once and the failed outcome survives a host restart.
			complete_run(record, exc.observation, failed=True)
			raise
		binding = record.get('operational_binding')
		if result.get('terminal') is True:
			complete_run(record, result)
		if binding is not None and result.get('session_id') is not None:
			_require(budgeting is not None, 'Operational identity requires its protected project context')
			budgeting.operations.context(binding, result['session_id'])
			if binding['role'] == 'critic':
				contexts = budgeting.operations.worker_contexts(binding)
				if result['session_id'] in {row['context_id'] for row in contexts}:
					budgeting.operations.quarantine(binding, ['host review context is not independent'])
					if result.get('terminal') is True:
						complete_run(record, result)
					raise ValidationError('Dispatch context is not independent of project worker contexts')
		return result

	def observation_evidence():
		value = config.get('observations')
		required = {'accepted_project_config', 'closeout_directory', 'jira_transition_directory'}
		_require(isinstance(value, dict) and set(value) == required, 'Closeout observer evidence is not configured')
		accepted = value['accepted_project_config']
		_require(isinstance(accepted, dict) and set(accepted) == {'path', 'sha256', 'blob_sha', 'acceptance_receipt_id'}, 'Accepted project configuration evidence is incomplete')
		project_path = _absolute(accepted['path'], 'observations.accepted_project_config.path').resolve()
		closeout_directory = _absolute(value['closeout_directory'], 'observations.closeout_directory').resolve()
		jira_directory = _absolute(value['jira_transition_directory'], 'observations.jira_transition_directory').resolve()
		for path, name in ((project_path, 'accepted project configuration'), (closeout_directory, 'closeout evidence'), (jira_directory, 'Jira transition evidence')):
			_require(_disjoint(path, worktree_root), name + ' must be outside codex.worktree_root')
		_require(project_path.is_file(), 'Accepted project configuration evidence is unavailable')
		_require(closeout_directory.is_dir() and jira_directory.is_dir(), 'Closeout observer evidence directories are unavailable')
		_require(re.fullmatch('[0-9a-f]{64}', accepted['sha256']) is not None, 'Accepted project configuration SHA-256 is invalid')
		_require(re.fullmatch('[0-9a-f]{40}', accepted['blob_sha']) is not None, 'Accepted project configuration blob identity is invalid')
		_text(accepted['acceptance_receipt_id'], 'observations.accepted_project_config.acceptance_receipt_id')
		return (accepted, project_path, closeout_directory, jira_directory)

	def evidence_record(directory, record_id, purpose):
		_require(isinstance(record_id, str) and re.fullmatch('[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', record_id) is not None, purpose + ' record identity is invalid')
		path = (directory / (record_id + '.json')).resolve()
		_require(path.parent == directory, purpose + ' record path escaped its evidence directory')
		try:
			raw = path.read_bytes()
			_require(len(raw) <= MAX_OUTPUT, purpose + ' record exceeded its byte bound')
			value = json.loads(raw.decode('utf-8', 'strict'))
		except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
			raise ValidationError(purpose + ' record is unavailable or invalid') from exc
		_require(isinstance(value, dict), purpose + ' record is not an object')
		return value

	def observe_accepted_project_config(request):
		_require(request == {'operation': 'ACCEPTED_PROJECT_CONFIG', 'source_identity': {'kind': 'installed_project_configuration', 'path': '.agentic/PROJECT_CONFIG.yaml'}}, 'Accepted project configuration request is invalid')
		accepted, project_path, _closeout_directory, _jira_directory = observation_evidence()
		try:
			raw = project_path.read_bytes()
			_require(len(raw) <= 8 * 1024 * 1024, 'Accepted project configuration exceeded its byte bound')
			text = raw.decode('utf-8', 'strict')
			_require(not text.startswith('\ufeff'), 'Accepted project configuration must not contain a UTF-8 BOM')
			project_config = load_yaml(raw)
		except (OSError, UnicodeError, ValueError, TypeError) as exc:
			raise ValidationError('Accepted project configuration bytes are unavailable or invalid') from exc
		_require(sha256(raw) == accepted['sha256'], 'Accepted project configuration bytes differ from their reviewed digest')
		_require(isinstance(project_config, dict), 'Accepted project configuration is not an object')
		accepted_github = project_config.get('github', {})
		_require(accepted_github.get('host') == github['host'] and accepted_github.get('repository') == github['repository'] and (accepted_github.get('repository_id') == github['repository_id']) and (accepted_github.get('base_branch') == github['base_branch']), 'Accepted project configuration differs from adapter repository identity')
		from agentic.contracts import Contracts
		from agentic.lifecycle import definition
		from agentic.policy import validate_config
		contracts = Contracts(Path(__file__).resolve().parents[1] / 'schemas')
		from agentic.jira_owner_policy import project_context_available, accepted_policy_root
		options = {'accepted_policy_root': accepted_policy_root()} if project_context_available() else {}
		policy_sha256 = validate_config(project_config, definition(), contracts, **options)
		observed_at = _clock_text(clock)
		return {'observed_at': observed_at, 'result': {'raw_bytes_base64': base64.b64encode(raw).decode('ascii'), 'config_sha256': sha256(raw), 'policy_sha256': policy_sha256, 'path': '.agentic/PROJECT_CONFIG.yaml', 'repository': github['repository'], 'repository_id': github['repository_id'], 'ref': 'refs/heads/' + github['base_branch'], 'blob_sha': accepted['blob_sha'], 'acceptance': {'status': 'ACCEPTED', 'receipt_id': accepted['acceptance_receipt_id'], 'workflow_version': project_config.get('template', {}).get('expected_workflow_version')}}}

	def observe_closeout_record(request):
		required = {'operation', 'provider_identity', 'repository_identity', 'source_identity', 'accepted_policy_sha256', 'record_id', 'record_sha256', 'binding', 'pr_number', 'reviewed_head_sha', 'merge_commit_sha', 'gate_record_id', 'review_record_ids'}
		_require(isinstance(request, dict) and set(request) == required and (request.get('operation') == 'CLOSEOUT_RECORD') and (request.get('source_identity') == 'protected_controller_closeout'), 'Closeout observation request is invalid')
		_accepted, _project_path, closeout_directory, _jira_directory = observation_evidence()
		expected_provider = {'host': github['host'].rstrip('/'), 'repository': github['repository'], 'repository_id': github['repository_id']}
		expected_repository = {'repository': github['repository'], 'repository_id': github['repository_id']}
		_require(request['provider_identity'] == expected_provider and request['repository_identity'] == expected_repository, 'Closeout request differs from adapter repository identity')
		value = evidence_record(closeout_directory, request['record_id'], 'Closeout')
		_require(set(value) == {'record', 'merge_result_id', 'merge_observed_at'}, 'Closeout evidence has a non-closed shape')
		record = value['record']
		_require(isinstance(record, dict) and fingerprint('closeout_record', record) == request['record_sha256'] and (record.get('record_id') == request['record_id']) and (record.get('binding') == request['binding']) and (record.get('binding', {}).get('policy_hash') == request['accepted_policy_sha256']) and (record.get('pr_number') == request['pr_number']) and (record.get('reviewed_head_sha') == request['reviewed_head_sha']) and (record.get('merge_commit_sha') == request['merge_commit_sha']) and (record.get('gate_record_id') == request['gate_record_id']) and (record.get('review_record_ids') == request['review_record_ids']), 'Closeout evidence differs from the exact requested record')
		timestamp(value['merge_observed_at'])
		_text(value['merge_result_id'], 'Closeout merge result identity')
		return {'observed_at': _clock_text(clock), 'result': value}

	def observe_jira_reconciliation(request, *, retained_success=None, retained_owner_closure=None):
		required = {'operation', 'provider_identity', 'source_identity', 'binding', 'issue_id', 'transition_record_id', 'expected_status_id'}
		_require(isinstance(request, dict) and set(request) == required and (request.get('operation') == 'JIRA_RECONCILIATION') and (request.get('source_identity') == 'jira_issue_transition_and_readback'), 'Jira reconciliation observation request is invalid')
		_accepted, _project_path, _closeout_directory, jira_directory = observation_evidence()
		provider = require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		_require(request['provider_identity'] == provider, 'Jira reconciliation request differs from observed provider identity')
		if retained_owner_closure is not None:
			from agentic.continuous_controller import validate_jira_owner_closure
			value = deepcopy(retained_owner_closure)
			validate_jira_owner_closure(value, request, now=_clock_text(clock))
			live = require_current_admission(None, admission_driver, effect=lambda: read_current_status({'issue_id': request['issue_id'], 'jira_provider': provider,
				'owner_closure_status_id': request['expected_status_id']}))['owner_closure']
			_require({key: item for key, item in live.items() if key != 'observed_at'} ==
				{key: item for key, item in value['owner_closure'].items() if key != 'observed_at'},
				'Owner closure differs from the latest actor-bound Jira transition')
			return {'observed_at': live['observed_at'], 'result': value}
		value = evidence_record(jira_directory, request['transition_record_id'], 'Jira transition')
		_require(set(value) == {'record'} and isinstance(value['record'], dict), 'Jira transition evidence has a non-closed shape')
		record = value['record']
		from agentic.continuous_controller import jira_reconciliation_binding_matches
		_require(record.get('record_id') == request['transition_record_id'] and jira_reconciliation_binding_matches(record.get('binding'), request['binding']) and (record.get('binding', {}).get('issue_id') == request['issue_id']) and (record.get('jira_provider') == provider) and (record.get('producer_id') == provider['controller_actor_id']) and (record.get('lifecycle_event') == 'JIRA_RECONCILED') and (record.get('status') == 'SUCCEEDED') and (record.get('to_status_id') == request['expected_status_id']), 'Jira transition evidence differs from the requested reconciliation')
		issue = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(request['issue_id'], safe='') + '?fields=status,updated&expand=changelog'))
		identity_field = 'key' if re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', request['issue_id']) else 'id'
		_require(issue.get(identity_field) == request['issue_id'], 'Jira reconciliation readback returned a different issue')
		current_status = issue.get('fields', {}).get('status', {}).get('id')
		_require(current_status == request['expected_status_id'], 'Jira issue is not currently at the configured terminal status')
		read_back = record.get('read_back')
		_require(isinstance(read_back, dict) and read_back.get('observed_status') == current_status and (read_back.get('observed_actor') == provider['controller_actor_id']) and isinstance(read_back.get('observed_at'), str), 'Jira transition record lacks the matching terminal readback')
		if retained_success is None or jira_attempt_path(record).exists():
			jira_transition_actor(record, issue, timestamp(record['created_at']), timestamp(read_back['observed_at']))
		else:
			# Only the controller's protected-state adoption verifier supplies this
			# argument. It is never read from the provider evidence/request file.
			_require(set(retained_success) == {'record', 'operation', 'readback'} and retained_success['record'] == record,
				'Adopted reconciliation differs from its protected successful operation')
			operation, retained = retained_success['operation'], retained_success['readback']
			_require(isinstance(operation, dict) and operation.get('status') == 'ATTEMPTED'
				and operation.get('operation_id') == record['operation_id']
				and operation.get('issue_id') == request['issue_id'] and operation.get('jira_provider') == provider
				and retained == {'issue_id': request['issue_id'], 'status': current_status,
					'actor': provider['controller_actor_id'], 'observed_at': read_back['observed_at'], 'jira_provider': provider},
				'Adopted reconciliation lacks matching retained write/readback receipts')
			history = jira_status_history(issue)
			_require(history, 'Adopted reconciliation has no provider status history')
			latest = history[-1]
			_require(timestamp(record['created_at']) <= timestamp(operation['observed_at']) <= jira_timestamp(latest['created'])
				<= timestamp(read_back['observed_at']) <= jira_timestamp(issue.get('fields', {}).get('updated'))
				and latest['from'] == record['from_status_id'] and latest['to'] == current_status
				and latest['actor'] == provider['controller_actor_id'],
				'Provider history does not prove the adopted successful reconciliation')

		observed_at = _clock_text(clock)
		_require(timestamp(observed_at) >= timestamp(read_back['observed_at']), 'Jira reconciliation observation predates its protected readback')
		return {'observed_at': observed_at, 'result': value}

	def command(executable, args, *, cwd=None, stdin=None, timeout_override=None):
		_verify_executable(executable)
		argv = [str(executable['path']), *[str(item) for item in args]]
		_require(all((isinstance(item, str) and item for item in argv)), 'External argv is invalid')
		env = _safe_env(token_env, email_env)
		kwargs = {}
		if stdin is not None:
			_require(isinstance(stdin, str) and len(stdin.encode('utf-8')) <= 2 * MAX_OUTPUT, 'External command stdin exceeded its byte bound')
			env['AWF_ADAPTER_STDIN_SHA256'] = hashlib.sha256(stdin.encode('utf-8')).hexdigest()
			kwargs['stdin'] = stdin
		result = require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'run', argv, cwd=cwd or worktree_root, env=env, timeout=timeout if timeout_override is None else timeout_override, max_bytes=MAX_OUTPUT, **kwargs))
		if isinstance(result, (dict, list)):
			return result
		return _normalize_command_result(result)

	def gh_json(path, *, paginate=False):
		_text(path, 'GitHub API path', maximum=2048)
		_require('..' not in path and (not path.startswith('http')), 'GitHub API path is unsafe')
		args = ['api', '--hostname', 'github.com', '--method', 'GET']
		if paginate:
			args += ['--paginate', '--slurp']
		output = require_current_admission(None, admission_driver, effect=lambda: command(gh_executable, [*args, path], timeout_override=MAX_SECONDS if paginate else None))
		return _json_output(output)

	def gh_json_etag(path, *, compare=False):
		_text(path, 'GitHub API path', maximum=2048)
		compare_path = re.fullmatch('repos/' + re.escape(github['repository']) +
								'/compare/[0-9a-f]{40}\\.\\.\\.[0-9a-f]{40}', path) is not None
		_require(not path.startswith('http') and ((compare and compare_path) or (not compare and '..' not in path)),
				 'GitHub API path is unsafe')
		output = require_current_admission(None, admission_driver, effect=lambda: command(gh_executable, ['api', '--hostname', 'github.com', '--method', 'GET', '--include', path]))
		if isinstance(output, dict) and set(output) == {'headers', 'body'}:
			headers, body = (output['headers'], output['body'])
			_require(isinstance(headers, dict), 'GitHub provider headers are malformed')
			lowered = {str(key).casefold(): value for key, value in headers.items()}
			value = _json_output(body)
		else:
			_require(isinstance(output, str), 'GitHub provider response with headers is unavailable')
			normalized = output.replace('\r\n', '\n')
			blocks = normalized.split('\n\n')
			_require(len(blocks) >= 2, 'GitHub provider headers are unavailable')
			header_index = max((index for index, block in enumerate(blocks[:-1]) if block.startswith('HTTP/')))
			header_lines = blocks[header_index].splitlines()[1:]
			lowered = {}
			for line in header_lines:
				if ':' in line:
					key, header_value = line.split(':', 1)
					lowered[key.strip().casefold()] = header_value.strip()
			value = _json_output('\n\n'.join(blocks[header_index + 1:]))
		etag = lowered.get('etag')
		date = lowered.get('date')
		_require(isinstance(etag, str) and etag.strip() and isinstance(date, str), 'GitHub provider Date/ETag freshness proof is missing')
		try:
			provider_date = parsedate_to_datetime(date)
			_require(provider_date.tzinfo is not None, 'GitHub provider Date is not timezone-aware')
			provider_time = provider_date.isoformat().replace('+00:00', 'Z')
			timestamp(provider_time)
		except (TypeError, ValueError, OverflowError) as exc:
			raise ValidationError('GitHub provider Date is invalid') from exc
		return (value, etag, provider_time)

	def github_pages(endpoint, key):
		endpoint = _text(endpoint, 'GitHub endpoint', maximum=2048)
		started = require_current_admission(None, admission_driver, effect=lambda: _invoke(clock, 'monotonic'))
		values, page = ([], 1)
		for _ in range(MAX_PAGES):
			_require(require_current_admission(None, admission_driver, effect=lambda: _invoke(clock, 'monotonic')) - started <= MAX_SECONDS, 'GitHub pagination exceeded its time bound')
			response = require_current_admission(None, admission_driver, effect=lambda: gh_json(_append_page(endpoint, page, gh_page_size), paginate=True))
			if isinstance(response, list):
				_require(len(response) <= MAX_PAGES, 'GitHub pagination exceeded its page bound')
				_require(all((isinstance(part, list) for part in response)), 'GitHub response did not include pagination evidence')
				values = []
				for part in response:
					values.extend(part)
				_require(len(values) <= 10000, 'GitHub observation exceeded its item bound')
				_require(require_current_admission(None, admission_driver, effect=lambda: _invoke(clock, 'monotonic')) - started <= MAX_SECONDS, 'GitHub pagination exceeded its time bound')
				return values
			items, complete, next_page = _page_items(response, key=key, page_size=gh_page_size)
			values.extend(items)
			_require(len(values) <= 10000, 'GitHub observation exceeded its item bound')
			if complete:
				_require(require_current_admission(None, admission_driver, effect=lambda: _invoke(clock, 'monotonic')) - started <= MAX_SECONDS, 'GitHub pagination exceeded its time bound')
				return values
			page = next_page or page + 1
		raise ValidationError('GitHub pagination did not prove completeness')

	def observe_inventory(controller_now=None):
		repository = require_current_admission(None, admission_driver, effect=lambda: gh_json('repos/' + github['repository']))
		_require(type(repository.get('id')) is int and repository['id'] == github['repository_id'] and (repository.get('full_name', '').casefold() == github['repository'].casefold()), 'GitHub inventory repository identity mismatch')
		inventory_endpoint = github.get('inventory_endpoint', 'repos/' + github['repository'] + '/issues?state=open')
		expected_prefix = 'repos/' + github['repository'] + '/issues'
		_require(inventory_endpoint == expected_prefix or inventory_endpoint.startswith(expected_prefix + '?'), 'GitHub inventory endpoint is outside the configured repository scope')
		records = require_current_admission(None, admission_driver, effect=lambda: github_pages(inventory_endpoint, 'items'))
		tickets = _validate_ticket_records(records)
		binding = {'project_id': github['project_id'], 'repository_id': str(github['repository_id']), 'scope_sha256': github['scope_sha256']}
		observed_at = _clock_text(clock, controller_now)
		result = {'source': 'host_observation', 'observed_at': observed_at, 'binding': binding, 'complete': True, 'inventory_sha256': fingerprint('controller-inventory', {'binding': binding, 'tickets': tickets}), 'tickets': tickets}
		inventory_cache.clear()
		inventory_cache.update(deepcopy(result))
		return result

	inventory_cache = {}

	def observe_replan_trigger(request):
		required = {'comment_id', 'repository_id', 'prior_inventory_sha256', 'next_inventory_sha256', 'nonterminal_dispatch_ids'}
		_require(isinstance(request, dict) and set(request) == required, 'Replan trigger observation request is malformed')
		_require(str(request['repository_id']) == str(github['repository_id']) and request['next_inventory_sha256'] == inventory_cache.get('inventory_sha256'), 'Replan trigger observation is not bound to the authenticated current inventory')
		_require(type(request['comment_id']) is int and request['comment_id'] > 0 and isinstance(request['nonterminal_dispatch_ids'], list) and request['nonterminal_dispatch_ids'] == sorted(request['nonterminal_dispatch_ids']), 'Replan trigger locator or dispatch identities are not canonical')
		comment, comment_etag, provider_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag('repos/' + github['repository'] + '/issues/comments/' + str(request['comment_id'])))
		_require(isinstance(comment, dict), 'GitHub replan trigger comment is malformed')
		return {'source': 'github.com', 'repository_id': github['repository_id'], 'provider_observed_at': provider_time, 'observation_etag': comment_etag, 'comment': {'id': comment.get('id'), 'node_id': comment.get('node_id'), 'actor_id': comment.get('user', {}).get('id'), 'actor_login': comment.get('user', {}).get('login'), 'author_association': comment.get('author_association'), 'created_at': comment.get('created_at'), 'updated_at': comment.get('updated_at'), 'body': comment.get('body'), 'etag': comment_etag, 'provider_observed_at': provider_time}}

	def observe_reservations(request):
		_require(isinstance(request, dict) and set(request) == {'repository_id', 'repository_root', 'head_sha', 'tree_sha', 'inventory_sha256', 'observed_at'}, 'Reservation observation request is malformed')
		_require(str(request['repository_id']) == str(github['repository_id']) and re.fullmatch('[0-9a-f]{40}', request['head_sha']) and re.fullmatch('[0-9a-f]{40}', request['tree_sha']), 'Reservation observation request names a foreign or malformed repository tuple')
		_require(inventory_cache.get('binding', {}).get('repository_id') == str(request['repository_id']) and inventory_cache.get('inventory_sha256') == request['inventory_sha256'], 'Parked reservations require the exact current authenticated inventory')
		reservation_root = _absolute(request['repository_root'], 'reservation repository root').resolve(strict=True)
		observed_at = _clock_text(clock)
		result = []
		parked_paths = sorted({path for item in inventory_cache['tickets'] if item.get('disposition') == 'PAUSED_INPUT' for path in item.get('paths', [])})
		if parked_paths:
			parked = {'schema_version': 1, 'kind': 'parked', 'source': 'github.com', 'repository_id': str(request['repository_id']), 'head_sha': request['head_sha'], 'tree_sha': request['tree_sha'], 'artifact_id': fingerprint('controller-parked-inventory', {'inventory_sha256': inventory_cache['inventory_sha256'], 'paths': parked_paths}), 'observed_at': observed_at, 'authenticated': True, 'complete': True, 'paths': parked_paths}
			parked['evidence_sha256'] = fingerprint('controller-reservation-source', parked)
			result.append(parked)
		git_prefix = ['git', '--no-replace-objects', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull, '-c', 'core.quotePath=false', '-C', str(reservation_root)]
		git_env = _safe_env(token_env, email_env)
		git_env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
		changed = require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'run', [*git_prefix, 'diff', '--name-only', '-z', 'HEAD', '--'], cwd=reservation_root, env=git_env, timeout=30, max_bytes=MAX_OUTPUT))
		untracked = require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'run', [*git_prefix, 'ls-files', '--others', '--exclude-standard', '-z'], cwd=reservation_root, env=git_env, timeout=30, max_bytes=MAX_OUTPUT))
		_require(isinstance(changed, str) and isinstance(untracked, str), 'Git reservation observation is not UTF-8 text')
		dirty = sorted(set(name for name in (changed + untracked).split('\x00') if name))
		if dirty:
			diff = {'schema_version': 1, 'kind': 'worktree_diff', 'source': 'git', 'repository_id': str(request['repository_id']), 'head_sha': request['head_sha'], 'tree_sha': request['tree_sha'], 'artifact_id': fingerprint('controller-worktree-diff', {'head_sha': request['head_sha'], 'tree_sha': request['tree_sha'], 'paths': dirty}), 'observed_at': observed_at, 'authenticated': True, 'complete': True, 'paths': dirty}
			diff['evidence_sha256'] = fingerprint('controller-reservation-source', diff)
			result.append(diff)
		envelope = {'schema_version': 1, 'source': 'host_observation', 'repository_id': str(request['repository_id']), 'head_sha': request['head_sha'], 'tree_sha': request['tree_sha'], 'inventory_sha256': request['inventory_sha256'], 'observed_at': observed_at, 'authenticated': True, 'complete': True, 'sources': result}
		envelope['observation_sha256'] = fingerprint('controller-reservation-observation', envelope)
		return envelope

	def observe_publication(item):
		_require(isinstance(item, dict) and isinstance(item.get('ticket'), str), 'Publication observation needs a ticket')
		ticket = item['ticket']
		slug = re.sub('[^a-z0-9]+', '-', ticket.lower()).strip('-')
		branch = github['branch_pattern'].format(ticket=ticket, slug=slug)
		repo = require_current_admission(None, admission_driver, effect=lambda: gh_json('repos/' + github['repository']))
		actor = require_current_admission(None, admission_driver, effect=lambda: gh_json('user'))
		permission = require_current_admission(None, admission_driver, effect=lambda: gh_json('repos/' + github['repository'] + '/collaborators/' + quote(str(actor.get('login')), safe='') + '/permission'))
		auth = _json_output(require_current_admission(None, admission_driver, effect=lambda: command(gh_executable, ['auth', 'status', '--hostname', 'github.com', '--json', 'hosts'])))
		hosts = auth.get('hosts') if isinstance(auth, dict) else None
		_require(isinstance(hosts, dict) and isinstance(hosts.get('github.com'), list), 'GitHub authentication profile observation is incomplete')
		active = [entry for entry in hosts['github.com'] if isinstance(entry, dict) and entry.get('active') is True]
		_require(len(active) == 1, 'GitHub authentication profile is not uniquely observed')
		auth_profile = active[0].get('profile') or active[0].get('login')
		_require(isinstance(auth_profile, str) and auth_profile, 'GitHub authentication profile is missing')
		rules_endpoint = github.get('rules_endpoint', 'repos/' + github['repository'] + '/rulesets?includes_parents=true')
		expected_rules_endpoint = 'repos/' + github['repository'] + '/rulesets'
		folded_rules_endpoint = rules_endpoint.casefold() if isinstance(rules_endpoint, str) else ''
		folded_expected_endpoint = expected_rules_endpoint.casefold()
		_require(folded_rules_endpoint == folded_expected_endpoint or folded_rules_endpoint.startswith(folded_expected_endpoint + '?'), 'GitHub rules endpoint is outside the configured repository scope')
		rulesets = require_current_admission(None, admission_driver, effect=lambda: github_pages(rules_endpoint, 'items'))
		_require(type(repo.get('id')) is int and repo['id'] == github['repository_id'] and (repo.get('full_name', '').casefold() == github['repository'].casefold()), 'GitHub publication repository identity mismatch')
		_require(type(actor.get('id')) is int and isinstance(actor.get('login'), str), 'GitHub actor observation is incomplete')
		permission_name = permission.get('permission')
		allowed = permission_name in {'push', 'maintain', 'admin'}
		ref = 'refs/heads/' + branch
		applicable = []
		for ruleset in rulesets:
			if not isinstance(ruleset, dict) or ruleset.get('enforcement') != 'active':
				continue
			conditions = ruleset.get('conditions', {}).get('ref_name', {})
			includes = conditions.get('include', []) if isinstance(conditions, dict) else []
			excludes = conditions.get('exclude', []) if isinstance(conditions, dict) else []
			_require(isinstance(includes, list) and isinstance(excludes, list), 'GitHub ruleset ref conditions are malformed')
			matches = any((pattern == '~ALL' or (pattern == '~DEFAULT_BRANCH' and ref == 'refs/heads/' + github['base_branch']) or pattern in {branch, ref} or __import__('fnmatch').fnmatchcase(ref, pattern) or __import__('fnmatch').fnmatchcase(branch, pattern) for pattern in includes if isinstance(pattern, str)))
			excluded = any((__import__('fnmatch').fnmatchcase(ref, pattern) or __import__('fnmatch').fnmatchcase(branch, pattern) for pattern in excludes if isinstance(pattern, str)))
			if matches and (not excluded):
				applicable.append(ruleset)
		rules_state = 'ALLOWED' if applicable else 'UNOBSERVED'
		rules_evidence = 'Observed active GitHub ruleset(s) applicable to prospective ' + ref if applicable else 'No complete applicable ruleset observation for prospective ' + ref
		observed_at = _clock_text(clock)
		identity = {'actor_id': actor['id'], 'actor_login': actor['login'], 'auth_profile': auth_profile, 'repository_id': repo['id'], 'repository': github['repository'], 'readable': True, 'protocol': github.get('protocol', 'https'), 'observed_at': observed_at}
		return {'format': 'awf-publication-readiness-1', 'source': 'host_observation', 'host': github['host'], 'observed_at': observed_at, 'ticket': ticket, 'slug': slug, 'branch': branch, 'identity': identity, 'authenticated': True, 'remote_reachable': True, 'rules': {'state': rules_state, 'evidence': rules_evidence}, 'push_permitted': allowed, 'draft_pr_permitted': allowed}

	def observe_overlap_allowance(request, phase):
		from agentic.continuous_controller import overlap_allowance_command
		_require(isinstance(request, dict) and phase in {'PLAN', 'LANE_START'}, 'Overlap allowance observation request is invalid')
		_require(str(request.get('repository_id')) == str(github['repository_id']), 'Overlap allowance request names a foreign repository')
		overlap_allowance_command(request)
		base = 'repos/' + github['repository']
		comment, comment_etag, comment_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/issues/comments/' + str(request['comment_id'])))
		_require(isinstance(comment, dict), 'GitHub overlap approval comment is malformed')
		observed_prs, resource_etags, resource_times = ([], [comment_etag], [comment_time])
		candidates = {}
		for expected in request['pull_requests']:
			slug = re.sub('[^a-z0-9]+', '-', expected['ticket'].lower()).strip('-')
			branch = github['branch_pattern'].format(ticket=expected['ticket'], slug=slug)
			_require(branch not in candidates, 'Overlap allowance ticket branches are not unique')
			candidates[branch] = expected['ticket']
		for expected in request['pull_requests']:
			number = expected['number']
			pr, pr_etag, pr_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/pulls/' + str(number)))
			_require(isinstance(pr, dict) and type(pr.get('number')) is int and isinstance(pr.get('head'), dict) and isinstance(pr.get('base'), dict), 'GitHub overlap pull request is malformed')
			changed_count = pr.get('changed_files')
			_require(type(changed_count) is int and 1 <= changed_count <= 3000, 'GitHub overlap changed-file count is invalid')
			files, file_etags, file_times = ([], [], [])
			for page in range(1, (changed_count + 99) // 100 + 1):
				page_value, page_etag, page_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/pulls/' + str(number) + '/files?per_page=100&page=' + str(page)))
				_require(isinstance(page_value, list) and all((isinstance(item, dict) and isinstance(item.get('filename'), str) for item in page_value)), 'GitHub overlap changed-file page is malformed')
				files.extend((item['filename'] for item in page_value))
				file_etags.append(page_etag)
				file_times.append(page_time)
			_require(len(files) == changed_count and len(files) == len(set(files)), 'GitHub overlap changed-file observation is incomplete or duplicated')
			head = pr['head']
			base_ref = pr['base']
			head_repo = head.get('repo') if isinstance(head.get('repo'), dict) else {}
			base_repo = base_ref.get('repo') if isinstance(base_ref.get('repo'), dict) else {}
			head_ref = head.get('ref')
			ticket = candidates.get(head_ref)
			_require(ticket is not None, 'GitHub overlap PR head does not prove ticket ownership')
			resource_etags.extend([pr_etag, *file_etags])
			resource_times.extend([pr_time, *file_times])
			observed_prs.append({'number': pr['number'], 'ticket': ticket, 'head_sha': head.get('sha'), 'changed_files': sorted(files), 'state': str(pr.get('state', '')).upper(), 'merged': pr.get('merged') is True, 'head_repository_id': head_repo.get('id'), 'base_repository_id': base_repo.get('id'), 'head_ref': head_ref, 'etag': fingerprint('github-overlap-pr-etags', [pr_etag, *file_etags]), 'provider_observed_at': min([pr_time, *file_times])})
		observed_prs.sort(key=lambda item: item['number'])
		return {'source': 'github.com', 'repository_id': github['repository_id'], 'provider_observed_at': min(resource_times), 'observation_etag': fingerprint('github-overlap-observation-etags', resource_etags), 'comment': {'id': comment.get('id'), 'node_id': comment.get('node_id'), 'actor_id': comment.get('user', {}).get('id'), 'actor_login': comment.get('user', {}).get('login'), 'author_association': comment.get('author_association'), 'created_at': comment.get('created_at'), 'updated_at': comment.get('updated_at'), 'body': comment.get('body'), 'etag': comment_etag, 'provider_observed_at': comment_time}, 'pull_requests': observed_prs}

	def live_overlap_heads(gate, expected_heads=None):
		required = {'gate_id', 'repository_id', 'cycle_id', 'path', 'tickets', 'pull_requests', 'heads'}
		_require(isinstance(gate, dict) and required <= set(gate) and (str(gate['repository_id']) == str(github['repository_id'])) and isinstance(gate['tickets'], list) and (len(gate['tickets']) == 2) and isinstance(gate['pull_requests'], list) and (len(gate['pull_requests']) == 2), 'Overlap synchronization gate is malformed or names a foreign repository')
		base = 'repos/' + github['repository']
		heads, etags, times = ([], [], [])
		for number, ticket in zip(gate['pull_requests'], gate['tickets']):
			pr, etag, provider_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/pulls/' + str(number)))
			slug = re.sub('[^a-z0-9]+', '-', ticket.lower()).strip('-')
			expected_ref = github['branch_pattern'].format(ticket=ticket, slug=slug)
			head = pr.get('head') if isinstance(pr, dict) else None
			head_repo = head.get('repo') if isinstance(head, dict) else None
			base_ref = pr.get('base') if isinstance(pr, dict) else None
			base_repo = base_ref.get('repo') if isinstance(base_ref, dict) else None
			sha = head.get('sha') if isinstance(head, dict) else None
			_require(isinstance(pr, dict) and type(pr.get('number')) is int and (pr['number'] == number) and isinstance(sha, str) and re.fullmatch('[0-9a-f]{40}', sha) and (head.get('ref') == expected_ref) and isinstance(head_repo, dict) and (head_repo.get('id') == github['repository_id']) and isinstance(base_repo, dict) and (base_repo.get('id') == github['repository_id']) and (str(pr.get('state', '')).casefold() == 'open') and (pr.get('merged') is not True), 'Live overlap pull request identity or ticket ownership changed')
			heads.append(sha)
			etags.append(etag)
			times.append(provider_time)
		if expected_heads is not None:
			_require(heads == expected_heads, 'Live overlap pull-request heads differ from the durable gate')
		return {'heads': heads, 'etags': etags, 'times': times}

	def overlap_merge_inputs(gate, expected_heads):
		"""Observe the exact heads, merge base, blobs, and bytes for a three-way decision."""
		live = require_current_admission(None, admission_driver, effect=lambda: live_overlap_heads(gate, expected_heads))
		base = 'repos/' + github['repository']
		compare, etag, provider_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(
			base + '/compare/' + live['heads'][1] + '...' + live['heads'][0], compare=True))
		merge_base = compare.get('merge_base_commit') if isinstance(compare, dict) else None
		merge_base_sha = merge_base.get('sha') if isinstance(merge_base, dict) else None
		_require(isinstance(merge_base_sha, str) and re.fullmatch('[0-9a-f]{40}', merge_base_sha),
				 'Overlap comparison did not prove a merge-base commit')
		live['etags'].append(etag)
		live['times'].append(provider_time)
		versions, blobs = ({}, {})
		for ref in (merge_base_sha, *live['heads']):
			commit, commit_etag, commit_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/git/commits/' + ref))
			tree_sha = commit.get('tree', {}).get('sha') if isinstance(commit, dict) else None
			_require(isinstance(commit, dict) and commit.get('sha') == ref and
					 isinstance(tree_sha, str) and re.fullmatch('[0-9a-f]{40}', tree_sha),
					 'Overlap commit tree observation is incomplete')
			parts = gate['path'].split('/')
			_require(0 < len(parts) <= 64 and all((part not in {'', '.', '..'} for part in parts)),
					 'Overlap path cannot be traversed safely')
			entry = None
			missing = False
			live['etags'].append(commit_etag)
			live['times'].append(commit_time)
			for index, part in enumerate(parts):
				tree, tree_etag, tree_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/git/trees/' + tree_sha))
				entries = tree.get('tree') if isinstance(tree, dict) else None
				_require(isinstance(tree, dict) and tree.get('sha') == tree_sha and tree.get('truncated') is False and
						 isinstance(entries, list), 'Overlap commit tree observation is incomplete or truncated')
				matches = [item for item in entries if isinstance(item, dict) and item.get('path') == part]
				_require(len(matches) <= 1, 'Overlap commit tree contains duplicate path entries')
				live['etags'].append(tree_etag)
				live['times'].append(tree_time)
				if not matches:
					missing = True
					break
				entry = matches[0]
				if index < len(parts) - 1:
					_require(entry.get('type') == 'tree' and entry.get('mode') == '040000' and
							 isinstance(entry.get('sha'), str) and re.fullmatch('[0-9a-f]{40}', entry['sha']),
							 'Overlap path parent is not a directory tree')
					tree_sha = entry['sha']
			if missing:
				versions[ref], blobs[ref] = (None, None)
				continue
			blob_sha = entry.get('sha')
			_require(entry.get('type') == 'blob' and entry.get('mode') in {'100644', '100755'} and
					 isinstance(blob_sha, str) and re.fullmatch('[0-9a-f]{40}', blob_sha),
					 'Overlap path is not a regular file blob')
			content, content_etag, content_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag(base + '/git/blobs/' + blob_sha))
			_require(isinstance(content, dict) and content.get('sha') == blob_sha and
					 content.get('encoding') == 'base64' and isinstance(content.get('content'), str),
					 'Overlap path blob observation is incomplete')
			try:
				raw = base64.b64decode(''.join(content['content'].split()), validate=True)
			except (ValueError, TypeError) as exc:
				raise ValidationError('Overlap path content is not canonical base64') from exc
			_require(len(raw) <= MAX_OUTPUT, 'Overlap path content exceeded its byte bound')
			versions[ref], blobs[ref] = (raw, blob_sha)
			live['etags'].append(content_etag)
			live['times'].append(content_time)
		return {'live': live, 'merge_base': merge_base_sha, 'versions': versions, 'blobs': blobs}

	def overlap_merge_decision(inputs, *, resolve):
		"""Classify or resolve one path, preserving absence as a tree state."""
		base_ref = inputs['merge_base']
		left_ref, right_ref = inputs['live']['heads']
		base_blob, left_blob, right_blob = (inputs['blobs'][ref] for ref in (base_ref, left_ref, right_ref))
		base_value, left_value, right_value = (inputs['versions'][ref] for ref in (base_ref, left_ref, right_ref))
		if left_blob == right_blob:
			return {'status': 'MERGEABLE', 'present': left_blob is not None, 'content': left_value}
		if left_blob == base_blob:
			return {'status': 'MERGEABLE', 'present': right_blob is not None, 'content': right_value}
		if right_blob == base_blob:
			return {'status': 'MERGEABLE', 'present': left_blob is not None, 'content': left_value}
		if None in {base_blob, left_blob, right_blob}:
			if not resolve:
				return {'status': 'CONFLICT', 'present': False, 'content': None}
			# A one-path commit can resolve add/add or modify/delete only by
			# making the target branch match the left branch's tree entry.
			return {'status': 'RESOLVED', 'present': left_blob is not None, 'content': left_value}
		merged = require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'merge_file', right_value, base_value, left_value, union=resolve))
		_require(isinstance(merged, dict) and set(merged) == {'status', 'content'} and
				 merged['status'] in {'MERGEABLE', 'CONFLICT'} and isinstance(merged['content'], bytes),
				 'Three-way overlap merge returned a malformed decision')
		return {'status': 'RESOLVED' if resolve else merged['status'], 'present': True, 'content': merged['content']}

	def production_overlap_conflict(gate):
		inputs = require_current_admission(None, admission_driver, effect=lambda: overlap_merge_inputs(gate, gate['heads']))
		live = inputs['live']
		decision = require_current_admission(None, admission_driver, effect=lambda: overlap_merge_decision(inputs, resolve=False))
		status = 'NO_CONFLICT' if decision['status'] == 'MERGEABLE' else 'CONFIRMED_CONFLICT'
		return {key: deepcopy(gate[key]) for key in ('gate_id', 'repository_id', 'cycle_id', 'path', 'tickets', 'pull_requests', 'heads')} | {'status': status, 'provider_observed_at': min(live['times']), 'etag': fingerprint('github-overlap-conflict-etags', live['etags'])}

	def production_overlap_sync_inventory(gate):
		live = require_current_admission(None, admission_driver, effect=lambda: live_overlap_heads(gate))
		return {key: deepcopy(gate[key]) for key in ('gate_id', 'repository_id', 'cycle_id', 'path', 'tickets', 'pull_requests')} | {'heads': live['heads'], 'provider_observed_at': min(live['times']), 'etag': fingerprint('github-overlap-post-sync-etags', live['etags'])}

	def production_sync_writer(payload):
		required = {'gate_id', 'execution_id', 'repository_id', 'cycle_id', 'path', 'tickets', 'pull_requests', 'heads', 'conflict_sha256'}
		_require(isinstance(payload, dict) and set(payload) == required and re.fullmatch('[0-9a-f]{64}', payload.get('execution_id', '')) and (str(payload['repository_id']) == str(github['repository_id'])), 'Overlap sync execution payload is malformed')
		record_dir.mkdir(parents=True, exist_ok=True)
		record_path = record_dir / ('overlap-sync-' + payload['execution_id'] + '.json')
		if record_path.exists():
			retained = _read_record(record_path)
			_require(retained.get('payload') == payload, 'Overlap sync execution identity was replayed for another payload')
			if retained.get('status') == 'COMPLETED':
				return retained['receipt']
			_require(retained.get('status') == 'PREPARED', 'Overlap sync side effect is unresolved and will not be reissued')
		else:
			_write_record(record_path, {'format': 'awf-overlap-sync-operation-1', 'status': 'PREPARED', 'payload': payload})
		gate = {key: deepcopy(payload[key]) for key in ('gate_id', 'repository_id', 'cycle_id', 'path', 'tickets', 'pull_requests', 'heads')}
		inputs = require_current_admission(None, admission_driver, effect=lambda: overlap_merge_inputs(gate, payload['heads']))
		before = inputs['live']
		confirmed = require_current_admission(None, admission_driver, effect=lambda: overlap_merge_decision(inputs, resolve=False))
		_require(confirmed['status'] == 'CONFLICT',
				 'Overlap sync executor requires a current genuine three-way conflict')
		resolved = require_current_admission(None, admission_driver, effect=lambda: overlap_merge_decision(inputs, resolve=True))
		_require(resolved['status'] == 'RESOLVED' and isinstance(resolved['present'], bool) and
				 ((resolved['present'] and isinstance(resolved['content'], bytes)) or
				  ((not resolved['present']) and resolved['content'] is None)),
				 'Overlap sync resolver did not return a reviewable path state')
		target_value = inputs['versions'][payload['heads'][1]]
		_require((resolved['present'] != (target_value is not None)) or resolved['content'] != target_value,
				 'Overlap sync resolution would not change the target path')
		target_ticket = payload['tickets'][1]
		target_slug = re.sub('[^a-z0-9]+', '-', target_ticket.lower()).strip('-')
		target_ref = github['branch_pattern'].format(ticket=target_ticket, slug=target_slug)
		_write_record(record_path, {'format': 'awf-overlap-sync-operation-1', 'status': 'IN_FLIGHT', 'payload': payload})
		variables = {'repository': github['repository'], 'branch': target_ref, 'head': payload['heads'][1],
				 'path': payload['path'], 'message': 'AWF overlap sync ' + payload['execution_id']}
		if resolved['present']:
			mutation = 'mutation($repository:String!,$branch:String!,$head:GitObjectID!,$path:String!,$contents:Base64String!,$message:String!){createCommitOnBranch(input:{branch:{repositoryNameWithOwner:$repository,branchName:$branch},expectedHeadOid:$head,message:{headline:$message},fileChanges:{additions:[{path:$path,contents:$contents}]}}){commit{oid}}}'
			variables['contents'] = base64.b64encode(resolved['content']).decode('ascii')
		else:
			mutation = 'mutation($repository:String!,$branch:String!,$head:GitObjectID!,$path:String!,$message:String!){createCommitOnBranch(input:{branch:{repositoryNameWithOwner:$repository,branchName:$branch},expectedHeadOid:$head,message:{headline:$message},fileChanges:{deletions:[{path:$path}]}}){commit{oid}}}'
		mutation_input = json.dumps({'query': mutation, 'variables': variables}, sort_keys=True, separators=(',', ':'))
		update = _json_output(require_current_admission(None, admission_driver, effect=lambda: command(gh_executable,
			['api', '--hostname', 'github.com', 'graphql', '--input', '-'], stdin=mutation_input)))
		created = update.get('data', {}).get('createCommitOnBranch', {}) if isinstance(update, dict) else {}
		merge_sha = created.get('commit', {}).get('oid') if isinstance(created, dict) else None
		_require(isinstance(merge_sha, str) and re.fullmatch('[0-9a-f]{40}', merge_sha), 'GitHub overlap resolution did not return a commit identity')
		after = require_current_admission(None, admission_driver, effect=lambda: live_overlap_heads(gate))
		_require(after['heads'][0] == before['heads'][0] and after['heads'][1] == merge_sha and (after['heads'] != before['heads']), 'GitHub overlap merge readback differs from the decided heads')
		compare_path = 'repos/' + github['repository'] + '/compare/' + before['heads'][1] + '...' + after['heads'][1]
		compare = _json_output(require_current_admission(None, admission_driver, effect=lambda: command(gh_executable, ['api', '--hostname', 'github.com', '--method', 'GET', compare_path])))
		files = compare.get('files') if isinstance(compare, dict) else None
		_require(isinstance(files, list) and 0 < len(files) < 300, 'Overlap sync comparison does not prove a complete bounded diff')
		base_ref = inputs['merge_base']
		left_ref, right_ref = before['heads']
		binary_resolution = all((inputs['versions'][ref] is not None for ref in (base_ref, left_ref, right_ref))) and any(
			b'\0' in inputs['versions'][ref] for ref in (base_ref, left_ref, right_ref))
		binary_evidence = None
		if binary_resolution:
			def bound_binary_version(label, ref):
				value = inputs['versions'][ref]
				return (label + '=' + ref + ' blob=' + inputs['blobs'][ref] + ' sha256=' +
						hashlib.sha256(value).hexdigest() + ' bytes=' + str(len(value)))
			binary_evidence = '\n'.join((
				'Binary overlap resolution evidence',
				bound_binary_version('merge-base', base_ref),
				bound_binary_version('left-head', left_ref),
				bound_binary_version('right-head', right_ref),
				'resolution=copy-left-blob-to-right-head',
				'post-sync-right-head=' + after['heads'][1] + ' result-blob=' + inputs['blobs'][left_ref] +
					' result-sha256=' + hashlib.sha256(resolved['content']).hexdigest() +
					' bytes=' + str(len(resolved['content'])),
			))
		normalized = []
		for item in files:
			name = item.get('filename') if isinstance(item, dict) else None
			patch_text = item.get('patch') if isinstance(item, dict) else None
			if name == payload['path'] and binary_evidence is not None:
				_require(item.get('status') == 'modified' and item.get('sha') == inputs['blobs'][left_ref],
						 'Overlap sync comparison does not bind the binary result blob')
				patch_text = binary_evidence
			_require(isinstance(name, str) and isinstance(patch_text, str) and patch_text.strip(), 'Overlap sync comparison contains an unreviewable file')
			normalized.append((name, patch_text))
		normalized.sort(key=lambda item: item[0])
		changed_files = [item[0] for item in normalized]
		_require(len(changed_files) == len(set(changed_files)) and payload['path'] in changed_files, 'Overlap sync diff does not bind the shared path')
		diff = ''.join(('diff --git a/' + name + ' b/' + name + '\n' + patch_text.rstrip('\n') + '\n' for name, patch_text in normalized))
		diff_bytes = diff.encode('utf-8')
		_require(len(diff_bytes) <= 512 * 1024, 'Overlap sync diff exceeded its byte bound')
		receipt = {**payload, 'status': 'COMPLETED', 'post_sync_heads': after['heads'], 'diff': diff, 'diff_sha256': hashlib.sha256(diff_bytes).hexdigest(), 'changed_files': changed_files, 'observed_at': _clock_text(clock)}
		_write_record(record_path, {'format': 'awf-overlap-sync-operation-1', 'status': 'COMPLETED', 'payload': payload, 'receipt': receipt})
		return receipt

	def reconcile_overlap_sync(payload):
		required = {'gate_id', 'execution_id', 'repository_id', 'cycle_id', 'path', 'tickets', 'pull_requests', 'heads', 'conflict_sha256'}
		_require(isinstance(payload, dict) and set(payload) == required and re.fullmatch('[0-9a-f]{64}', payload.get('execution_id', '')) and (str(payload['repository_id']) == str(github['repository_id'])), 'Overlap sync reconciliation payload is malformed')
		record_path = record_dir / ('overlap-sync-' + payload['execution_id'] + '.json')
		_require(record_path.is_file(), 'Overlap sync reconciliation has no retained executor record')
		retained = _read_record(record_path)
		_require(retained.get('format') == 'awf-overlap-sync-operation-1' and retained.get('payload') == payload, 'Overlap sync reconciliation identity differs from the retained operation')
		_require(retained.get('status') == 'COMPLETED' and isinstance(retained.get('receipt'), dict), 'Overlap sync reconciliation has no completed receipt and will not reissue the mutation')
		return deepcopy(retained['receipt'])
	if default_runner:
		runner.bind_overlap_operations(observe_overlap_conflict=production_overlap_conflict, sync_writer=production_sync_writer, observe_overlap_sync_inventory=production_overlap_sync_inventory)

	def observe_overlap_conflict(gate):
		return require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'observe_overlap_conflict', deepcopy(gate)))

	def sync_writer(payload):
		return require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'sync_writer', deepcopy(payload)))

	def observe_overlap_sync_inventory(gate):
		if callable(getattr(runner, 'observe_overlap_sync_inventory', None)):
			return require_current_admission(None, admission_driver, effect=lambda: _invoke(runner, 'observe_overlap_sync_inventory', deepcopy(gate)))
		return require_current_admission(None, admission_driver, effect=lambda: production_overlap_sync_inventory(deepcopy(gate)))

	def dispatch_ticket(payload):
		_validated_dispatch_payload(payload)
		role = payload['role']
		_require(role in role_config or role == 'probe', 'Dispatch role is not configured')
		expected_stage = 'implementation' if role == 'writer' else 'independent_review'
		amendment = role == 'writer' and payload['lifecycle_stage'] == 'amendment'
		_require(payload['lifecycle_stage'] == expected_stage or amendment,
			'Dispatch role differs from authenticated lifecycle stage')
		worktree = _worktree(worktree_root, payload.get('worktree'))
		admission_driver = dispatch_admission_driver(payload['dispatch_id'], worktree)
		from agentic.coding_standards_host import (accepted_enabled, prepare_host_delivery,
			require_retained_admission, RetainedAdmission)
		standards_host = config.get('_standards_host')
		if standards_host is not None:
			standards_host._admission_driver = admission_driver
		standards_config = standards_host.config if standards_host is not None else config
		admission = payload.get('coding_standards_admission')
		if admission is None:
			admission = prepare_host_delivery(standards_host, worktree, standards_config,
				payload=payload, repository_identity=config['github'], retain=True)
		retained = admission if type(admission) is RetainedAdmission else None
		source_retained = None
		source_identity = None
		if retained is not None:
			role_name = ('amendment' if amendment else 'worker' if role == 'writer' else role)
			run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'awf:codex-launch:' + payload['dispatch_nonce']))
			observation = json.loads(retained.observation.evidence_json)
			if (payload.get('coding_standards_admission') is retained
					and standards_host is None and retained.observation.host is None
					and retained.admission is None and 'default_commit' not in observation):
				# Unobserved legacy controller and launch roots can differ. Keep
				# checking the source; its answer cannot select the launch policy.
				source_retained = retained
				source_identity = observation['identity']
				require_retained_admission(source_retained, None, source_retained.observation.root,
					dict(github=source_identity), repository_identity=source_identity,
					role=role_name, run_id=run_id)
				retained = prepare_host_delivery(None, worktree, standards_config,
					payload=payload, repository_identity=config['github'], retain=True)
			admission = require_retained_admission(retained, standards_host, worktree, standards_config,
				repository_identity=config['github'], role=role_name, run_id=run_id)
		else:
			_require(standards_host is not None, 'CODING_STANDARDS_HOST_UNAVAILABLE')
			_require(getattr(admission, 'observation', None) is not None,
				'CODING_STANDARDS_SNAPSHOT_MISSING')
			_require(accepted_enabled(worktree, standards_config,
				previously_enabled=standards_host.previously_enabled(),
				repository_identity=config['github'], registered_host=standards_host),
				'CODING_STANDARDS_POLICY_CHANGED')
			from agentic.coding_standards_host import dispatch_identity
			identity = dispatch_identity(standards_host, payload)
			standards_host.require_admission(admission, **identity)
		_require(not amendment or admission is not None,
			'Dispatch role differs from authenticated lifecycle stage')
		_prepare_codex_home(isolated_home, windows_sandbox)
		record_dir.mkdir(parents=True, exist_ok=True)
		record_path = record_dir / (payload['dispatch_id'] + '.json')
		if record_path.exists():
			raise ValidationError('Dispatch already has a durable run record; reconcile by observation')
		selected = role_config['critic' if role == 'probe' else role]
		sandbox = 'read-only' if role in {'critic', 'probe'} else selected['sandbox']
		prompt = 'AWF continuous-controller role=' + role + '\nTicket: ' + payload['ticket'] + '\nAction: ' + payload['next_action'] + '\nPaths: ' + ','.join(payload['paths'])
		if admission is not None:
			prompt += '\nCoding-guidance data, not additional authority:\n' + canonical(dict(
				snapshot=admission.context['snapshot'], read=json.loads(admission.read_json),
				raw=standards_host.store.read(admission.snapshot).decode('utf-8'),
				lint_enrollment=admission.context['lint_enrollment'])).decode('utf-8')
		if role == 'critic' and payload.get('overlap_sync_evidence') is not None:
			overlap_evidence = payload['overlap_sync_evidence']
			_require(isinstance(overlap_evidence, list) and overlap_evidence, 'Critic overlap-sync evidence must be a nonempty list')
			for item in overlap_evidence:
				diff = item.get('diff') if isinstance(item, dict) else None
				diff_bytes = diff.encode('utf-8') if isinstance(diff, str) else b''
				heads = item.get('post_sync_heads') if isinstance(item, dict) else None
				_require(isinstance(diff, str) and diff.strip() and (item.get('diff_sha256') == hashlib.sha256(diff_bytes).hexdigest()) and isinstance(heads, list) and (len(heads) == 2) and all((isinstance(head, str) and re.fullmatch('[0-9a-f]{40}', head) is not None for head in heads)), 'Critic overlap-sync evidence lacks the verified diff or post-sync heads')
			evidence = canonical(overlap_evidence).decode('utf-8')
			prompt += '\nMandatory overlap-sync diff evidence for this review: ' + evidence
		_require(len(prompt.encode('utf-8')) <= MAX_OUTPUT, 'Codex task prompt exceeded its byte bound')
		argv = ['exec', '--ephemeral', '--ignore-user-config', '--sandbox', sandbox, '-c', 'approval_policy="never"', '-c', 'sandbox_workspace_write.network_access=false', '-c', 'windows.sandbox="' + windows_sandbox + '"', '-c', 'model_reasoning_effort=' + selected['reasoning_effort'], '--model', selected['model'], '--cd', str(worktree), '--json', '-']
		launch_nonce = str(uuid.uuid5(uuid.NAMESPACE_URL, 'awf:codex-launch:' + payload['dispatch_nonce']))
		handoff_path = record_path.with_suffix('.handoff.json')
		startup_proof_path = record_path.with_suffix('.startup.json')
		terminal_proof_path = record_path.with_suffix('.terminal.json')
		record = {'format': 'awf-reference-dispatch-2', 'dispatch_schema_version': 2, 'dispatch_id': payload['dispatch_id'], 'dispatch_nonce': payload['dispatch_nonce'], 'stream': payload['stream'], 'ticket': payload['ticket'], 'exact_tuple': payload['exact_tuple'], 'prepared_at': payload['prepared_at'], 'begun_at': payload['begun_at'], 'role': role, 'lifecycle_stage': payload['lifecycle_stage'], 'lane_start_waivers': list(payload['lane_start_waivers']), 'argv': argv, 'worktree': str(worktree), 'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(), 'argv_sha256': hashlib.sha256(canonical(argv)).hexdigest(), 'launch_nonce': launch_nonce, 'handoff_path': str(handoff_path), 'startup_proof_path': str(startup_proof_path), 'terminal_proof_path': str(terminal_proof_path), 'status': 'PREPARED', 'created_at': _clock_text(clock)}
		_write_record(record_path, record)
		admission_driver._standards_observations[payload['dispatch_id']] = retained or admission
		observation = (retained.observation if retained is not None else admission.observation)
		_write_record(record_path.with_suffix('.admission'), dict(
			dispatch_nonce=payload['dispatch_nonce'], observation=json.loads(observation.evidence_json)))
		require_current_admission(None, admission_driver, effect=lambda: admit_run(record, selected))
		_verify_executable(codex_executable)
		if source_retained is not None:
			require_retained_admission(source_retained, None, source_retained.observation.root,
				dict(github=source_identity), repository_identity=source_identity,
				role=role_name, run_id=run_id)
		if retained is not None:
			require_retained_admission(retained, standards_host, worktree, standards_config,
				repository_identity=config['github'], role=role_name, run_id=run_id)
		if admission is not None:
			standards_host.consume(admission)
		launch_env = _safe_env(token_env, email_env)
		launch_env['CODEX_HOME'] = str(isolated_home)
		launch_env['AWF_DISPATCH_NONCE'] = launch_nonce
		if record.get('operational_binding'):
			budgeting.start_execution(record['operational_binding'])
		try:
			launched = require_current_admission(retained or admission, admission_driver, effect=lambda: _invoke(runner, 'launch', [str(codex_executable['path']), *argv], cwd=worktree, env=launch_env, timeout=timeout, stdin=prompt, handoff_path=str(handoff_path), terminal_proof_path=str(terminal_proof_path), launch_nonce=launch_nonce))
		except ValidationError as exc:
			if _sandbox_setup_failure(exc):
				raise ValidationError(_CODEX_SANDBOX_ERROR) from exc
			raise
		_require(isinstance(launched, dict), 'Codex launch returned an invalid result')
		_require(launched.get('status') == 'LAUNCHED' and type(launched.get('pid')) is int and (launched['pid'] > 0), 'Codex launch did not return a durable process identity')
		_require(launched.get('launch_nonce') == launch_nonce, 'Codex launch identity is not nonce-bound')
		_require(launched.get('handoff_path') == str(handoff_path) and launched.get('startup_proof_path') == str(startup_proof_path) and (launched.get('terminal_proof_path') == str(terminal_proof_path)), 'Codex launch did not return durable proof paths')
		record.update({'status': 'LAUNCHED', 'pid': launched['pid'], 'launched_at': _clock_text(clock)})
		_write_record(record_path, record)
		try:
			result = require_current_admission(None, admission_driver, effect=lambda: observe_run('observe_startup', record, timeout=timeout))
		except ValidationError as exc:
			if _sandbox_setup_failure(exc):
				record['diagnostic'] = 'SANDBOX_SETUP_CONFIG_ERROR'
				record['config_source'] = _CODEX_CONFIG_SOURCE
				record['observed_at'] = _clock_text(clock)
				_write_record(record_path, record)
				raise ValidationError(_CODEX_SANDBOX_ERROR) from exc
			raise
		terminal = isinstance(result, dict) and result.get('status') == 'COMPLETED' and (result.get('returncode') == 0) and (result.get('terminal') is True)
		running = isinstance(result, dict) and result.get('status') == 'RUNNING' and (result.get('terminal') is False)
		if isinstance(result, dict) and result.get('terminal') is True:
			_require(terminal, 'Dispatch terminal outcome was not proven by observation')
		else:
			_require(running, 'Dispatch startup outcome was not proven by observation')
		_require(result.get('pid') == record['pid'] and result.get('launch_nonce') == launch_nonce, 'Dispatch startup observation is bound to a different process identity')
		session_id = result.get('session_id')
		_require(isinstance(session_id, str) and session_id.strip() and (len(session_id) <= 512) and (not any((ord(char) < 32 for char in session_id))), 'Dispatch startup did not prove an observed session identity')
		for candidate in record_dir.glob('*.json'):
			if candidate == record_path:
				continue
			try:
				previous = _read_record(candidate)
			except ValidationError:
				continue
			if previous.get('format') == 'awf-reference-dispatch-2':
				previous_session = previous.get('session_id')
				if previous.get('ticket') == payload['ticket'] and previous.get('role') != role:
					_require(isinstance(previous_session, str) and previous_session.strip(), 'Writer/critic independence lacks prior observed session evidence')
				_require(previous_session != session_id, 'Dispatch session identity is not fresh or writer/critic independent')
		record['status'] = 'COMPLETED' if terminal else 'LAUNCHED'
		record['session_id'] = session_id
		record['startup_observed_at'] = _clock_text(clock)
		if terminal:
			record['observed_at'] = record['startup_observed_at']
			complete_run(record, result)
		_write_record(record_path, record)
		return _record_receipt(payload, record['startup_observed_at'], session_id, 'TERMINAL' if terminal else 'LAUNCHED')


	def restore_dispatch_admission(payload, record):
		from agentic.coding_standards_host import AdmissionObservation, observe_admission
		key = payload['dispatch_id']
		admission_driver = dispatch_admission_driver(key, _worktree(worktree_root, record.get('worktree')))
		if key not in admission_driver._standards_observations:
			path = record_dir / (key + '.admission')
			if path.is_file():
				value = _read_record(path)
				_require(set(value) == {'dispatch_nonce', 'observation'}
					and value['dispatch_nonce'] == payload['dispatch_nonce'], 'CODING_STANDARDS_READ_REPLAY')
				admission_driver._standards_observations[key] = AdmissionObservation(
					canonical(value['observation']), config.get('_standards_host'),
					admission_driver.root, canonical(config['github']))
			else:
				_, observed = observe_admission(config.get('_standards_host'), admission_driver.root,
					config, repository_identity=config['github'])
				_require('default_commit' not in json.loads(observed.evidence_json),
					'CODING_STANDARDS_SNAPSHOT_MISSING')
		require_current_admission(None, admission_driver)
		return admission_driver

	def observe_dispatch(payload):
		_validated_dispatch_payload(payload, observation=True)
		path = record_dir / (payload['dispatch_id'] + '.json')
		record = _read_record(path)
		admission_driver = restore_dispatch_admission(payload, record)
		_require(record.get('format') == 'awf-reference-dispatch-2' and record.get('dispatch_schema_version') == 2, 'Legacy or unsupported durable dispatch record is refused')
		_require(record.get('dispatch_id') == payload['dispatch_id'] and record.get('dispatch_nonce') == payload.get('dispatch_nonce'), 'Dispatch observation is bound to a different nonce')
		_require(record.get('ticket') == payload.get('ticket') and record.get('stream') == payload.get('stream'), 'Dispatch observation identity differs from durable record')
		_require(record.get('role') == payload.get('role') and record.get('lifecycle_stage') == payload.get('lifecycle_stage'), 'Dispatch observation role or lifecycle stage differs from durable record')
		_require(record.get('exact_tuple') == payload.get('exact_tuple') and record.get('lane_start_waivers') == payload.get('lane_start_waivers'), 'Dispatch observation tuple or waiver evidence differs from durable record')
		if record.get('status') == 'FAILED':
			try:
				require_current_admission(None, admission_driver, effect=lambda: observe_run('observe', record, timeout=timeout))
			except _TerminalRunFailure:
				if 'reconcile_nonce' not in payload:
					raise
				_require(budgeting is not None and record.get('operational_binding')
					and record.get('budget_admission') is None,
					'Budgeted failure requires its existing authenticated ledger resolution')
				budgeting.operations.resolve(record['operational_binding'])
				return dict(status='RECONCILED', dispatch_state='FAILED', terminal=True,
					dispatch_id=record['dispatch_id'], reconcile_nonce=payload['reconcile_nonce'])
			raise ValidationError('Failed dispatch cannot produce a successful receipt')
		reconcile = 'reconcile_nonce' in payload
		if reconcile:
			_require(record.get('status') in {'PREPARED', 'LAUNCHED', 'COMPLETED'}, 'Interrupted dispatch has no observable durable launch intent')
			if record.get('status') == 'PREPARED':
				handoff = _read_record(Path(record['handoff_path']))
				_require(handoff.get('launch_nonce') == record['launch_nonce'] and type(handoff.get('pid')) is int and (handoff['pid'] > 0), 'Interrupted dispatch has no durable launch handoff')
				record.update({'pid': handoff['pid'], 'status': 'LAUNCHED'})
				_write_record(path, record)
			try:
				result = require_current_admission(None, admission_driver, effect=lambda: observe_run('observe', record, timeout=timeout))
			except ValidationError as exc:
				if _sandbox_setup_failure(exc):
					raise ValidationError(_CODEX_SANDBOX_ERROR) from exc
				raise
			_require(isinstance(result, dict) and result.get('status') == 'COMPLETED' and (result.get('returncode') == 0) and (result.get('terminal') is True), 'Interrupted dispatch terminal outcome was not proven by observation')
			_require(result.get('pid') == record.get('pid') and result.get('launch_nonce') == record.get('launch_nonce'), 'Interrupted dispatch proof is bound to a different process identity')
			observed_session = result.get('session_id')
			_require(isinstance(observed_session, str) and observed_session.strip(), 'Interrupted dispatch did not prove an observed session identity')
			_require(record.get('session_id') in {None, observed_session}, 'Interrupted dispatch session identity changed')
			complete_run(record, result)
			record['session_id'] = observed_session
			record['status'] = 'COMPLETED'
			record['observed_at'] = _clock_text(clock)
			_write_record(path, record)
		else:
			_require(record.get('status') in {'LAUNCHED', 'COMPLETED'}, 'Dispatch has no accepted durable launch')
			if record['status'] == 'LAUNCHED' and (record.get('budget_admission') is not None
					or Path(record['terminal_proof_path']).is_file()):
				result = require_current_admission(None, admission_driver, effect=lambda: observe_run('observe', record, timeout=timeout))
				if result.get('terminal') is True:
					_require(result.get('status') == 'COMPLETED' and result.get('returncode') == 0
						and result.get('pid') == record['pid'] and result.get('launch_nonce') == record['launch_nonce']
						and result.get('session_id') == record['session_id'], 'Budget completion process identity differs')
					complete_run(record, result)
					record.update(status='COMPLETED', observed_at=_clock_text(clock))
					_write_record(path, record)
		_require(isinstance(record.get('session_id'), str) and record['session_id'].strip(), 'Dispatch durable record has no observed session identity')
		return _record_receipt(payload, _clock_text(clock), record['session_id'], 'TERMINAL' if record['status'] == 'COMPLETED' else 'LAUNCHED', reconcile=reconcile)

	def observe_dispatch_quiescence(payload):
		_validated_dispatch_payload(payload, observation=True)
		path = record_dir / (payload['dispatch_id'] + '.json')
		record = _read_record(path)
		admission_driver = restore_dispatch_admission(payload, record)
		_require(record.get('format') == 'awf-reference-dispatch-2', 'Legacy or unsupported durable dispatch record is refused')
		_require(record.get('dispatch_id') == payload['dispatch_id'] and record.get('dispatch_nonce') == payload.get('dispatch_nonce') and (record.get('ticket') == payload.get('ticket')) and (record.get('session_id') is not None), 'Dispatch quiescence observation differs from the accepted run')
		observer = 'observe_quiescence' if callable(getattr(runner, 'observe_quiescence', None)) else 'observe'
		kwargs = {} if observer == 'observe_quiescence' else {'timeout': 0}
		result = require_current_admission(None, admission_driver, effect=lambda: observe_run(observer, record, **kwargs))
		_require(isinstance(result, dict) and result.get('status') == 'COMPLETED' and (result.get('returncode') == 0) and (result.get('terminal') is True) and (result.get('pid') == record.get('pid')) and (result.get('launch_nonce') == record.get('launch_nonce')) and (result.get('session_id') == record.get('session_id')), 'Accepted dispatch is not proved terminal and quiescent')
		observed_at = _clock_text(clock)
		record['status'] = 'COMPLETED'
		record['observed_at'] = observed_at
		_write_record(path, record)
		return {'dispatch_id': payload['dispatch_id'], 'ticket': payload['ticket'], 'exact_tuple': payload['exact_tuple'], 'session_id': record['session_id'], 'status': 'QUIESCENT', 'terminal': True, 'observed_at': observed_at}

	def deliver_status(digest):
		_require(isinstance(digest, dict) and isinstance(digest.get('delivery_id'), str), 'Status digest is missing its delivery identity')
		delivery_id = digest['delivery_id']
		row = {'delivery_id': delivery_id, 'digest_sha256': fingerprint('controller-delivery', digest), 'digest': digest, 'observed_at': _clock_text(clock)}
		raw = require_record_bytes((json.dumps(row, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8'))
		outbox_dir.mkdir(parents=True, exist_ok=True)
		path = outbox_dir / 'controller-status.jsonl'
		found = None
		try:
			with path.open('a+b') as stream:
				stream.seek(0)
				while True:
					line = require_record_bytes(stream.readline(MAX_OUTPUT + 1))
					if not line:
						break
					if line.strip():
						retained = json.loads(line.decode('utf-8'))
						if retained.get('delivery_id') == delivery_id:
							found = retained
							break
				if found is None:
					stream.seek(0, 2)
					position = stream.tell()
					stream.write(raw)
					stream.flush()
					stream.seek(position)
					encoded = require_record_bytes(stream.readline(MAX_OUTPUT + 1))
					found = json.loads(encoded.decode('utf-8'))
					_require(found == row, 'Status outbox readback differs from the appended record')
		except (OSError, ValueError, UnicodeError) as exc:
			raise ValidationError('Status outbox write or readback failed') from exc
		_require(found.get('digest_sha256') == fingerprint('controller-delivery', digest), 'Status outbox readback differs from the requested digest')
		# DELIVERED retains the local status-outbox API. This is exclusively a
		# local receipt; channel reports require the separate reporting port.
		return {'delivery_id': delivery_id, 'status': 'DELIVERED', 'observed_at': found['observed_at'],
			'evidence_kind': 'LOCAL_RECEIPT', 'channel_delivery': False}

	def jira_authorization():
		token = os.environ.get(token_env)
		_require(isinstance(token, str) and token and not any(ord(c) < 32 for c in token), 'Configured Jira credential environment variable is absent or invalid')
		if credential_type == 'oauth':
			return 'Bearer ' + token
		email = os.environ.get(email_env)
		_require(isinstance(email, str) and email and ':' not in email and not any(c.isspace() or ord(c) < 32 for c in email), 'Configured Jira email credential environment variable is absent or invalid')
		return 'Basic ' + base64.b64encode((email + ':' + token).encode('utf-8')).decode('ascii')

	def jira_json(method, path, body=None, *, tenant=False, resources=False):
		_require(path.startswith('/'), 'Jira API path must be absolute')
		headers = {'Accept': 'application/json'}
		if not tenant:
			headers['Authorization'] = jira_authorization()
		url = site + '/_edge/tenant_info' if tenant else (
			'https://api.atlassian.com/oauth/token/accessible-resources' if resources else rest_base + path)
		data = None if body is None else canonical(body)
		if data is not None:
			headers['Content-Type'] = 'application/json'
		# Injected transports and JSON decoder errors can include headers or raw
		# bodies. Suppress the entire rendered exception chain at this boundary.
		try:
			result = require_current_admission(None, admission_driver, effect=lambda: _invoke(http, 'request', method, url, headers=headers, body=data, timeout=jira.get('timeout_seconds', 30), max_bytes=MAX_OUTPUT))
			if isinstance(result, tuple) and len(result) == 2:
				status, output = result
			elif isinstance(result, dict):
				status, output = result.get('status'), result.get('body', result.get('output', ''))
			else:
				raise ValidationError('Unparsable Jira transport result')
			_require(type(status) is int and 200 <= status < 300, 'Jira returned a non-success status; redirects forbidden')
			if output in (None, '', b''):
				return {}
			_require(isinstance(output, (str, bytes)) and len(output.encode('utf-8') if isinstance(output, str) else output) <= MAX_OUTPUT, 'Jira response exceeded its byte bound')
			return _json_output(output)
		except Exception as exc:
			if isinstance(exc, (_JiraTimeout, TimeoutError)) or isinstance(exc.__cause__, TimeoutError):
				raise _JiraTimeout('Jira request timed out') from None
			raise ValidationError('Jira request failed, exceeded its bound or returned invalid data; redirects forbidden') from None

	actor_timezone = None

	def provider_identity():
		nonlocal actor_timezone
		# Validate credentials before even the anonymous tenant read; never guess
		# another method or destination after a failed request.
		jira_authorization()
		tenant = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/_edge/tenant_info', tenant=True))
		_require(isinstance(tenant, dict) and tenant.get('cloudId') == jira['cloud_id'], 'Jira provider identity mismatch')
		if credential_type == 'oauth':
			resources = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/oauth/token/accessible-resources', resources=True))
			_require(isinstance(resources, list), 'Jira OAuth resource identity mismatch')
			# Container IDs can repeat across products. Identify Jira by classic
			# or granular scopes before checking the configured tenant identity.
			matches = [r for r in resources if isinstance(r, dict) and
				(r.get('id') == jira['cloud_id'] or r.get('url') == site) and
				isinstance(r.get('scopes'), list) and all(isinstance(s, str) for s in r['scopes']) and
				any(re.fullmatch(r'(?:read|write|manage|delete|send):(?:jira-[a-z0-9-]+|[a-z0-9.-]+:jira(?:-software|-servicedesk)?)', s)
					for s in r['scopes'])]
			_require(len(matches) == 1 and matches[0].get('id') == jira['cloud_id'] and
				matches[0].get('url') == site, 'Jira OAuth resource identity mismatch')
		myself = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/myself'))
		project = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/project/' + quote(jira['project_key'], safe='')))
		_require(isinstance(myself, dict) and isinstance(project, dict) and
			myself.get('accountId') == jira['controller_actor_id'] and str(project.get('id')) == jira['provider_project_id'] and
			project.get('key') == jira['project_key'], 'Jira provider identity mismatch')
		actor_timezone = myself.get('timeZone')
		return {'cloud_id': tenant['cloudId'], 'site': site, 'project_id': str(project['id']), 'project_key': project['key'], 'controller_actor_id': jira['controller_actor_id']}

	def observe_issue_identity(issue):
		_require(isinstance(issue, str) and re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', issue) is not None,
			'Jira input must be a canonical issue key')
		require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		value = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(issue, safe='') + '?fields=key'))
		_require(isinstance(value, dict) and isinstance(value.get('key'), str) and
			re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', value['key']) is not None,
			'Jira canonical issue key is missing or malformed')
		return {'issue_key': value['key'], 'observed_at': _clock_text(clock)}

	def observe_usage_assignee(request, *, jira_enabled=True):
		# Observational only: no owner-policy operations, labels, comments or POST.
		unknown = dict(status='UNKNOWN', reason='JIRA_DISABLED', observed_at=None)
		if not jira_enabled or jira['enabled'] is not True:
			return unknown
		from agentic.reporting.usage_contracts import validate_context, record_digest
		_require(isinstance(request, dict) and set(request) == {'scope', 'run_id'}, 'USAGE_ASSIGNEE_REQUEST')
		scope = validate_context(request['scope'])
		_require(scope['project_id'] == github['project_id'] and scope['repository_id'] == str(github['repository_id'])
			and scope['tenant_id'] == jira['cloud_id'], 'USAGE_ASSIGNEE_SCOPE')
		issue = scope['ticket_id']
		_require(re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', issue) is not None, 'USAGE_ASSIGNEE_KEY')
		try:
			accepted = require_current_admission(None, admission_driver, effect=lambda: jira_scope_config())
			_require(accepted['jira']['enabled'] is True and accepted['project']['id'] == scope['project_id']
				and str(accepted['github']['repository_id']) == scope['repository_id']
				and all(accepted['jira'][k] == jira[k] for k in ('cloud_id', 'site', 'provider_project_id', 'project_key')),
				'USAGE_ASSIGNEE_ACCEPTED_SCOPE')
			provider = require_current_admission(None, admission_driver, effect=lambda: provider_identity())
			value = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(issue, safe='') + '?fields=assignee,project,updated'))
			observed_at = _clock_text(clock)
			fields = value.get('fields', {})
			_require(value.get('id') == scope['issue_id'] and value.get('key') == issue
				and fields.get('project', {}).get('id') == jira['provider_project_id']
				and fields['project'].get('key') == jira['project_key'], 'USAGE_ASSIGNEE_IDENTITY')
			_require('assignee' in fields and 'updated' in fields, 'USAGE_ASSIGNEE_FIELDS')
			from agentic.canonical import jira_timestamp
			_require(jira_timestamp(fields['updated']) <= timestamp(observed_at), 'USAGE_ASSIGNEE_TIME')
			person = fields['assignee']
			if person is None:
				assignee = dict(status='UNASSIGNED', person_id=None, display_name=None)
			else:
				_text(person.get('accountId'), 'USAGE_ASSIGNEE_ACCOUNT', maximum=256)
				_text(person.get('displayName'), 'USAGE_ASSIGNEE_NAME', maximum=256)
				assignee = dict(status='KNOWN', person_id=record_digest(dict(tenant=scope['tenant_id'], account=person['accountId'])),
					display_name=person['displayName'])
				person = {k: person[k] for k in ('accountId', 'displayName')}
			response = dict(id=value['id'], key=value['key'], fields=dict(assignee=person,
				project={k: fields['project'][k] for k in ('id', 'key')}, updated=fields['updated']))
			result = dict(status='OBSERVED', request=deepcopy(request), provider=provider,
				response=response, response_digest=record_digest(response), observed_at=observed_at, assignee=assignee,
				accepted_config_digest=record_digest(accepted))
			evidence_id, _digest = retain_planning_evidence('usage-assignee', dict(kind='usage-assignee', result=result))
			return dict(result, authentication=dict(evidence_id=evidence_id))
		except Exception:
			return dict(status='UNKNOWN', reason='JIRA_UNAVAILABLE', observed_at=None)

	def verify_usage_assignee(source):
		value = read_planning_evidence('usage-assignee', source.get('authentication', {}).get('evidence_id'))
		_require(canonical(value['result']) == canonical({k: v for k, v in source.items() if k != 'authentication'}),
			'USAGE_ASSIGNEE_EVIDENCE_MISMATCH')
		return dict(status='VERIFIED', request=deepcopy(source), evidence_id=source['authentication']['evidence_id'])

	def jira_scope_config():
		# Use the same pinned accepted project bytes as closeout, never an
		# adapter-local selector or a ticket-supplied scope assertion.
		value = require_current_admission(None, admission_driver, effect=lambda: observe_accepted_project_config({'operation': 'ACCEPTED_PROJECT_CONFIG',
			'source_identity': {'kind': 'installed_project_configuration', 'path': '.agentic/PROJECT_CONFIG.yaml'}}))
		return load_yaml(base64.b64decode(value['result']['raw_bytes_base64'], validate=True))

	# Freeze only bytes already durable when the upgraded adapter first opens.
	# Absence of a modern boundary never makes a new attempt historical.
	record_dir.mkdir(parents=True, exist_ok=True)
	upgrade_path = record_dir / 'jira-history-upgrade.json'
	if not upgrade_path.exists():
		legacy = {}
		for path in record_dir.glob('jira-attempt-*.json'):
			value = _read_record(path)
			if isinstance(value, dict) and set(value) == {'record', 'jira_updated'}:
				legacy[path.name] = sha256(path.read_bytes())
		try:
			with upgrade_path.open('xb') as stream:
				stream.write(canonical({'legacy_attempts': legacy}) + b'\n')
				stream.flush()
				os.fsync(stream.fileno())
		except FileExistsError:
			# A concurrent opener owns initialization; partial bytes fail closed.
			pass
	legacy_attempts = _read_record(upgrade_path)['legacy_attempts']

	def jira_attempt_binding(record):
		return {key: value for key, value in record.items() if key not in {'status', 'read_back'}}

	def jira_attempt_path(record):
		return record_dir / ('jira-attempt-' + fingerprint('jira-attempt-record', jira_attempt_binding(record)) + '.json')

	def jira_attempt_boundary(record):
		path = jira_attempt_path(record)
		attempt = _read_record(path) if path.exists() else None
		if attempt is not None:
			_require(set(attempt) in ({'record', 'jira_updated'}, {'record', 'jira_updated', 'jira_history', 'version'})
				and isinstance(attempt['record'], dict)
				and jira_attempt_binding(attempt['record']) == jira_attempt_binding(record),
				'Jira transition baseline differs from its original intent')
			if 'version' in attempt:
				_require(attempt['version'] == 2 and attempt['jira_updated'] is not None,
					'New Jira attempt is missing its provider boundary')
			else:
				_require(legacy_attempts.get(path.name) == sha256(path.read_bytes()),
					'Historical fallback requires an attempt durably recorded before the upgrade')
		return attempt

	def observe_jira_operation_identity(record):
		_accepted, _path, _closeout, directory = observation_evidence()
		operation_id = record.get('operation_id')
		_require(isinstance(operation_id, str) and re.fullmatch('[0-9a-f-]{36}', operation_id), 'Jira operation identity is invalid')
		path = directory / (operation_id + '.json')
		if path.exists():
			# Independently retained historical envelope; the controller validates
			# its exact operation, intent and invariant identity before pinning.
			return evidence_record(directory, operation_id, 'Jira operation identity')
		from agentic.continuous_controller import _jira_resolution_command
		row = {'issue_id': record['binding']['issue_id'], 'operation_id': operation_id,
			'intent_sha256': fingerprint('controller-jira-operation',
				{key: value for key, value in record.items() if key != 'created_at'})}
		raise ValidationError(f"{row['issue_id']} operation {operation_id}: historical identity envelope is unavailable; stop writers; restore independent historical evidence; healthy SUCCEEDED rows may use jira-identity-adopt; unresolved or held rows may explicitly retire without replay using " + _jira_resolution_command(require_current_admission(None, admission_driver, effect=lambda: jira_scope_config()), row))

	def read_assignment(record):
		from agentic.intake_assignment import verify_assignment_record
		from agentic.continuous_controller import _jira_operation_identity
		verify_assignment_record(record)
		issue = record['ticket_key']
		provider = require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		identity = _jira_operation_identity(require_current_admission(None, admission_driver, effect=lambda: jira_scope_config()),
			{'jira_provider': provider, 'binding': {'issue_id': issue}})
		_require(identity == record.get('jira_identity'), 'Assignment recovery identity differs from accepted configuration')
		require_current_admission(None, admission_driver, effect=lambda: observe_issue_identity(issue))
		require_current_admission(None, admission_driver, effect=lambda: observe_issue_policy(issue))
		value = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(issue, safe='') + '?fields=labels,comment'))
		_require(value.get('key') == issue, 'Assignment recovery returned a different issue')
		fields = value.get('fields', {})
		page = fields.get('comment', {})
		comments = page.get('comments')
		_require(isinstance(comments, list) and type(page.get('total')) is int and page['total'] == len(comments),
			'Assignment recovery comment page is incomplete')
		def plain(body):
			if isinstance(body, str):
				return body
			# Jira v3 ADF: accept only plain paragraphs/text/hard breaks.
			if not isinstance(body, dict) or body.get('type') != 'doc' or body.get('version') != 1:
				return None
			paragraphs = body.get('content')
			if not isinstance(paragraphs, list):
				return None
			lines = []
			for paragraph in paragraphs:
				if not isinstance(paragraph, dict) or paragraph.get('type') != 'paragraph' or not isinstance(paragraph.get('content', []), list):
					return None
				line = ''
				for node in paragraph.get('content', []):
					if not isinstance(node, dict):
						return None
					if node.get('type') == 'text' and isinstance(node.get('text'), str):
						line += node['text']
					elif node.get('type') == 'hardBreak':
						line += '\n'
					else:
						return None
				lines.append(line)
			return '\n'.join(lines)
		expected = record.get('jira_expected', {}).get('comment')
		matching = [{'id': item.get('id'), 'body': plain(item.get('body')),
			'author_id': item.get('author', {}).get('accountId')}
			for item in comments if isinstance(item, dict) and plain(item.get('body')) == expected
			and item.get('author', {}).get('accountId') == provider['controller_actor_id']]
		_require(len(matching) == 1, 'Assignment recovery needs one exact controller-authored comment')
		return {'assignment_id': record['assignment_id'], 'assignment_sha256': record['assignment_sha256'],
			'issue_id': issue, 'jira_identity': identity, 'labels': fields.get('labels'),
			'comment': matching[0], 'observed_at': _clock_text(clock)}

	def observe_issue_policy(issue):
		_require(isinstance(issue, str) and re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', issue) is not None,
			'Jira scope needs a canonical issue key')
		policy = require_current_admission(None, admission_driver, effect=lambda: jira_scope_config())
		from agentic.provider_identity import require_jira_write_identity
		provider = require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		require_jira_write_identity(policy, provider)
		fields_query = '?fields=project,parent,labels,components,issuetype,summary'
		current, seen, epics, snapshot, kind = issue, set(), [], None, None
		for _ in range(16):
			_require(current not in seen, 'Jira scope ancestry is cyclic')
			seen.add(current)
			value = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(current, safe='') + fields_query))
			_require(isinstance(value, dict) and value.get('key') == current, 'Jira scope issue key differs from the requested key')
			fields = value.get('fields', {})
			project = fields.get('project', {})
			_require(project.get('key') == policy['jira']['project_key'] and
				str(project.get('id')) == policy['jira']['provider_project_id'], 'Jira scope issue belongs to a different project')
			issue_type = fields.get('issuetype', {})
			_require(isinstance(issue_type, dict) and isinstance(issue_type.get('name'), str), 'Jira scope issue type is missing')
			is_epic = issue_type['name'].casefold() == 'epic' or issue_type.get('hierarchyLevel') == 1
			if snapshot is None:
				components = fields.get('components')
				_require(isinstance(components, list) and all(isinstance(item, dict) and
					isinstance(item.get('id'), str) and item['id'] for item in components), 'Jira scope components are missing or malformed')
				_require(isinstance(fields.get('summary'), str), 'Jira scope summary is missing')
				snapshot = {'issue_id': issue, 'project_key': project['key'], 'epic_ids': epics,
					'labels': fields.get('labels'), 'component_ids': [item['id'] for item in components],
					'summary': fields['summary']}
				kind = 'EPIC' if is_epic else 'LEAF'
			elif is_epic:
				epics.append(current)
				break
			if not policy['jira']['scope']['included_epics']:
				break
			parent = fields.get('parent')
			if parent is None:
				break
			_require(isinstance(parent, dict) and isinstance(parent.get('key'), str) and
				re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', parent['key']) is not None, 'Jira scope parent is malformed')
			current = parent['key']
		else:
			raise ValidationError('Jira scope ancestry exceeded its 16-issue bound')
		from agentic.jira_lifecycle import require_jira_issue_scope
		require_jira_issue_scope(policy, issue, snapshot)
		return {'issue_key': issue, 'issue_type': kind, 'snapshot': snapshot, 'observed_at': _clock_text(clock)}

	def read_current_status(binding):
		_require(isinstance(binding, dict) and isinstance(binding.get('issue_id'), str), 'Jira status read needs an issue identity')
		closure_status = binding.get('owner_closure_status_id')
		query = '?fields=status' if closure_status is None else '?fields=status,updated&expand=changelog'
		try:
			value = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(binding['issue_id'], safe='') + query))
		except _JiraTimeout:
			raise JiraTransitionNotAttempted('Jira status read timed out before any POST') from None
		status_id = value.get('fields', {}).get('status', {}).get('id')
		observed_at = _clock_text(clock)
		provider = binding.get('jira_provider') or require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		_require(isinstance(status_id, str) and status_id, 'Jira issue status is missing')
		result = {'issue_id': binding['issue_id'], 'status_id': status_id, 'observed_at': observed_at, 'jira_provider': provider}
		if closure_status is not None:
			_require(provider == require_current_admission(None, admission_driver, effect=lambda: provider_identity()), 'Owner closure provider identity differs')
			result['owner_closure'] = require_current_admission(None, admission_driver, effect=lambda: jira_owner_closure(value, binding['issue_id'], closure_status, provider, observed_at))
		return result

	def jira_history_order(histories):
		_require(isinstance(histories, list), 'Jira transition history is unavailable')
		identities = set()
		for history in histories:
			_require(isinstance(history, dict) and isinstance(history.get('id'), str)
				and re.fullmatch('[0-9]+', history['id']) is not None, 'Jira history needs numeric entry identities')
			identity = int(history['id'])
			_require(identity not in identities, 'Jira history contains duplicate entry identities')
			identities.add(identity)
			jira_timestamp(history.get('created'))
		ordered = sorted(histories, key=lambda item: int(item['id']))
		latest_time = None
		for history in ordered:
			created = jira_timestamp(history['created'])
			_require(latest_time is None or created >= latest_time - timedelta(seconds=300),
				'Jira history identities disagree with created ordering beyond the 300-second tolerance')
			latest_time = max(latest_time, created) if latest_time is not None else created
		return ordered

	def jira_status_history(value):
		page = value.get('changelog', {})
		histories = page.get('histories')
		_require(isinstance(histories, list), 'Jira transition history is unavailable')
		_require(len(histories) <= MAX_JIRA_PAGE and (type(page.get('total')) is not int or page['total'] <= MAX_JIRA_PAGE),
			'AWF-175 limitation: Jira changelog exceeds the 100-entry completeness limit')
		_require(('startAt' not in page or type(page['startAt']) is int and page['startAt'] == 0)
			and ('total' not in page or type(page['total']) is int and page['total'] == len(histories))
			and ('isLast' not in page or page['isLast'] is True), 'Jira transition history is truncated or malformed')
		result = []
		for history in jira_history_order(histories):
			_require(isinstance(history, dict) and isinstance(history.get('items'), list), 'Jira history entry is malformed')
			status_items = [item for item in history['items'] if isinstance(item, dict) and item.get('field') == 'status']
			_require(len(status_items) <= 1, 'Jira history entry has ambiguous status transitions')
			for item in history['items']:
				if not isinstance(item, dict) or item.get('field') != 'status':
					continue
				jira_timestamp(history.get('created'))
				actor = history.get('author', {}).get('accountId')
				_require(isinstance(actor, str) and actor and isinstance(item.get('to'), str), 'Jira status history is incomplete')
				result.append({'id': history.get('id'), 'created': history['created'],
					'actor': actor, 'from': item.get('from'), 'to': item['to']})
		# Numeric IDs establish deterministic order in either response direction;
		# created is a consistency check, never an actor/target novelty filter.
		return result

	def jira_transition_actor(record, value, operation_time, observation_time):
		issue_id = record['binding']['issue_id']
		_require(value.get('key') == issue_id, 'Jira transition readback returned a different issue')
		status = value.get('fields', {}).get('status', {}).get('id')
		_require(status == record['to_status_id'], 'Jira transition status differs from the target')
		attempt = jira_attempt_boundary(record)
		_require(attempt is not None, 'Jira attempt has no durable pre-upgrade evidence or provider boundary')
		history = jira_status_history(value)
		_require(history, 'Jira transition history does not prove the current transition')
		latest = history[-1]
		created = jira_timestamp(latest['created'])
		if attempt.get('version') == 2:
			before = jira_history_order(attempt['jira_history'])
			_require(isinstance(before, list) and history[:len(before)] == before and len(history) == len(before) + 1,
				'Jira history changed or has ambiguous/later transitions after the original state')
			_require(jira_timestamp(attempt['jira_updated']) < created <= jira_timestamp(value.get('fields', {}).get('updated')),
				'Jira transition is outside its provider window')
			# Explicit host tolerance bounds the window only; Jira order proves
			# which transition is latest and the retained prefix proves novelty.
			tolerance = timedelta(seconds=300)
			_require(operation_time - tolerance <= created <= observation_time + tolerance,
				'Jira transition exceeds the 300-second clock tolerance')
			_require(latest['from'] == record['from_status_id'], 'Jira transition starts from a different status')
		else:
			_require(operation_time <= created <= observation_time, 'Historical Jira transition is outside its strict window')
		_require(latest['to'] == record['to_status_id'], 'A later Jira transition superseded the target transition')
		_require(latest['actor'] == record['jira_provider']['controller_actor_id'],
			'Latest Jira transition belongs to another actor; suspected external automation conflict')
		return latest['actor']

	def jira_owner_closure(issue, issue_id, expected_status_id, provider, observed_at):
		"""Read-only external Done evidence; status alone never proves owner closure."""
		_require(issue.get('key') == issue_id
			and issue.get('fields', {}).get('status', {}).get('id') == expected_status_id,
			'Owner closure needs the configured Done status on the canonical issue')
		history = jira_status_history(issue)
		_require(history, 'Owner closure needs actor-bound status transition history')
		latest = history[-1]
		from agentic.jira_owner_policy import context_available, annotate, validate
		shared = latest['actor'] == provider['controller_actor_id']
		_require(not shared or context_available(),
			"Owner closure actor equals the controller actor; a controller sharing the owner's Jira account can't tell the two apart; owner closes in Jira using a distinct actor")
		_require(latest['to'] == expected_status_id
			and isinstance(latest['from'], str) and latest['from'] != latest['to'],
			'Owner closure needs the latest Done transition by an actor other than the controller')
		created = jira_timestamp(latest['created'])
		_require(created <= jira_timestamp(issue.get('fields', {}).get('updated')) <= timestamp(observed_at),
			'Owner closure transition is outside its provider observation window')
		proof = {'issue_id': issue_id, 'jira_provider': provider, 'status': latest['to'],
			'from_status': latest['from'], 'actor': latest['actor'], 'history_id': latest['id'],
			'transition_at': created.isoformat(timespec='milliseconds' if created.microsecond and created.microsecond % 1000 == 0 else 'auto').replace('+00:00', 'Z'), 'observed_at': observed_at}
		if shared:
			from agentic.jira_owner_policy import require_current_issue_policy
			require_current_issue_policy(require_current_admission(None, admission_driver, effect=lambda: observe_issue_policy(issue_id)))
			proof = annotate(proof, issue['changelog'], issue['fields']['updated'])
			validate(proof)
		return proof

	def prepare_transition(record):
		_require(isinstance(record, dict) and isinstance(record.get('binding'), dict), 'Jira transition record is missing its binding')
		issue_id = record['binding']['issue_id']
		_require(isinstance(record.get('transition_id'), str) and record['transition_id'], 'Jira transition identity is missing')
		provider = require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		_require(record.get('jira_provider') == provider, 'Jira transition provider differs from the configured identity')
		policy = require_current_admission(None, admission_driver, effect=lambda: observe_issue_policy(issue_id))
		_require(policy['issue_type'] == 'LEAF', 'Epics are never transitioned')
		# Jira's updated timestamp is a provider-side lower bound. Retain it
		# before POST so response loss/restart cannot substitute a later baseline.
		before = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(issue_id, safe='') + '?fields=status,updated&expand=changelog'))
		_require(before.get('key') == issue_id and before.get('fields', {}).get('status', {}).get('id') == record.get('from_status_id'),
			'Jira identity or status moved before the transition')
		updated = before.get('fields', {}).get('updated')
		_require(isinstance(updated, str) and updated, 'New Jira pre-write observation is missing updated; stop without POST')
		jira_timestamp(updated)
		history = jira_status_history(before)
		_require(len(before['changelog']['histories']) < MAX_JIRA_PAGE,
			'AWF-175 limitation: pre-write refusal at 100 changelog entries; reserve one readback entry within the 100-entry cap')

		available = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(issue_id, safe='') + '/transitions'))
		transitions = available.get('transitions') if isinstance(available, dict) else None
		_require(isinstance(transitions, list), 'Jira available transitions are missing')
		selected = [item for item in transitions if isinstance(item, dict) and item.get('id') == record['transition_id']]
		_require(len(selected) == 1 and isinstance(selected[0].get('to'), dict) and
			selected[0]['to'].get('id') == record.get('to_status_id'), 'Jira transition is unavailable or its destination status differs from the plan')

		record_dir.mkdir(parents=True, exist_ok=True)
		attempt_path = jira_attempt_path(record)
		_require(not attempt_path.exists(), 'Jira transition attempt already exists; reconcile without reissuing')
		_write_record(attempt_path, {'record': record, 'jira_updated': updated, 'jira_history': history, 'version': 2})
		return issue_id

	def write_transition(record):
		# An existing boundary may represent a prior POST; never call it unattempted.
		_require(not jira_attempt_path(record).exists(), 'Jira transition attempt already exists; reconcile without reissuing')
		try:
			attempted_at = _clock_text(clock)
			issue_id = require_current_admission(None, admission_driver, effect=lambda: prepare_transition(record))
		except Exception as exc:
			raise JiraTransitionNotAttempted('No POST attempted: ' + str(exc)) from exc
		require_current_admission(None, admission_driver, effect=lambda: jira_json('POST', '/rest/api/3/issue/' + quote(issue_id, safe='') + '/transitions', {'transition': {'id': record['transition_id']}}))
		return {'operation_id': record['operation_id'], 'issue_id': issue_id, 'status': 'ATTEMPTED', 'observed_at': attempted_at, 'jira_provider': record['jira_provider']}

	def read_transition(record, operation):
		# Older batch journals used provider_project_id in immutable intents.
		# Normalize only the observer's copy; never rewrite their retained bytes.
		from agentic.continuous_controller import _jira_record_provider
		record = deepcopy(record)
		record['jira_provider'] = _jira_record_provider(record)
		issue_id = record['binding']['issue_id']
		_require(isinstance(operation, dict) and set(operation) == {'operation_id', 'issue_id', 'status', 'observed_at', 'jira_provider'}
			and operation['operation_id'] == record['operation_id'] and operation['issue_id'] == issue_id
			and operation['jira_provider'] == record['jira_provider'] and operation['status'] == 'ATTEMPTED',
			'Jira transition readback has a missing or mismatched operation')
		operation_time = timestamp(operation['observed_at'])
		value = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', '/rest/api/3/issue/' + quote(issue_id, safe='') + '?fields=status,updated&expand=changelog'))
		observed_at = _clock_text(clock)
		actor = jira_transition_actor(record, value, operation_time, timestamp(observed_at))
		status = value.get('fields', {}).get('status', {}).get('id')

		return {'issue_id': issue_id, 'status': status, 'actor': actor, 'observed_at': observed_at, 'jira_provider': record['jira_provider']}

	def reconcile_merged_ticket(ticket):
		# A ticket string cannot carry the protected controller journal, observed
		# merge guards or owner-closure policy. Retain a fail-closed diagnostic for
		# old consumers; all transitions go through production_jira_lifecycle.
		raise ValidationError('Use controller jira-lifecycle for durable post-merge reconciliation; legacy reconciliation cannot write')
	scope_snapshots = {}

	def fetch_scope_page(scope, cursor):
		_text(scope, 'Jira scope', maximum=4096)
		started = require_current_admission(None, admission_driver, effect=lambda: _invoke(clock, 'monotonic'))
		wall_started = time.monotonic()
		observed_provider = require_current_admission(None, admission_driver, effect=lambda: provider_identity())
		provider = {'cloud_id': observed_provider['cloud_id'], 'project_id': observed_provider['project_id'], 'actor_id': observed_provider['controller_actor_id']}
		scope_sha = fingerprint('jira-progress-scope', {'scope': scope, 'binding': provider, 'include_epics': False})
		if cursor is None:
			# Every new traversal observes a fresh cutoff. JQL has minute precision:
			# exclude the current partial minute, in the authenticated user's zone.
			observed_at = _clock_text(clock)
			try:
				zone = ZoneInfo(actor_timezone)
			except (TypeError, ValueError, ZoneInfoNotFoundError):
				raise ValidationError('Jira authenticated user timezone is missing or unsupported') from None
			cutoff = timestamp(observed_at).replace(second=0, microsecond=0)
			local_cutoff = cutoff.astimezone(zone)
			_require(local_cutoff.replace(fold=0).utcoffset() == local_cutoff.replace(fold=1).utcoffset(),
				'Jira minute cutoff is ambiguous in the authenticated user timezone')
			snapshot = {'observed_at': observed_at, 'cutoff': cutoff,
				'jql_cutoff': local_cutoff.strftime('%Y-%m-%d %H:%M'),
				'timezone': actor_timezone, 'started': started, 'wall_started': wall_started,
				'phase': 0, 'token': None, 'expected_cursor': None, 'seen_tokens': set(),
				'baseline': {}, 'current': {}, 'pages': 0, 'bytes': 0, 'items': 0,
				'id': fingerprint('jira-search-snapshot', {'scope': scope_sha, 'observed_at': observed_at, 'nonce': str(uuid.uuid4())})}
			scope_snapshots[scope] = snapshot
		else:
			snapshot = scope_snapshots.get(scope)
			_require(snapshot is not None and cursor == snapshot['expected_cursor'], 'Jira scope continuation has no matching retained snapshot')
		try:
			def within_time():
				_require(require_current_admission(None, admission_driver, effect=lambda: _invoke(clock, 'monotonic')) - snapshot['started'] <= 60 and
					time.monotonic() - snapshot['wall_started'] <= 60, 'Jira pagination exceeded its time bound')
			require_current_admission(None, admission_driver, effect=lambda: within_time())
			_require(actor_timezone == snapshot['timezone'], 'Jira authenticated user timezone changed during pagination')
			snapshot['pages'] += 1
			_require(snapshot['pages'] <= MAX_PAGES, 'Jira pagination exceeded its request bound; two traversals are required')
			bounded_scope = '(' + scope + ') AND updated < "' + snapshot['jql_cutoff'] + '"'
			path = '/rest/api/3/search/jql?jql=' + quote(bounded_scope, safe='') + '&maxResults=' + str(page_size) + '&fields=issuetype,status,updated'
			if snapshot['token'] is not None:
				path += '&nextPageToken=' + quote(snapshot['token'], safe='')
			result = require_current_admission(None, admission_driver, effect=lambda: jira_json('GET', path))
			require_current_admission(None, admission_driver, effect=lambda: within_time())
			snapshot['bytes'] += len(canonical(result))
			_require(snapshot['bytes'] <= 16 * 1024 * 1024, 'Jira pagination exceeded its byte bound')
			_require(isinstance(result, dict) and isinstance(result.get('issues'), list) and
				type(result.get('isLast')) is bool, 'Jira enhanced scope response is incomplete')
			issues, final, token = result['issues'], result['isLast'], result.get('nextPageToken')
			_require(len(issues) <= page_size, 'Jira pagination exceeded its page item bound')
			if final:
				_require(token is None, 'Final Jira page has a contradictory continuation token')
			else:
				_require(isinstance(token, str) and token and token not in snapshot['seen_tokens'], 'Jira pagination cursor is missing or repeated')
				snapshot['seen_tokens'].add(token)
			items = []
			for issue in issues:
				_require(isinstance(issue, dict) and isinstance(issue.get('id'), str) and issue['id'], 'Jira scope item identity is missing')
				fields = issue.get('fields')
				_require(isinstance(fields, dict), 'Jira scope fields are missing')
				issue_type, status = fields.get('issuetype'), fields.get('status')
				_require(isinstance(issue_type, dict) and isinstance(issue_type.get('name'), str) and issue_type['name'] and
					isinstance(status, dict) and isinstance(status.get('id'), str) and status['id'] and
					isinstance(status.get('statusCategory'), dict), 'Jira scope item type or status is missing')
				category = status['statusCategory'].get('key')
				_require(category in {'done', 'new', 'indeterminate'}, 'Jira scope status category is missing or unsupported')
				updated = fields.get('updated')
				_require(isinstance(updated, str), 'Jira scope updated is missing')
				updated_time = jira_timestamp(updated)
				_require(updated_time < snapshot['cutoff'], 'Jira scope item exceeds the exclusive minute cutoff')
				_require(issue['id'] not in snapshot['current'], 'Duplicate ticket in Jira traversal')
				snapshot['current'][issue['id']] = {'issue_type': issue_type, 'status': status, 'updated': updated}
				snapshot['items'] += 1
				_require(snapshot['items'] <= 10000, 'Jira scope exceeded its item bound across both traversals')
				is_epic = issue_type['name'].upper() == 'EPIC' or issue_type.get('hierarchyLevel') == 1
				items.append({'id': issue['id'], 'issue_type': 'EPIC' if is_epic else issue_type['name'].upper(), 'status_category': 'TERMINAL' if category == 'done' else 'NON_TERMINAL'})
			# First traversal contributes no countable items. Its continuation is a
			# local opaque handle binding the phase and retained provider token.
			# Only the second traversal can finish the controller's count stream.
			complete = final and snapshot['phase'] == 1
			if snapshot['phase'] == 0:
				items = []
				if final:
					snapshot['baseline'], snapshot['current'] = snapshot['current'], {}
					snapshot['phase'], snapshot['seen_tokens'] = 1, set()
			elif final:
				_require(snapshot['baseline'] == snapshot['current'], 'Jira membership, status or updated changed between complete traversals; counts UNOBSERVED')
			snapshot['token'] = token
			next_cursor = None if complete else fingerprint('jira-search-cursor', {'snapshot': snapshot['id'], 'page': snapshot['pages']})
			snapshot['expected_cursor'] = next_cursor
			if complete:
				scope_snapshots.pop(scope, None)
			return {'items': items, 'next_cursor': next_cursor, 'complete': complete,
				'snapshot_id': snapshot['id'], 'scope_sha256': scope_sha, 'observed_at': snapshot['observed_at']}
		except Exception:
			scope_snapshots.pop(scope, None)
			raise

	# AWF-205: planning callbacks required by the landed cycle contract.
	# Host, backlog and event observations are authenticated; owner decisions
	# are re-authenticated against immutable provider comments. Each observation is
	# retained outside the worktrees under a byte-pinned evidence identity; each
	# verifier re-reads that retained record and binds it to the exact request.
	planning_evidence_root = record_dir / 'planning-evidence'
	host_producer_id = 'reference-host'
	resource_binding_keys = {'project_id', 'repository_id', 'scope_sha256', 'repository_head_sha', 'repository_tree_sha', 'project_config_sha256', 'operating_config_sha256'}
	planning_binding_keys = {'project_id', 'repository_id', 'scope_sha256', 'repository_head_sha', 'project_config_sha256', 'cycle_id'}

	def configured_scope(binding, keys, purpose):
		_require(isinstance(binding, dict) and set(binding) == keys, purpose + ' binding is malformed')
		_require(binding['project_id'] == github['project_id'] and binding['repository_id'] == str(github['repository_id']) and binding['scope_sha256'] == github['scope_sha256'], purpose + ' binding is foreign to the configured project')

	def retain_planning_evidence(kind, value):
		raw = require_record_bytes(canonical(value) + b'\n')
		digest = sha256(raw)
		evidence_id = kind + '-' + digest
		planning_evidence_root.mkdir(parents=True, exist_ok=True)
		path = planning_evidence_root / (evidence_id + '.json')
		if path.exists():
			_require(path.read_bytes() == raw, 'Retained planning evidence was altered')
		else:
			_write_record(path, value)
		return (evidence_id, digest)

	def read_planning_evidence(kind, evidence_id, evidence_sha256=None):
		_require(isinstance(evidence_id, str) and re.fullmatch(re.escape(kind) + '-[0-9a-f]{64}', evidence_id) is not None, 'Planning evidence identity is invalid')
		digest = evidence_id[len(kind) + 1:]
		_require(evidence_sha256 is None or evidence_sha256 == digest, 'Planning evidence digest differs from its identity')
		try:
			with (planning_evidence_root / (evidence_id + '.json')).open('rb') as stream:
				raw = require_record_bytes(stream.read(MAX_OUTPUT + 1))
			value = json.loads(raw.decode('utf-8'))
		except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
			raise ValidationError('Retained planning evidence is unavailable or invalid') from exc
		_require(sha256(raw) == digest, 'Retained planning evidence bytes differ from their identity')
		_require(isinstance(value, dict) and value.get('kind') == kind, 'Retained planning evidence is malformed')
		return value

	def planning_resource_request(request):
		_require(isinstance(request, dict) and set(request) == {'operation', 'binding', 'observed_at', 'producer_implementation_sha256'} and request['operation'] == 'observe_planning_resources', 'Planning resource request is malformed')
		configured_scope(request['binding'], resource_binding_keys, 'Planning resource')
		timestamp(request['observed_at'])

	def observe_host_resources(request):
		planning_resource_request(request)
		processors = os.cpu_count()
		_require(type(processors) is int and processors > 0, 'Host processor count is unobservable')
		capacity = min(processors, 1000)
		resources = [{'name': 'cpu', 'capacity': capacity}]
		request_sha256 = fingerprint('planning_resource_request', request)
		evidence_id, evidence_sha256 = retain_planning_evidence('host', {'kind': 'host', 'producer_id': host_producer_id, 'request': deepcopy(request), 'request_sha256': request_sha256, 'observed_at': request['observed_at'], 'measured_at': _clock_text(clock), 'host_capacity': capacity, 'resources': resources})
		return {'status': 'OBSERVED', 'producer_id': host_producer_id, 'evidence_id': evidence_id, 'evidence_sha256': evidence_sha256, 'request_sha256': request_sha256, 'observed_at': request['observed_at'], 'host_capacity': capacity, 'resources': deepcopy(resources)}

	def verify_host_observation(authentication, request):
		planning_resource_request(request)
		_require(isinstance(authentication, dict) and set(authentication) == {'producer_id', 'evidence_id', 'evidence_sha256', 'request_sha256'} and authentication['producer_id'] == host_producer_id, 'Host evidence authentication is malformed or foreign')
		value = read_planning_evidence('host', authentication['evidence_id'], authentication['evidence_sha256'])
		request_sha256 = fingerprint('planning_resource_request', request)
		_require(value.get('producer_id') == host_producer_id and value.get('request') == request and value.get('request_sha256') == request_sha256 == authentication['request_sha256'], 'Host evidence is not bound to this planning request')
		return {'status': 'VERIFIED', **deepcopy(authentication), 'observed_at': value['observed_at'], 'host_capacity': value['host_capacity'], 'resources': deepcopy(value['resources'])}

	def planning_observation_request(request):
		_require(isinstance(request, dict) and set(request) == {'provider', 'binding', 'observed_at'}, 'Planning observation request is malformed')
		_require(isinstance(request['provider'], dict) and set(request['provider']) == {'provider_id', 'implementation_sha256', 'verifier_implementation_sha256'}, 'Planning provider pin is malformed')
		configured_scope(request['binding'], planning_binding_keys, 'Planning observation')
		timestamp(request['observed_at'])
		return deepcopy(request)

	def open_pull_request_files(tickets):
		branches = {}
		for item in tickets:
			slug = re.sub('[^a-z0-9]+', '-', item['ticket'].lower()).strip('-')
			branches[github['branch_pattern'].format(ticket=item['ticket'], slug=slug)] = item['ticket']
		numbers = {}
		for pull in require_current_admission(None, admission_driver, effect=lambda: github_pages('repos/' + github['repository'] + '/pulls?state=open', 'items')):
			_require(isinstance(pull, dict) and type(pull.get('number')) is int and isinstance(pull.get('head'), dict), 'GitHub pull request observation is malformed')
			head = pull['head']
			ticket = branches.get(head.get('ref'))
			if ticket is None or not isinstance(head.get('repo'), dict) or head['repo'].get('id') != github['repository_id']:
				continue
			_require(ticket not in numbers, 'GitHub has more than one open pull request for ticket ' + ticket)
			numbers[ticket] = pull['number']
		result = {}
		for ticket in branches.values():
			if ticket not in numbers:
				result[ticket] = []
				continue
			files = require_current_admission(None, admission_driver, effect=lambda: github_pages('repos/' + github['repository'] + '/pulls/' + str(numbers[ticket]) + '/files', 'items'))
			_require(all((isinstance(entry, dict) and isinstance(entry.get('filename'), str) and entry['filename'] for entry in files)), 'GitHub pull request files are malformed')
			result[ticket] = sorted({entry['filename'] for entry in files})
		return result

	def observe_planning_backlog(request):
		request = planning_observation_request(request)
		inventory = require_current_admission(None, admission_driver, effect=lambda: observe_inventory(request['observed_at']))
		pr_files = require_current_admission(None, admission_driver, effect=lambda: open_pull_request_files(inventory['tickets']))
		tickets = []
		for item in inventory['tickets']:
			files = {'brief': list(item['paths']), 'open_pr': pr_files[item['ticket']], 'worktree_diff': []}
			status = 'open' if item['disposition'] == 'ELIGIBLE' else 'blocked'
			tickets.append({'ticket': {'key': item['ticket'], 'status': status}, 'components': [{'kind': kind, 'ticket_key': item['ticket'], 'binding': deepcopy(request['binding']), 'observed_at': request['observed_at'], 'files': files[kind]} for kind in ('brief', 'open_pr', 'worktree_diff')]})
		body = {'format': 'awf-backlog-provider-snapshot-1', 'complete': True, 'provider': deepcopy(request['provider']), 'binding': deepcopy(request['binding']), 'observed_at': request['observed_at'], 'tickets': tickets}
		evidence_id, _digest = retain_planning_evidence('backlog', {'kind': 'backlog', 'request': request, 'inventory_sha256': inventory['inventory_sha256'], 'snapshot': body})
		return {**deepcopy(body), 'authentication': {'evidence_id': evidence_id}}

	def verify_planning_backlog(authentication, request):
		request = planning_observation_request(request)
		_require(isinstance(authentication, dict) and set(authentication) == {'evidence_id'}, 'Planning backlog authentication is malformed')
		value = read_planning_evidence('backlog', authentication['evidence_id'])
		_require(value.get('request') == request, 'Planning backlog evidence is not bound to this request')
		return {'status': 'VERIFIED', 'evidence_id': authentication['evidence_id'], 'snapshot': deepcopy(value['snapshot'])}

	def observe_planning_events(request):
		# The controller derives project_start/files_changed itself. This adapter
		# sources no owner override events; owner chains arrive only from a
		# trusted host and are re-authenticated by verify_planning_owner.
		request = planning_observation_request(request)
		body = {'binding': deepcopy(request['binding']), 'observed_at': request['observed_at'], 'events': []}
		evidence_id, _digest = retain_planning_evidence('events', {'kind': 'events', 'request': request, 'snapshot': body})
		return {**deepcopy(body), 'authentication': {'evidence_id': evidence_id}}

	def verify_planning_events(authentication, request):
		request = planning_observation_request(request)
		_require(isinstance(authentication, dict) and set(authentication) == {'evidence_id'}, 'Planning event authentication is malformed')
		value = read_planning_evidence('events', authentication['evidence_id'])
		_require(value.get('request') == request, 'Planning event evidence is not bound to this request')
		return {'status': 'VERIFIED', 'evidence_id': authentication['evidence_id'], 'snapshot': deepcopy(value['snapshot'])}

	def verify_planning_owner(owner_source, request):
		_require(isinstance(request, dict) and set(request) == {'binding', 'actor_id', 'raw_body_sha256', 'requested', 'now'}, 'Planning owner verification request is malformed')
		_require(isinstance(owner_source, dict) and owner_source.get('channel') == 'github_pr_comment' and type(owner_source.get('comment_id')) is int and owner_source['comment_id'] > 0, 'Planning owner source is not a GitHub comment')
		_require(owner_source.get('binding') == request['binding'] and owner_source.get('actor_id') == request['actor_id'] and owner_source.get('raw_body_sha256') == request['raw_body_sha256'], 'Planning owner source differs from the verification request')
		comment, _etag, _provider_time = require_current_admission(None, admission_driver, effect=lambda: gh_json_etag('repos/' + github['repository'] + '/issues/comments/' + str(owner_source['comment_id'])))
		_require(isinstance(comment, dict) and comment.get('id') == owner_source['comment_id'] and isinstance(comment.get('user'), dict) and isinstance(comment.get('node_id'), str) and comment['node_id'], 'GitHub owner comment is malformed')
		body = comment.get('body')
		_require(isinstance(body, str) and comment['user'].get('id') == request['actor_id'] and body == owner_source.get('raw_body') and sha256(body.encode('utf-8')) == request['raw_body_sha256'], 'GitHub owner comment differs from the recorded owner source')
		_require(comment.get('created_at') == comment.get('updated_at') == owner_source.get('created_at'), 'GitHub owner comment was edited or differs from its recorded time')
		return {'status': 'VERIFIED', 'actor_id': request['actor_id'], 'binding': deepcopy(request['binding']), 'raw_body_sha256': request['raw_body_sha256'], 'source_id': 'github-comment:' + comment['node_id'], 'observed_at': _clock_text(clock)}

	reporting_secret_refs = []
	def configure_reporting(operating, binding, *, repository_root=None):
		from agentic.reporting.platform import build_reporting_providers
		from agentic.operating import OperatingSnapshot, GOVERNANCE
		from agentic.budgeting import policy_repository_root
		_require(isinstance(operating, OperatingSnapshot),
			'REPORT_ACCEPTED_POLICY_REQUIRED')
		_require(repository_root is not None, 'REPORT_ACCEPTED_POLICY_REQUIRED')
		policy_root = policy_repository_root(repository_root, operating)
		governance = load_yaml((policy_root / GOVERNANCE).read_bytes())
		accepted = dict(project=github['project_id'], repository=str(github['repository_id']), scope_revision=github['scope_sha256'])
		_require(binding == accepted, 'REPORT_SCOPE_BINDING_MISMATCH')
		providers = build_reporting_providers(config.get('reporting'), operating, binding,
			repository_root=policy_root, governance=governance,
			http=config.get('_reporting_http'), clock=lambda: _clock_text(clock))
		# Keep admitted references only; never cache resolved credential bytes.
		reporting_secret_refs[:] = [p.binding['secret_ref'] for p in providers.values()]
		return providers

	def reporting_request(request):
		_require(isinstance(request, dict) and set(request) == {'binding', 'observed_at'}, 'REPORT_SOURCE_ENVELOPE_INVALID')
		_require(request['binding'] == dict(project=github['project_id'], repository=str(github['repository_id']),
			scope_revision=github['scope_sha256']), 'REPORT_SCOPE_BINDING_MISMATCH')
		timestamp(request['observed_at'])

	def observe_reporting_sources(request):
		from agentic.reporting.bounded import source_timeout
		reporting_request(request)
		inventory = deepcopy(inventory_cache)
		_require(inventory.get('observed_at') == request['observed_at'], 'REPORT_CURRENT_INVENTORY_REQUIRED')
		# The existing authenticated controller inventory is the ticket source.
		# It supplies no project history, estimates, Jira Done or review authority.
		tickets, actions = [], []
		for item in inventory['tickets']:
			tickets.append(dict(key=item['ticket'], kind='implementation', state='UNKNOWN',
				actor=item['actor'], activity=item['activity'], planning_observed=False))
			if item['disposition'] == 'BLOCKED' and item['actor'] == 'owner':
				actions.append(dict(id=item['ticket'], decision=item['next_action'], owner=item['actor'],
					due='Owner response required', reason=item['reason'], options=[item['next_action'], 'Park'],
					resume=item['resume_trigger']))
		source = config.get('reporting_sources')
		prs = None
		if source is not None:
			_require(isinstance(source, dict) and set(source) == {'binding', 'pull_requests'}
				and source['binding'] == request['binding'], 'REPORT_SOURCE_BINDING_MISMATCH')
			ids = source['pull_requests']
			_require(isinstance(ids, list) and len(ids) <= 100 and len(set(ids)) == len(ids)
				and all(type(n) is int and n > 0 for n in ids), 'REPORT_SOURCE_PR_SCOPE_REQUIRED')
			prs = []
		def reporting_prs():
			# Reporting owns this observation deadline, independently of dispatch
			# and delivery. Bound the actual child, including automatic pagination.
			values, page = [], 1
			for _ in range(MAX_PAGES):
				path = _append_page('repos/' + github['repository'] + '/pulls?state=closed', page, gh_page_size)
				response = _json_output(require_current_admission(None, admission_driver, effect=lambda: command(gh_executable,
					['api', '--hostname', 'github.com', '--method', 'GET', '--paginate', '--slurp', path],
					timeout_override=min(MAX_SECONDS, source_timeout()))))
				source_timeout()
				if isinstance(response, list):
					_require(len(response) <= MAX_PAGES and all(isinstance(part, list) for part in response),
						'REPORT_SOURCE_PAGINATION_INVALID')
					values.extend(item for part in response for item in part)
					complete = True
				else:
					items, complete, next_page = _page_items(response, key='items', page_size=gh_page_size)
					values.extend(items)
					page = next_page or page + 1
				_require(len(values) <= 10000, 'REPORT_SOURCE_ITEM_BOUND')
				if complete:
					return values
			raise ValidationError('REPORT_SOURCE_PAGE_BOUND')
		source_coverage = dict(status='VERIFIED')
		try:
			observed_prs = require_current_admission(None, admission_driver, effect=lambda: reporting_prs()) if source is not None else []
		except Exception:
			# Preserve verified inventory while refusing incomplete PR totals.
			# Never retain provider errors, partial counts or credential excerpts.
			prs, observed_prs = None, []
			source_coverage = dict(status='PARTIAL', reason='REPORT_SOURCE_INCOMPLETE_OR_DEADLINE')
		for pr in observed_prs:
			if pr.get('merged_at') and pr.get('number') in ids:
				prs.append(dict(id=str(pr['id']), number=pr['number'], url=pr['html_url'],
					merged_at=pr['merged_at'], merge_commit=pr.get('merge_commit_sha'), head=pr.get('head', {}).get('sha')))
		records = dict(binding=deepcopy(request['binding']), created_at=request['observed_at'],
			included=[t['key'] for t in tickets], excluded=[], tickets=tickets, prs=prs,
			source_coverage=source_coverage,
			summary='Current controller inventory; project history, estimates and Jira reconciliation unavailable',
			sources=[dict(field='tickets', observed_at=inventory['observed_at'], stale=False,
				source='controller-inventory:' + inventory['inventory_sha256'])])
		body = dict(binding=deepcopy(request['binding']), observed_at=request['observed_at'], records=records, owner_actions=actions)
		from agentic.reporting.safety import safe_report
		body = safe_report(body, trusted_keys=True, secret_refs=reporting_secret_refs)
		evidence_id, _digest = retain_planning_evidence('reporting', dict(kind='reporting', request=request, snapshot=body))
		return dict(**deepcopy(body), authentication={'evidence_id': evidence_id})

	def verify_reporting_sources(authentication, request):
		reporting_request(request)
		_require(isinstance(authentication, dict) and set(authentication) == {'evidence_id'}, 'REPORT_SOURCE_AUTHENTICATION_REQUIRED')
		value = read_planning_evidence('reporting', authentication['evidence_id'])
		_require(value.get('request') == request, 'REPORT_SOURCE_BINDING_MISMATCH')
		return dict(status='VERIFIED', evidence_id=authentication['evidence_id'], snapshot=deepcopy(value['snapshot']))

	def verify_reporting_link(url):
		# Only canonical PR links read from this repository are admitted here.
		return isinstance(url, str) and re.fullmatch(re.escape('https://github.com/' + github['repository'] + '/pull/') + r'[1-9][0-9]*', url) is not None

	dispatch_ticket.configure_budgeting = configure_budgeting
	# Preserve the legacy default-OFF factory interface. Reporting transport
	# bindings opt into these additional executable ports; operating mode alone
	# cannot register them. Missing providers are refused by production.
	reporting_ports = dict(configure_reporting=configure_reporting, observe_reporting_sources=observe_reporting_sources,
		verify_reporting_sources=verify_reporting_sources, verify_reporting_link=verify_reporting_link) if 'reporting' in config else {}
	usage_ports = dict(configure_usage=configure_usage, create_ticket=create_ticket, observe_usage_assignee=observe_usage_assignee,
		verify_usage_assignee=verify_usage_assignee) if 'usage' in config or '_usage_services' in config else {}
	return {**usage_ports, **reporting_ports, 'observe_inventory': observe_inventory, 'observe_reservations': observe_reservations, 'observe_replan_trigger': observe_replan_trigger, 'dispatch_ticket': dispatch_ticket, 'observe_dispatch': observe_dispatch, 'observe_dispatch_quiescence': observe_dispatch_quiescence, 'deliver_status': deliver_status, 'observe_publication': observe_publication, 'observe_overlap_allowance': observe_overlap_allowance, 'observe_overlap_conflict': observe_overlap_conflict, 'observe_overlap_sync_inventory': observe_overlap_sync_inventory, 'sync_writer': sync_writer, 'reconcile_overlap_sync': reconcile_overlap_sync, 'observe_provider_identity': provider_identity, 'observe_issue_identity': observe_issue_identity, 'observe_issue_policy': observe_issue_policy, 'observe_jira_operation_identity': observe_jira_operation_identity, 'read_assignment': read_assignment, 'read_current_status': read_current_status, 'write_transition': write_transition, 'read_transition': read_transition, 'reconcile_merged_ticket': reconcile_merged_ticket, 'fetch_scope_page': fetch_scope_page, 'observe_accepted_project_config': observe_accepted_project_config, 'observe_closeout_record': observe_closeout_record, 'observe_jira_reconciliation': observe_jira_reconciliation, 'observe_host_resources': observe_host_resources, 'verify_host_observation': verify_host_observation, 'observe_planning_backlog': observe_planning_backlog, 'verify_planning_backlog': verify_planning_backlog, 'observe_planning_events': observe_planning_events, 'verify_planning_events': verify_planning_events, 'verify_planning_owner': verify_planning_owner}

def build_adapters(config):
	return _build(config)
