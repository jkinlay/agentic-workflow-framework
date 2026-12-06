"""Deterministic advisory test-integrity flags from two immutable Git trees.

Standalone only: nothing here admits/refuses a review or changes governance.
A completed empty report is explicit; absence of a report means not run. PARTIAL
means changed-source coverage limitations, never a pass. Unchanged-source
limitations are summarized without locations and still make exact collection
unknown. COMPLETED is analysis completion, not a collection or review verdict.
Reports retain every entry within 64 KiB of ASCII pretty JSON (including
CRLF and the final newline); only limitations and summaries may be truncated.
Entries that cannot fit produce REFUSED_REPORT_TOO_LARGE with their count,
not an incomplete report. Added files exempt only assertion aliases outside
local counting scope: assertion reductions require a base counterpart. Skip
and discovery uncertainty remain. require_head voids stale-head reuse.

Python defaults: test*.py / *_test.py; top-level test functions, Test* pytest
classes and unittest TestCase methods (including locally resolvable subclasses).
Assertions are AST assert statements, pytest.raises and self/cls.assert* calls
(including local callable aliases), excluding nested helpers. Counts are syntactic,
not semantic: a pure rename flags the old tests;
assertions moved into helpers still flag a reduction. A critic should inspect
both revisions and record an explained rename/helper disposition against the
exact head, or request restoration; the generator never decides that outcome.

Collection is computed as static definitions only for plain discoverable tests;
parameters, custom collection, imports of test cases, inheritance or decorators
that cannot be resolved make runtime collection unknown (null). No imports,
plugins, test execution, model calls, timestamps or network operations occur.
Framework detection is a documented signature inventory, not universal language
recognition; unknown test-file extensions are explicitly unsupported. Runtime
assertions hidden in helpers, exec, generated tests, monkeypatching and custom
assertion libraries are outside this syntactic analysis. Unresolved callable
bindings in touched test files yield located PARTIAL coverage limitations.
"""
from __future__ import annotations

import ast
from collections import Counter
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import time
import threading
import tokenize

from . import ValidationError
from .child_process import GIT_RUNNER_POLICY, child_env
from .safeio import run_bounded

MAX_FILES = 10000
MAX_FILE_BYTES = 1024 * 1024
MAX_SOURCE_BYTES = 24 * 1024 * 1024
MAX_AST_NODES = 200000
MAX_SECONDS = 60
MAX_REPORT_BYTES = 65536
OID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
MARKERS = {"pytest.mark.skip", "pytest.mark.skipif", "pytest.mark.xfail",
           "pytest.skip", "pytest.xfail", "pytest.importorskip",
           "self.skipTest", "cls.skipTest", "unittest.TestCase.skipTest",
           "unittest.skip", "unittest.skipIf",
           "unittest.skipUnless", "unittest.expectedFailure", "unittest.SkipTest"}
COLLECTION_SWITCHES = {"__test__", "__unittest_skip__", "__unittest_skip_why__",
                       "collect_ignore", "collect_ignore_glob", "pytest_plugins"}
METHOD = ("Static default-discovery definition counts, not executed collection; "
          "null when parameters, hooks, configuration, imports or dynamic discovery prevent exact counting.")
SIGNATURES = {"nose": "nose", "nose2": "nose2", "hypothesis": "hypothesis",
              "django.test": "django-test", "behave": "behave", "doctest": "doctest"}
JS_FRAMEWORKS = ("jest", "vitest", "mocha", "jasmine", "ava", "cypress", "playwright")
CONFIGS = {"pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py",
           "package.json", "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts"}


def _oid(value):
    if not isinstance(value, str) or not OID.fullmatch(value):
        raise ValidationError("TEST_INTEGRITY_OID: full lowercase object ID required")
    return value


def _test_path(path):
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py"))


def _test_file(path):
    p = PurePosixPath(path)
    if _test_path(path) or p.suffix in {".robot", ".feature"}:
        return True
    if p.suffix in {".py", ".json", ".yaml", ".yml", ".md", ".txt", ".toml", ".cfg", ".ini", ".lock", ".xml"}:
        return False
    named = bool(re.search(r"(?:test|spec)[_.-]|[_.-](?:test|spec)[.]|Test[.]", p.name))
    in_tests = ("fixtures" not in p.parts and bool(p.suffix) and
                any(part.lower() in {"test", "tests", "__tests__", "spec", "specs"} for part in p.parts))
    return named or in_tests


def _candidate(path):
    p = PurePosixPath(path)
    return p.suffix == ".py" or p.name in CONFIGS or _test_file(path)


def _entry(kind, path, line, revision, symbol="", before=None, after=None, old_path=None):
    return dict(kind=kind, path=path, line=line, revision=revision, symbol=symbol,
                before=before, after=after, old_path=old_path)


def _problem(path, line, revision, reason):
    return dict(path=path, line=max(line or 1, 1), revision=revision, reason=reason)


def _dotted(node, aliases):
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return _dotted(node.value, aliases) + "." + node.attr
    return ""


def _assertion_count(node, aliases):
    """Count assertion syntax once, resolving local callable assignment aliases.

    This is lexical inventory, not control-flow evaluation. Unknown rebindings
    clear callable aliases; receiver rebindings are reported separately and
    never erase direct self/cls assertion syntax. Nested helpers/classes do
    not contribute assertions.
    """
    class CounterVisitor(ast.NodeVisitor):
        def __init__(self):
            self.bindings = dict(aliases)
            self.bindings.pop('self', None)
            self.bindings.pop('cls', None)
            self.count = 0

        def visit_Call(self, item):
            direct = _dotted(item.func, {})
            name = (direct if direct.startswith(("self.assert", "cls.assert"))
                    else _dotted(item.func, self.bindings))
            if name == "pytest.raises" or name.startswith(("self.assert", "cls.assert")):
                self.count += 1
            self.generic_visit(item)

        def visit_Assert(self, item):
            self.count += 1
            self.generic_visit(item)

        def bind(self, target, value):
            if isinstance(target, ast.Name):
                if target.id not in {'self', 'cls'}:
                    self.bindings[target.id] = _dotted(value, self.bindings)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for child in target.elts:
                    self.bind(child, None)

        def visit_Assign(self, item):
            self.visit(item.value)
            for target in item.targets:
                self.bind(target, item.value)

        def visit_AnnAssign(self, item):
            if item.value is not None:
                self.visit(item.value)
                self.bind(item.target, item.value)

        def visit_NamedExpr(self, item):
            self.visit(item.value)
            self.bind(item.target, item.value)

        def visit_AugAssign(self, item):
            self.visit(item.value)
            self.bind(item.target, None)

        def visit_FunctionDef(self, item):
            self.bindings[item.name] = ""

        visit_AsyncFunctionDef = visit_FunctionDef
        visit_ClassDef = visit_FunctionDef

        def visit_Lambda(self, item):
            pass

    visitor = CounterVisitor()
    for statement in node.body:
        visitor.visit(statement)
    return visitor.count



def _callable_limitations(tree, aliases, path, revision, limitations, *, has_base=True):
    """Conservative lexical coverage inventory, never a control-flow proof.

    Resolve only simple name/attribute aliases. Unpacking, dynamic lookup,
    conditional rebinding and opaque calls may conceal assertions or skips.
    Report those at their syntax even when the actual call was removed. Scan
    the whole touched file so unchanged bindings cannot conceal changed calls.
    """
    def assertion(name):
        return name == "pytest.raises" or name.startswith(("self.assert", "cls.assert"))

    # These builtins cannot name an assertion/skip callable. Dynamic namespace
    # access and arbitrary call results deliberately do not get this exemption.
    ordinary = {"bool", "bytes", "dict", "float", "frozenset", "int", "len",
                "list", "range", "repr", "set", "str", "tuple", "type",
                "enumerate", "isinstance", "issubclass", "print", "super",
                "classmethod", "staticmethod"}
    dynamic = {"getattr", "globals", "locals", "vars", "eval", "exec",
               "setattr", "delattr"}

    class Inventory(ast.NodeVisitor):
        def __init__(self):
            self.bindings = dict(aliases)
            self.bindings.pop("self", None)
            self.bindings.pop("cls", None)
            self.conditional = 0
            self.in_function = False

        def problem(self, node, detail, *, reduction_only=False):
            if reduction_only and not has_base:
                return
            limitations.append(_problem(path, node.lineno, revision,
                "Unresolved assertion/skip callable: " + detail))

        def sensitive(self, name):
            return (assertion(name) or ".assert" in name or name in MARKERS
                    or name in {"self", "cls"})

        def bind(self, node, target, value):
            name = _dotted(value, self.bindings)
            simple = isinstance(value, (ast.Name, ast.Attribute))
            if isinstance(target, ast.Name):
                previous = self.bindings.get(target.id, "")
                if target.id in {"self", "cls"}:
                    self.problem(node, "receiver rebinding")
                    return
                if self.conditional:
                    self.problem(node, "conditional binding")
                elif assertion(name) and not self.in_function:
                    self.problem(node, "assertion alias outside local counting scope",
                                 reduction_only=True)
                elif name in MARKERS:
                    # Marker comparison currently resolves imports, not local
                    # assignment aliases. Retain coverage uncertainty explicitly.
                    self.problem(node, "skip callable assignment alias")
                elif (self.sensitive(previous) and not simple) or (
                        not simple and value is not None and any(
                            self.sensitive(_dotted(item, self.bindings))
                            for item in ast.walk(value))):
                    self.problem(node, "callable expression binding")
                elif not (simple and (assertion(name) or name in ordinary
                                      or name in {"pytest", "unittest", "self", "cls"})
                          or isinstance(value, (ast.Constant, ast.List, ast.Tuple,
                                                ast.Set, ast.Dict))):
                    self.problem(node, "unresolved value binding")
                self.bindings[target.id] = name if simple else ""
            else:
                # Even a nonliteral RHS could supply an assertion/skip callable.
                self.problem(node, "unpacking or indirect binding")
                for item in ast.walk(target):
                    if isinstance(item, ast.Name):
                        self.bindings.pop(item.id, None)

        def visit_Assign(self, node):
            self.visit(node.value)
            for target in node.targets:
                self.bind(node, target, node.value)

        def visit_AnnAssign(self, node):
            if node.value is not None:
                self.visit(node.value)
            self.bind(node, node.target, node.value)

        def visit_NamedExpr(self, node):
            self.visit(node.value)
            self.bind(node, node.target, node.value)

        def visit_AugAssign(self, node):
            self.problem(node, "augmented binding")
            self.visit(node.value)
            self.bind(node, node.target, None)

        def visit_Delete(self, node):
            self.problem(node, "deleted binding")
            for target in node.targets:
                self.bind(node, target, None)

        def visit_Call(self, node):
            name = _dotted(node.func, self.bindings)
            if name in dynamic or name in {"builtins." + value for value in dynamic}:
                self.problem(node, "dynamic lookup or execution")
            elif not (assertion(name) or name in MARKERS or name in ordinary):
                self.problem(node, "call through unresolved variable or expression")
            self.generic_visit(node)

        def visit_Import(self, node):
            for item in node.names:
                if (item.asname or item.name.split(".")[0]) in {"self", "cls"}:
                    self.problem(node, "receiver import binding")

        visit_ImportFrom = visit_Import

        def visit_Name(self, node):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                self.problem(node, "unresolved name binding")

        def visit_Lambda(self, node):
            self.problem(node, "lambda binding")
            self.generic_visit(node)

        def visit_FunctionDef(self, node):
            if node.name in {"self", "cls"}:
                self.problem(node, "receiver definition binding")
            for deco in node.decorator_list:
                target = deco.func if isinstance(deco, ast.Call) else deco
                if _dotted(target, self.bindings) not in MARKERS | {"classmethod", "staticmethod"}:
                    self.problem(deco, "decorator")
                self.visit(deco)
            saved, conditional, in_function = self.bindings, self.conditional, self.in_function
            self.bindings = dict(saved)
            self.conditional = 0
            self.in_function = True
            arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            arguments += [arg for arg in (node.args.vararg, node.args.kwarg) if arg]
            for arg in arguments:
                if arg.arg not in {"self", "cls"}:
                    self.bindings[arg.arg] = ""
            for value in [*node.args.defaults, *node.args.kw_defaults]:
                if value is not None:
                    if any(self.sensitive(_dotted(item, self.bindings))
                           for item in ast.walk(value)):
                        self.problem(value, "callable default argument")
                    self.visit(value)
            for statement in node.body:
                self.visit(statement)
            self.bindings, self.conditional, self.in_function = saved, conditional, in_function
            self.bindings[node.name] = ""

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            if node.name in {"self", "cls"}:
                self.problem(node, "receiver definition binding")
            for deco in node.decorator_list:
                self.problem(deco, "class decorator")
                self.visit(deco)
            saved, conditional, in_function = self.bindings, self.conditional, self.in_function
            self.bindings = dict(saved)
            self.conditional = 0
            self.in_function = False
            for statement in node.body:
                self.visit(statement)
            self.bindings, self.conditional, self.in_function = saved, conditional, in_function
            self.bindings[node.name] = ""

        def visit_conditional(self, node):
            self.conditional += 1
            self.generic_visit(node)
            self.conditional -= 1

        visit_If = visit_conditional
        visit_IfExp = visit_conditional
        visit_While = visit_conditional
        visit_Try = visit_conditional
        visit_TryStar = visit_conditional

        def visit_Match(self, node):
            self.problem(node, "pattern binding")
            self.visit_conditional(node)

        def visit_For(self, node):
            self.problem(node, "loop binding")
            self.bind(node, node.target, None)
            self.visit_conditional(node)

        visit_AsyncFor = visit_For

        def visit_comprehension(self, node):
            self.problem(node.target, "comprehension binding")
            self.bind(node.target, node.target, None)
            self.visit_conditional(node)

        def visit_With(self, node):
            for item in node.items:
                if item.optional_vars is not None:
                    self.bind(node, item.optional_vars, None)
            self.visit_conditional(node)

        visit_AsyncWith = visit_With

        def visit_ExceptHandler(self, node):
            if node.name:
                self.problem(node, "exception binding")
                self.bindings.pop(node.name, None)
            self.visit_conditional(node)

        def visit_Global(self, node):
            self.problem(node, "nonlocal namespace binding")

        visit_Nonlocal = visit_Global

    Inventory().visit(tree)


def _collection_switch(node, aliases):
    """Locate collection controls without guessing framework/runtime semantics."""
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            for item in ast.walk(target):
                name = item.id if isinstance(item, ast.Name) else item.attr if isinstance(item, ast.Attribute) else None
                if isinstance(item, ast.Subscript) and isinstance(item.slice, ast.Constant):
                    name = item.slice.value
                if isinstance(name, str) and name in COLLECTION_SWITCHES:
                    yield name
    elif (isinstance(node, ast.Call) and _dotted(node.func, aliases) in {"setattr", "builtins.setattr"}
          and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
          and isinstance(node.args[1].value, str) and node.args[1].value in COLLECTION_SWITCHES):
        yield node.args[1].value


def _scope_definitions(nodes):
    """Definitions in one lexical scope, including conditional statements."""
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node
        else:
            yield from _scope_definitions(ast.iter_child_nodes(node))


def _analyze(path, source, revision, limitations, unsupported, *, inspect_aliases=False, has_base=True):
    try:
        raw = source.encode("utf-8") if isinstance(source, str) else source
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
        tree = ast.parse(raw.decode(encoding), filename=path)
        nodes = list(ast.walk(tree))
        if len(nodes) > MAX_AST_NODES:
            raise ValidationError("TEST_INTEGRITY_AST_LIMIT")
    except (SyntaxError, UnicodeError, LookupError, ValueError, RecursionError) as exc:
        limitations.append(_problem(path, getattr(exc, "lineno", 1), revision,
                                    "Python source cannot be analyzed statically"))
        return {}, []
    aliases = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name if item.asname else item.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            for item in node.names:
                aliases[item.asname or item.name] = node.module + "." + item.name
        else:
            continue
        module = node.module if isinstance(node, ast.ImportFrom) else None
        modules = [module] if module else [item.name for item in node.names]
        for imported in modules:
            for prefix, framework in SIGNATURES.items():
                if imported == prefix or imported.startswith(prefix + "."):
                    unsupported.append(dict(_problem(path, node.lineno, revision,
                        "Framework semantics are outside unittest/pytest syntactic support"), framework=framework))
        if isinstance(node, ast.ImportFrom) and any(item.name.startswith("test") or item.name == "*" or
                (item.name[:1].isupper() and item.name != "TestCase") for item in node.names):
            limitations.append(_problem(path, node.lineno, revision, "Imported cases may alter discovery"))
    if inspect_aliases:
        _callable_limitations(tree, aliases, path, revision, limitations, has_base=has_base)
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    unittest_classes = set()
    for _ in range(len(classes) + 1):
        for name, node in classes.items():
            bases = [_dotted(base, aliases) for base in node.bases]
            if "unittest.TestCase" in bases or "unittest.IsolatedAsyncioTestCase" in bases or any(base in unittest_classes for base in bases):
                unittest_classes.add(name)
    tests = {}
    def add_test(symbol, node):
        if symbol in tests:
            limitations.append(_problem(path, node.lineno, revision, "Duplicate test definition shadows another"))
        assertions = _assertion_count(node, aliases)
        tests[symbol] = (node.lineno, assertions)
        for deco in node.decorator_list:
            target = deco.func if isinstance(deco, ast.Call) else deco
            name = _dotted(target, aliases)
            if name not in MARKERS and name != "pytest.mark.usefixtures":
                limitations.append(_problem(path, deco.lineno, revision,
                                            "Decorator can alter collected test count"))
    if _test_path(path):
        for node in _scope_definitions(tree.body):
            name = PurePosixPath(path).name
            if (isinstance(node, functions) and node.name.startswith("test_") and
                    (name.startswith("test_") or name.endswith("_test.py"))):
                add_test(node.name, node)
            elif isinstance(node, ast.ClassDef):
                is_unit = node.name in unittest_classes
                if is_unit or node.name.startswith("Test") or (node.bases and any(
                        isinstance(item, functions) and item.name.startswith("test") for item in node.body)):
                    if (node.bases or node.decorator_list) and not (is_unit and all(
                            _dotted(base, aliases) in {"unittest.TestCase", "unittest.IsolatedAsyncioTestCase"}
                            for base in node.bases) and not node.decorator_list):
                        limitations.append(_problem(path, node.lineno, revision, "Class inheritance/decorators can alter discovery"))
                    if not is_unit and any(isinstance(item, functions) and item.name == "__init__" for item in node.body):
                        limitations.append(_problem(path, node.lineno, revision, "pytest class has custom construction"))
                    for item in _scope_definitions(node.body):
                        if isinstance(item, functions) and item.name.startswith("test"):
                            add_test(node.name + "." + item.name, item)
        for node in nodes:
            for switch in _collection_switch(node, aliases):
                limitations.append(_problem(path, node.lineno, revision,
                    "Collection switch " + switch + " can alter discovery; exact collection requires runtime"))
            if ((isinstance(node, functions) and (node.name == "load_tests" or node.name.startswith("pytest_"))) or
                    isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try)) and
                    any(isinstance(item, functions) and item.name.startswith("test") for item in ast.walk(node))):
                limitations.append(_problem(path, node.lineno, revision, "Dynamic test discovery cannot be counted"))
    # Compare marker syntax within lexical scope, ignoring only source locations.
    markers = []
    def visit(node, scope=""):
        if isinstance(node, (ast.ClassDef, *functions)):
            scope = scope + "." + node.name if scope else node.name
        target = node.func if isinstance(node, ast.Call) else node
        name = _dotted(target, aliases)
        if name in MARKERS:
            markers.append((scope, name, ast.dump(node, include_attributes=False), node.lineno))
            if isinstance(node, ast.Call):
                for arg in [*node.args, *node.keywords]:
                    visit(arg, scope)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
    visit(tree)
    return tests, markers


def _bound_report(report):
    """Keep every entry or explicitly refuse a report that cannot fit.

    Only located limitations and unchanged summaries may lose sorted suffixes.
    Include the final newline and CRLF expansion; LF serialization also fits.
    A refusal has no findings array and makes no analysis-completion claim.
    """
    omitted = {key: 0 for key in ("entries", "limitations", "unsupported",
                                "unchanged_limitations", "unchanged_unsupported")}
    report["truncation"] = dict(byte_limit=MAX_REPORT_BYTES, omitted=omitted,
        note="All entries retained; limitation and summary prefixes use deterministic truncation.")

    def fits():
        body = json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2)
        return len(body.encode("ascii")) + body.count("\n") + 2 <= MAX_REPORT_BYTES

    for container, key, counter, summary in (
            (report, "unsupported", "unsupported", False),
            (report, "limitations", "limitations", False),
            (report["unchanged"], "unsupported", "unchanged_unsupported", True),
            (report["unchanged"], "limitations", "unchanged_limitations", True)):
        if fits():
            return report
        rows = container[key]
        weights = [0]
        for row in rows:
            weights.append(weights[-1] + (row["count"] if summary else 1))

        def keep(count):
            container[key] = rows[:count]
            omitted[counter] = weights[-1] - weights[count]

        keep(0)
        if not fits():
            continue
        low, high = 0, len(rows)
        while low < high:
            middle = (low + high + 1) // 2
            keep(middle)
            if fits():
                low = middle
            else:
                high = middle - 1
        keep(low)
        return report
    if not fits():
        count = len(report["entries"])
        return dict(format=report["format"], status="REFUSED_REPORT_TOO_LARGE",
                    base_sha=report["base_sha"], head_sha=report["head_sha"],
                    merge_base_sha=report["merge_base_sha"], entry_count=count,
                    reason=f"Report is too large to be complete within {MAX_REPORT_BYTES} bytes; entry count: {count}.",
                    execution_authority=False)
    return report


def compare_snapshots(before, after, *, base_sha, head_sha, merge_base_sha, renames=()):
    """Analyze repository-relative path -> bytes/text snapshots, without executing them.

    Callers supplying snapshots own their provenance; generate_report reads Git.
    Non-Python test files use extension signatures; package/build declarations
    detect JS, Rust and JVM frameworks. Unknown test extensions are unsupported.
    """
    for value in (base_sha, head_sha, merge_base_sha):
        _oid(value)
    # Compare content bytes on both sides, including mixed text/bytes callers.
    # Apply one shared changed-path decision to both analyses. Added/deleted
    # files necessarily have limitations only on the side where they exist.
    before = {path: source.encode("utf-8") if isinstance(source, str) else source
              for path, source in before.items()}
    after = {path: source.encode("utf-8") if isinstance(source, str) else source
             for path, source in after.items()}
    unchanged = {path for path in before.keys() & after.keys() if before[path] == after[path]}
    started = time.monotonic()
    limitations, unsupported, entries = [], [], []
    parsed, counts = [], []
    for revision, snapshot in (("merge_base", before), ("head", after)):
        if len(snapshot) > MAX_FILES:
            raise ValidationError("TEST_INTEGRITY_FILE_LIMIT")
        tests, markers, total = {}, {}, 0
        for path, source in sorted(snapshot.items()):
            parts = PurePosixPath(path)
            if parts.is_absolute() or ".." in parts.parts or "\\" in path or ":" in path:
                raise ValidationError("TEST_INTEGRITY_PATH")
            if time.monotonic() - started > MAX_SECONDS:
                raise ValidationError("TEST_INTEGRITY_TIME_LIMIT")
            raw = source.encode("utf-8") if isinstance(source, str) else source
            total += len(raw)
            if total > MAX_SOURCE_BYTES:
                raise ValidationError("TEST_INTEGRITY_SOURCE_LIMIT")
            if len(raw) > MAX_FILE_BYTES:
                limitations.append(_problem(path, 1, revision, "Source exceeds per-file analysis bound"))
                continue
            if _test_path(path) or parts.name == "conftest.py":
                tests[path], markers[path] = _analyze(
                    path, source, revision, limitations, unsupported,
                    inspect_aliases=path not in unchanged, has_base=path in before)
            body = raw.decode("utf-8", errors="replace")
            if parts.name in {"pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini", "conftest.py"} and (
                    "pytest" in body or parts.name in {"pytest.ini", "conftest.py"}):
                limitations.append(_problem(path, 1, revision, "Custom collection configuration requires runtime collection"))
            frameworks = []
            if parts.name == "package.json":
                frameworks = [name for name in JS_FRAMEWORKS if re.search(r"(?<![a-z])" + name + r"(?![a-z])", body, re.I)]
            elif _test_file(path) and parts.suffix != ".py":
                frameworks = [{".robot": "robot", ".feature": "gherkin", ".go": "go-test",
                               ".rs": "rust-test", ".java": "junit", ".cs": "dotnet-test"}.get(parts.suffix, "unknown:" + parts.suffix)]
            elif parts.name in {"Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts"}:
                frameworks = ["rust-test" if parts.name == "Cargo.toml" else "jvm-test"]
            for framework in frameworks:
                line = next((i for i, text in enumerate(body.splitlines(), 1) if framework in text.lower()), 1)
                unsupported.append(dict(_problem(path, line, revision,
                    "Framework is detected but only unittest/pytest syntax is supported"), framework=framework))
        parsed.append((tests, markers))
        counts.append(sum(len(values) for values in tests.values()))
    old_tests, old_markers = parsed[0]
    new_tests, new_markers = parsed[1]
    # Exact-byte rename fallback is deterministic even without Git rename hints.
    pairs = dict(renames)
    used = set(pairs.values())
    for path in sorted(set(before) - set(after)):
        if _test_file(path) and path not in pairs:
            matches = [new for new in sorted(set(after) - set(before)) if new not in used and after[new] == before[path]]
            if matches:
                pairs[path] = matches[0]
                used.add(matches[0])
    for path in sorted(set(before) - set(after)):
        if not _test_file(path):
            continue
        if path in pairs:
            entries.append(_entry("test_file_renamed", pairs[path], 1, "head", old_path=path))
        else:
            entries.append(_entry("test_file_deleted", path, 1, "merge_base"))
    for path, tests in sorted(old_tests.items()):
        for symbol, (line, assertions) in sorted(tests.items()):
            current = new_tests.get(path, {}).get(symbol)
            if current is None:
                entries.append(_entry("test_removed", path, line, "merge_base", symbol))
            elif current[1] < assertions:
                entries.append(_entry("assertions_reduced", path, current[0], "head", symbol,
                                      before=assertions, after=current[1]))
    for path, markers in sorted(new_markers.items()):
        previous = Counter(item[:3] for item in old_markers.get(path, []))
        for scope, name, syntax, line in markers:
            key = (scope, name, syntax)
            if previous[key]:
                previous[key] -= 1
            else:
                entries.append(_entry("skip_marker_added", path, line, "head", scope))
    def unique_sorted(items):
        return [dict(values) for values in sorted({tuple(sorted(item.items())) for item in items})]
    limitations = unique_sorted(limitations)
    unsupported = unique_sorted(unsupported)
    known = [not any(row["revision"] == revision for row in limitations + unsupported)
             for revision in ("merge_base", "head")]
    def scoped(rows):
        summary = Counter((row["reason"], row["revision"])
                          for row in rows if row["path"] in unchanged)
        return ([row for row in rows if row["path"] not in unchanged],
                [dict(reason=reason, revision=revision, count=count)
                 for (reason, revision), count in sorted(summary.items())])

    limitations, unchanged_limitations = scoped(limitations)
    unsupported, unchanged_unsupported = scoped(unsupported)
    partial = bool(limitations or unsupported)
    return _bound_report(dict(format="awf-test-integrity-report-1", status="PARTIAL" if partial else "COMPLETED",
                base_sha=base_sha, head_sha=head_sha, merge_base_sha=merge_base_sha,
                empty=not entries and not partial,
                entries=sorted(entries, key=lambda row: (row["path"], row["line"], row["kind"], row["symbol"])),
                unsupported=unsupported, limitations=limitations,
                unchanged=dict(limitations=unchanged_limitations, unsupported=unchanged_unsupported),
                collection=dict(method=METHOD, before=counts[0] if known[0] else None,
                                after=counts[1] if known[1] else None,
                                delta=counts[1] - counts[0] if all(known) else None,
                                before_definitions=counts[0], after_definitions=counts[1]),
                execution_authority=False))


def require_head(report, expected_head):
    """Refuse stale reports. This is an identity check, never review authority."""
    _oid(expected_head)
    if report.get("head_sha") != expected_head:
        raise ValidationError("TEST_INTEGRITY_HEAD_MISMATCH: report void for this head")


class _Git:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.started = time.monotonic()
        self.budget = GIT_RUNNER_POLICY.make_budget("test-integrity", operation_limit=12)
        self.executable = shutil.which("git")
        if not self.executable:
            raise ValidationError("TEST_INTEGRITY_GIT_UNAVAILABLE")
        # Retain the host's safe-directory policy; do not add or override it.
        self.env = child_env(extra={"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"})
        for key in tuple(self.env):
            if key.upper() in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                               "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE", "GIT_NAMESPACE"}:
                self.env.pop(key)

    def run(self, *args, stdin=None):
        if time.monotonic() - self.started > MAX_SECONDS:
            raise ValidationError("TEST_INTEGRITY_TIME_LIMIT")
        cancellation = threading.Event()
        timer = threading.Timer(max(0.001, MAX_SECONDS - (time.monotonic() - self.started)), cancellation.set)
        timer.daemon = True
        timer.start()
        try:
            result = run_bounded([self.executable, "--no-replace-objects", "-c", "core.fsmonitor=false",
                                  "-C", str(self.root), *args], stdin=stdin, env=child_env(self.env),
                                 policy=GIT_RUNNER_POLICY, operation_budget=self.budget,
                                 cancel_event=cancellation)
        finally:
            timer.cancel()
        if result.returncode:
            raise ValidationError("TEST_INTEGRITY_GIT_FAILED: local history unavailable")
        return result.stdout

    def resolve(self, ref):
        if not isinstance(ref, str) or not ref or ref.startswith("-") or len(ref) > 1024:
            raise ValidationError("TEST_INTEGRITY_REF")
        return _oid(self.run("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode("ascii").strip())

    def merge_base(self, base, head):
        bases = self.run("merge-base", "--all", base, head).decode("ascii").splitlines()
        if len(bases) != 1:
            raise ValidationError("TEST_INTEGRITY_MERGE_BASE: unique local merge base required")
        return _oid(bases[0])

    def rename_pairs(self, base, head):
        raw = self.run("diff", "--no-ext-diff", "--no-textconv", "--name-status", "-z",
                       "--find-renames=50%", "-l1000", "--diff-filter=R", base, head, "--")
        fields = raw.split(b"\0")
        pairs = []
        while fields and fields[0]:
            if len(fields) < 4 or not fields[0].startswith(b"R"):
                raise ValidationError("TEST_INTEGRITY_RENAME_FORMAT")
            pairs.append((fields[1].decode("utf-8"), fields[2].decode("utf-8")))
            fields = fields[3:]
        return pairs

    def snapshot(self, commit):
        listing = self.run("ls-tree", "-r", "-z", "-l", "--full-tree", commit)
        records = [row for row in listing.split(b"\0") if row]
        if len(records) > MAX_FILES:
            raise ValidationError("TEST_INTEGRITY_FILE_LIMIT")
        selected, total = [], 0
        for record in records:
            header, raw_path = record.split(b"\t", 1)
            mode, kind, oid, size = header.split()
            path = raw_path.decode("utf-8", errors="strict")
            if not _candidate(path):
                continue
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                raise ValidationError("TEST_INTEGRITY_TREE_TYPE: non-regular source")
            total += int(size)
            if int(size) > MAX_FILE_BYTES or total > MAX_SOURCE_BYTES:
                raise ValidationError("TEST_INTEGRITY_SOURCE_LIMIT")
            selected.append((path, oid))
        if not selected:
            return {}
        output = self.run("cat-file", "--batch", stdin=b"".join(oid + b"\n" for _, oid in selected))
        stream, result = io.BytesIO(output), {}
        for path, oid in selected:
            header = stream.readline().split()
            if len(header) != 3 or header[0] != oid or header[1] != b"blob":
                raise ValidationError("TEST_INTEGRITY_BLOB_BINDING")
            size = int(header[2])
            data = stream.read(size)
            if len(data) != size or stream.read(1) != b"\n":
                raise ValidationError("TEST_INTEGRITY_BLOB_TRUNCATED")
            result[path] = data
        if stream.read(1):
            raise ValidationError("TEST_INTEGRITY_BLOB_TRAILING")
        return result


def generate_report(root, *, base, head="HEAD", expected_head):
    """Read local committed history only; missing/shallow objects refuse the run."""
    _oid(expected_head)
    git = _Git(root)
    base_sha, head_sha = git.resolve(base), git.resolve(head)
    require_head({"head_sha": head_sha}, expected_head)
    merge_base = git.merge_base(base_sha, head_sha)
    before, after = git.snapshot(merge_base), git.snapshot(head_sha)
    return compare_snapshots(before, after, base_sha=base_sha,
                             head_sha=head_sha, merge_base_sha=merge_base,
                             renames=git.rename_pairs(merge_base, head_sha))
