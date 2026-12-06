"""Check real release documentation budgets, operational versions and prompts."""
from pathlib import Path
import os
import re
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / '.agentic/lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentic import VERSION, ValidationError
from agentic.installer import install_owned_path
from generate_prompts import render_prompts

PORTABLE_SKILL_WORD_LIMIT = 600


# A second view for release claims only; never use it for word accounting.
# Preserve technical atoms while exposing comma/hyphen-separated release prose.
PROSE_BOUNDARIES = re.compile(
    r"(?P<ticks>`+)(?:(?!(?P=ticks)).)*?(?P=ticks)"
    r"|https?://[^\s`<>]+"
    r"|\b(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:md|py|json|ya?ml|txt|lock|ps1|zip|html)\b"
    r"|(?P<version>\bv?\d+(?:\.\d+)+(?:-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?\b)"
    r"|\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b"
    r"|(?<!\w)--[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b"
    r"|(?P<join>(?<=[^\W_])[-,](?=[^\W_]))",
    re.S,
)


def split_glued_prose(body, *, split_version_suffix=False):
    """Expose prose separators without discarding code or technical tokens."""
    def boundary(match):
        if match.group('join'):
            return ' '
        if split_version_suffix and match.group('version'):
            return re.sub('-', ' ', match.group())
        return match.group()

    return PROSE_BOUNDARIES.sub(boundary, body)


def count_words(body):
    """Distribution and hygiene count all whitespace-delimited Markdown tokens."""
    return len(body.split())


# Prose checks apply to Markdown/text, independently of word budgets and
# historical-version exemptions. Mask explicit technical syntax, retaining
# offsets/newlines so every finding identifies the original file and line.
PROSE_CODE = (
    r"^[ \t]{0,3}(?P<backticks>`{3,})[^\n]*\n.*?(?:^[ \t]{0,3}(?P=backticks)`*[ \t]*(?:\n|$)|\Z)"
    r"|^[ \t]{0,3}(?P<tildes>~{3,})[^\n]*\n.*?(?:^[ \t]{0,3}(?P=tildes)~*[ \t]*(?:\n|$)|\Z)"
    r"|(?P<ticks>`+)(?:(?!(?P=ticks)).)*?(?P=ticks)"
)
PROSE_OPTION = r"(?<!\w)--[A-Za-z][A-Za-z0-9_-]*(?:=[^\s`<>]+)?"
PROSE_TECHNICAL = re.compile(
    PROSE_CODE
    + r"|(?<=\]\()[^\s)]+"
    r"|\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s`<>]+"
    + "|" + PROSE_OPTION
    + r"|(?<![\w/])(?:[A-Za-z0-9_@,.-]+/)*[A-Za-z0-9_@,-]+\.[A-Za-z][A-Za-z0-9.]*\b"
    r"|\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b"
    r"|\b[a-z]+(?:[A-Z][a-z0-9]*)+\b"
    r"|\bv?\d+(?:[.,]\d+)*(?:-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?\b",
    re.S | re.M,
)
# Normalize only the classification view; source bytes and word counts stay intact.
PROSE_COMMAS = {',', '\uff0c', '\ufe50', '\u3001', '\u060c'}


def prose_token_core(match, *, mask_options=False):
    """Trim all Unicode punctuation/formatting edges, preserving offsets."""
    token = match.group()
    start, end = 0, len(token)

    def edge(character):
        return (unicodedata.category(character).startswith("P")
                or character in '*_~\u2212')

    # Consume mixed edges until stable; internal punctuation stays untouched.
    while start < end and edge(token[start]):
        if mask_options:
            option = re.match(PROSE_OPTION, token[start:])
            if option:
                return ' ' * (start + option.end()) + token[start + option.end():]
        start += 1
    while end > start and edge(token[end - 1]):
        end -= 1
    return ' ' * start + token[start:end] + ' ' * (len(token) - end)


GLUED_COMMA = re.compile(r"(?<=[^\W\d_]),(?=[^\W\d_])")
# Deliberately conservative, syntactic 'dictionary-style' rule: an entire
# chain of >=5 ASCII lowercase words, EACH >=3 letters. No dictionary lookup
# or compound allowlist. Shipped four-word compounds (base-plus-declared-changes,
# three-hundred-thousand-token) justify five as the conservative boundary.
# Shorter compounds and linking words like 'in',
# 'of', 'to' remain accepted (well-known, read-only, human-in-the-loop).
# Longer qualifying compounds must use spaces or explicit technical markup.
GLUED_HYPHEN = re.compile(r"(?<![\w./-])[a-z]{3,}(?:-[a-z]{3,}){4,}(?![\w./-])")


def glued_prose(body):
    """Return (original line, code) for comma glue and long plain-word chains."""
    # Preserve explicit code scopes before stripping token edges: fences and
    # spans can cross whitespace. All other technical exemptions see the core.
    prose = re.sub(PROSE_CODE, lambda m: re.sub(r'[^\n]', ' ', m.group()),
                   body, flags=re.S | re.M)
    prose = ''.join('-' if unicodedata.category(character) == 'Pd' or character in '-\u2212'
                    else ',' if character in PROSE_COMMAS else character
                    for character in prose)
    # Mask explicit options through mixed punctuation/Markdown edges before
    # their leading dashes are stripped. Then trim every remaining edge.
    prose = re.sub(r'\S+', lambda m: prose_token_core(m, mask_options=True), prose)
    prose = re.sub(r'\S+', prose_token_core, prose)
    prose = PROSE_TECHNICAL.sub(lambda m: re.sub(r'[^\n]', ' ', m.group()), prose)
    findings = set()
    for pattern, code in ((GLUED_COMMA, 'GLUED_COMMA_PROSE'),
                          (GLUED_HYPHEN, 'GLUED_HYPHEN_PROSE')):
        for match in pattern.finditer(prose):
            findings.add((prose.count('\n', 0, match.start()) + 1, code))
    return sorted(findings)

HISTORY = {'CHANGELOG.md', 'MANIFEST.md', 'MANIFEST.json',
           '17-RED-TEAM-DISPOSITION.md', '19-RELEASE-VALIDATION.md'}
HISTORICAL_PILOT_DOCUMENTS = {
    '.agentic/benchmarks/native/EVALUATION-v1.8.2.md',
    '.agentic/benchmarks/native/EVALUATION-v1.8.3.md',
    '.agentic/benchmarks/native/EVALUATION-v1.8.4.md',
    '.agentic/benchmarks/native/RESULTS-v1.8.4.md',
    '.agentic/benchmarks/native/EVALUATION-v1.8.7.md',
    '.agentic/benchmarks/native/EVALUATION-v1.8.8.md',
    '.agentic/benchmarks/native/EVALUATION-v1.9.0.md',
    '.agentic/benchmarks/native/review-policy-cases.json',
    '.agentic/benchmarks/native/routine-cases.json',
}
SCAN_SUFFIXES = {'.md', '.py', '.yaml', '.yml', '.json', '.lock', '.ps1', '.txt'}
# Narrow signatures of common UTF-8 punctuation decoded as Windows-1252 and
# re-encoded. Valid UTF-8 alone cannot detect this corruption. Escaped source
# keeps these regression signatures from containing their own damaged text.
MOJIBAKE_SIGNATURES = {
    '\u00e2\u20ac\u201c', '\u00e2\u20ac\u201d',  # en/em dash
    '\u00e2\u20ac\u02dc', '\u00e2\u20ac\u2122',  # single quotes
    '\u00e2\u20ac\u0153', '\u00e2\u20ac\u009d',  # double quotes
    '\u00e2\u20ac\u00a6', '\u00c2\u00a0', '\ufffd',
}
LONG_FORM = {'SPECIFICATION.md', '.agentic/docs/20-NEW-PROJECT-SETUP.md',
             '.agentic/docs/21-EXISTING-PROJECT-ADOPTION.md',
             '.agentic/docs/22-AUTOMATED-REVIEW-LOOP.md',
             '.agentic/docs/34-CONTINUOUS-CONTROLLER.md',
             '.agentic/docs/25-GIT-LINE-ENDINGS-AND-PROJECT-MIGRATION.md',
             '.agentic/docs/26-LOCAL-DISCOVERY-AND-ADOPTION.md',
             '.agentic/docs/27-MODEL-ROUTING.md'}
PROMPT_PATHS = {'.agentic/prompts', 'scripts/prompt_templates'}
SHOWCASE_PREFIXES = ('docs/showcase/',)
SHOWCASE_PATHS = {
    'docs/AWF-1.8.9-Showcase-Presentation.html',
    'docs/AWF-1.9.1-Showcase-Presentation.html',
    'docs/AWF-1.9.2-Speaker-Script.md',
    'docs/AWF-Showcase-Presentation-Plan.md',
    'Claude outputs/AWF-1.9.2-Speaker-Script.md',
}
HISTORICAL_RELEASE_ARTIFACTS = {
    # Retained 1.9.5 guides and their dated source observations.
    'docs/AWF-1.9.5-User-Interface.md',
    'docs/AWF-1.9.5-Whats-New.md',
    'docs/runbook/00-runbook-introduction.md',
    'docs/runbook/07-runbook-distribution-and-source-preparation.md',
    'docs/runbook/10-runbook-windows-powershell.md',
    'docs/runbook/11-runbook-macos-posix-shell.md',
    'docs/runbook/12-runbook-linux-posix-shell.md',
    'docs/runbook/INDEX.md',
    '.agentic/validation/five-slot-adversarial-regressions.json',  # Historical inventory ID; jk-slack-0606 item 1
    'Claude outputs/awf192-critic-prompt.md',
    'Claude outputs/awf192-fix1-prompt.md',
    'Claude outputs/awf192-fix2-prompt.md',
}
VERSION_TOKEN = r'(?P<version>\d+\.\d+(?:\.\d+)?)(?!\d|\.\d)'
# Match release meaning, not bare numbers: requirements such as PyYAML==6.0.2,
# schema URNs and the compact AWF1.2 authorization wire format are independent.
RELEASE_PATTERNS = [
    re.compile(r'\b(?:AWF|AWT|Agentic Workflow(?: Framework)?)\s+(?:release\s+)?v?' + VERSION_TOKEN, re.I),
    re.compile(r'\b(?:agentic-workflow-template-v|AWF-(?:SKILL-v|v)|awf-(?:runtime-|venv-)?v?)' + VERSION_TOKEN, re.I),
    re.compile(r'\b(?:use\s+template|template\s+release|workflow\s+release)\s+v?' + VERSION_TOKEN, re.I),
    re.compile(r'\b(?:managed|same-version)\s+v?' + VERSION_TOKEN + r'\s+(?:workflow|installation)', re.I),
    re.compile(r'^\s*(?:#+\s*)?Version\s+v?' + VERSION_TOKEN, re.I | re.M),
    re.compile(r'[\x22\x27]?(?:template_version|expected_workflow_version|bundled_awf_version)[\x22\x27]?\s*[:=]\s*[\x22\x27]?' + VERSION_TOKEN, re.I),
    re.compile(r'--version(?:\s+|=)[\x22\x27]?v?' + VERSION_TOKEN, re.I),
]


def version_tuple(value):
    if not isinstance(value, str) or re.fullmatch(r'\d+\.\d+\.\d+', value) is None:
        raise ValidationError('Release hygiene needs a three-part runtime VERSION')
    return tuple(map(int, value.split('.')))


def showcase_material(relative):
    name = relative.as_posix()
    return name in SHOWCASE_PATHS or any(name.startswith(prefix) for prefix in SHOWCASE_PREFIXES)


def word_budget(relative):
    """Per-file Markdown limits; generated manifest stays visible but uncapped."""
    name = relative.as_posix()
    if name == 'global/awf-portable/SKILL.md':
        return PORTABLE_SKILL_WORD_LIMIT, 'portable_skill'
    if relative.name == 'MANIFEST.md':
        return None, 'generated_manifest'
    if showcase_material(relative):
        return None, 'showcase_material'
    if relative.parent.as_posix() in PROMPT_PATHS or name in {
            '.agentic/review-loop/critic-prompt.md', '.agentic/review-loop/worker-prompt.md'}:
        return 350, 'native_prompt'
    if name in LONG_FORM or relative.name == 'SPECIFICATION.md' or 'RUNBOOK' in relative.name.upper():
        return 1200, 'specification_or_runbook'
    return 800, 'documentation'


def stale_versions(body, current):
    """Older explicitly operational releases, across minor AND major boundaries."""
    current_tuple = version_tuple(current)
    # References to retained migration/disposition documents are historical links.
    body = re.sub(r'(?:MIGRATION-|RED-TEAM-DISPOSITION-v)[A-Za-z0-9.>_-]+\.md', '', body)
    for path in SHOWCASE_PATHS | HISTORICAL_RELEASE_ARTIFACTS:
        body = body.replace(path, '')
    if 'urn:awf:1.2:' in body:
        body = body.replace('Agentic Workflow 1.2 —', 'Authorization protocol —')
        body = body.replace(r'Agentic Workflow 1.2 \u2014', 'Authorization protocol')
    found = set()
    # Keep every original scan (including commands and code), then check prose
    # boundaries too. Historical path removal above applies to both views.
    scan_body = body + '\n' + split_glued_prose(body, split_version_suffix=True)
    for pattern in RELEASE_PATTERNS:
        for match in pattern.finditer(scan_body):
            value = match.group('version')
            parts = tuple(map(int, value.split('.')))
            comparison = current_tuple[:len(parts)]
            if parts < comparison:
                found.add(value)
    return sorted(found)


def hygiene_files(root):
    """List checked files while pruning repository and installer-owned trees."""
    root = Path(root)
    files = []
    for directory, names, filenames in os.walk(root):
        relative_directory = Path(directory).relative_to(root)
        kept = []
        for name in sorted(names):
            relative = (relative_directory / name).as_posix()
            if name in {'.git', '.tmp-tests'} or install_owned_path(relative + '/'):
                continue
            kept.append(name)
        names[:] = kept
        for name in sorted(filenames):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if not install_owned_path(relative):
                files.append(path)
    return sorted(files)


def check_release(root=ROOT, version=None):
    root = Path(root)
    current = version or VERSION
    version_tuple(current)
    problems, budgets = [], []
    total_words = manifest_words = 0
    files = hygiene_files(root)
    for path in files:
        rel = path.relative_to(root)
        if path.suffix.lower() == '.md':
            words = count_words(path.read_text(encoding='utf-8'))
            cap, category = word_budget(rel)
            total_words += words
            if category == 'generated_manifest':
                manifest_words += words
            elif cap is not None and words > cap:
                problems.append(f'{rel.as_posix()}: documentation budget exceeded: {words} > {cap} words ({category})')
            budgets.append({'path': rel.as_posix(), 'words': words, 'limit': cap, 'category': category})
        if path.suffix.lower() not in SCAN_SUFFIXES:
            continue
        body = path.read_text(encoding='utf-8')
        if path.suffix.lower() in {'.md', '.txt'} and 'tests' not in rel.parts:
            for line, code in glued_prose(body):
                problems.append(f'{rel.as_posix()}:{line}: {code}: insert spaces between prose words')
        # History/tests are exempt from operational-version checks, not from
        # accidental text corruption; deliberate fixtures use Unicode escapes.
        if any(marker in body for marker in MOJIBAKE_SIGNATURES):
            problems.append(rel.as_posix() + ': suspected mojibake or replacement character; inspect original text')
        historical_validation = rel.parts[:3] == ('.agentic', 'validation', 'history') and path.suffix == '.json'
        if showcase_material(rel) or ('tests' in rel.parts or historical_validation or path.name in HISTORY
                or rel.as_posix() in HISTORICAL_PILOT_DOCUMENTS
                or rel.as_posix() in HISTORICAL_RELEASE_ARTIFACTS
                or path.name.startswith(('MIGRATION-', 'RED-TEAM-DISPOSITION-'))):
            continue
        stale = stale_versions(body, current)
        if stale:
            problems.append(rel.as_posix() + ': stale operational release version: ' + ', '.join(stale))
    gitignore = root / '.gitignore'
    if gitignore.is_file() and '.tmp-tests/' not in {
            line.strip() for line in gitignore.read_text(encoding='utf-8').splitlines()}:
        problems.append('.gitignore: .tmp-tests/ must ignore local self-test output')
    if current == VERSION:
        prompts = render_prompts(root)
    else:
        # Explicit version override supports major-release regression fixtures.
        prompts = {p.stem + '.md': p.read_text(encoding='utf-8').replace('{{VERSION}}', current)
                   for p in sorted((root / 'scripts/prompt_templates').glob('*.md'))}
    if set(prompts) != {'controller.md', 'worker.md', 'critic.md', 'amendment.md', 'specialist-reviewer.md',
                        'specification-create.md', 'specification-critic.md'}:
        problems.append('role prompt template catalog incomplete')
    for name, expected in prompts.items():
        actual = root / '.agentic/prompts' / name
        if not actual.is_file() or actual.read_text(encoding='utf-8') != expected:
            problems.append('.agentic/prompts/' + name + ': regenerate from runtime VERSION ' + current)
    for path in [root / 'AGENTS.md', root / 'README.md', *(root / '.agentic/docs').glob('*.md')]:
        if not path.is_file():
            problems.append(str(path.relative_to(root)) + ': required document missing')
            continue
        body = re.sub(r'```.*?```', '', path.read_text(encoding='utf-8'), flags=re.S)
        current_header = re.search(r'^Version (\d+\.\d+\.\d+)', body, re.M)
        if current_header and current_header.group(1) != current:
            problems.append(str(path.relative_to(root)) + ': current version header differs from runtime VERSION')
        if len(re.findall(r'^# ', body, re.M)) > 1:
            problems.append(str(path.relative_to(root)) + ': multiple document H1 headings')
    if problems:
        raise ValidationError('Release hygiene failed:\n' + '\n'.join(problems))
    return {'status': 'PASS', 'version': current, 'prompts': len(prompts),
            'documentation_words': total_words - manifest_words,
            'markdown_total_words': total_words, 'generated_manifest_words': manifest_words,
            'documentation_file_budgets': budgets}


if __name__ == '__main__':
    import json
    print(json.dumps(check_release()))
