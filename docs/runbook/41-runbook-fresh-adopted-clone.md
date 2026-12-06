# Fresh clone of an adopted project

Version 1.9.6. An adopted repository contains AWF's installed files and accepted
adoption receipt. Its ignored `.agentic/.venv` runtime belongs to one machine;
Git does not copy it. Provisioning that runtime is the only recovery step.
No PR or commit results, and the adoption receipt and receipt-changing commit
stay unchanged. Existing release trust and adoption acceptance still apply;
provisioning grants no authority and enables no adapter.

Use a host Python matching the verified wheelhouse's Python and platform tags.
For example, `cp312` requires CPython 3.12; `abi3` wheels permit compatible newer
CPython versions. The command rejects incompatible or ambiguous tags before
staging. The host needs only Python's standard library: install nothing into it.
Supply an absolute wheelhouse directory containing only wheels whose complete
SHA-256 hashes and versions match the clone's `.agentic/requirements.lock`.
Obtain these verified wheels through your existing offline distribution process;
do not include checksum text files or other artifacts in the wheelhouse.

From the clone root, replace the absolute project and wheelhouse placeholders:

```powershell
py -3.12 -B -I .agentic/scripts/workflow.py --root 'ABS_PROJECT' provision-runtime --wheelhouse 'ABS_WHEELHOUSE'
```

On POSIX, use the corresponding host interpreter:

```sh
python3.12 -B -I .agentic/scripts/workflow.py --root '/absolute/project' provision-runtime --wheelhouse '/absolute/wheelhouse'
```

Success exits 0 and prints `Interpreter:` and `Entry point:` absolute paths,
as doctor does. Invalid input exits 2 with `REFUSED`. Provisioning builds
and validates a fresh offline stage, then compares every existing file and the
complete file set without executing the existing interpreter or importing it.
Identical runtimes report `REUSED` and keep their filesystem identity and bytes;
differences report `REPLACED` with a reason. POSIX permits matching top-level
`lib64 -> lib` symlinks on both sides, never followed. Every other link, junction
or special file prevents reuse. POSIX file and directory permission bits must
match, including the runtime root; group/world-writable existing entries prevent
reuse even if the fresh stage matches. Windows does not compare POSIX modes.
Decisions appear on stdout and stderr.
In 1.9.7, each no-change `REUSED` run retains its fresh verification stage as
`.agentic/.venv.unused-stage-<uuid>`; repeated runs leave one each. After moving
a project, the first run reports `REPLACED` and retains the previous runtime as
`.agentic/.venv.backup-<uuid>`. Neither retained directory is used. No runtime is
recursively deleted: pathname recursive deletion is refused pending AWF-258's
handle-bound recursive deletion in a later release.
It writes only `.agentic/.venv`, its staging/backup/unused-stage siblings and the Git-ignored installer
lock `.agentic-install/lock`. Replacement retains the
previous runtime in a named backup sibling. Provisioning prints a stderr
WARNING naming that exact path; doctor and status repeat this advisory warning
without changing CONFIGURED/ACTIVE decisions. Doctor/status classify sibling
names as REUSED, REPLACED or REFUSED residue, explicitly untrusted; these are
neither authenticated execution history nor proof of current runtime integrity.
Unused stages receive the same warning and exact cleanup commands as backups.
Neither is ignored by Git
and must not be committed. Once satisfied that the selected runtime works, either
retained directory is safe to remove with its printed PowerShell or POSIX cleanup
command; substitute the exact reported path below:

```powershell
Remove-Item -LiteralPath 'ABS_PROJECT/.agentic/.venv.backup-ID' -Recurse -Force
```

```sh
rm -rf -- '/absolute/project/.agentic/.venv.backup-ID'
```

Failures retain available recovery endpoints and report them too.
It does not rewrite configuration, provenance or the adoption receipt, or run
bootstrap, upgrade, Git or a provider command.

Use the printed interpreter with `-B -I`, the printed entry point, and
`--root ABS_PROJECT status --require-active` for normal operation. Windows uses
`.venv/Scripts/python.exe`; POSIX uses `.venv/bin/python`. Optional local checks
are `verify-installation`, `validate-config`, `doctor` and `git status --porcelain`.
`ACTIVE` still requires independent release trust and observed accepted default
branch bytes; unrelated missing provider evidence is not repaired by provisioning.
Supply trust through `--release-source` with `--expected-manifest-sha256`, or an installed host skill receipt.

Windows study: four AWF builds, 804 files each. Same-path builds matched exactly;
different-path and staging/final builds differed only in `Scripts/activate`,
`activate.bat` and `activate.fish`. Comparison regenerates only these whole lines:
activate's cygpath assignment, exported VIRTUAL_ENV, VIRTUAL_ENV_PROMPT and PS1;
bat's VIRTUAL_ENV, PROMPT and VIRTUAL_ENV_PROMPT assignments; fish's VIRTUAL_ENV,
VIRTUAL_ENV_PROMPT and prompt printf. Quoting and line endings remain exact.
POSIX comparison likewise normalizes only `bin/activate`, `activate.csh` and
`activate.fish`: their VIRTUAL_ENV, VIRTUAL_ENV_PROMPT and shell prompt lines,
including bash's cygpath branch where present in Python 3.12+.
Before replacement, safe writes regenerate these exact lines in the stage for
the final `.venv` path and prompt. Missing expected staging text or staging text
in an unexpected file or line refuses with `RUNTIME_ACTIVATION_*`, including
the bare staging directory name outside activation scripts in any separator form; other files
are never rewritten. Existing scripts must name the final path to be reusable;
stale activation paths cause replacement. All other bytes remain exact, including
both Windows launcher executables (no embedded path differences observed),
`pyvenv.cfg`, shebangs and RECORD. No executable normalization is allowed.
POSIX interpreter bytes and the full file/directory set still compare exactly;
the sole alias exception is the matching top-level `lib64 -> lib` pair.
