"""Refuse unreviewed real waits and stale exceptions in both source test suites."""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
ALLOWLIST = Path(__file__).with_name('real_wait_allowlist.json')
TEST_ROOTS = ('.agentic/tests', 'scripts/tests')
BASE = '819990fea643100543433f48bd1323a137196ddf'
# Initial slice 1 ceiling. Removing exceptions is permitted; adding or moving
# one between sections requires changing this independently reviewed guard.
REVIEWED_IDENTITIES = Counter('''
037ac8e8feef7b5e9176e617bb7e3616337c8366e52edf5a9df85d0b169e6d04
062a606dcdabcaa2190fb5f23ed270b4aa6a935a527ff2efdb9fcef5c88f468d
07ae38e8465f7af6f6c5bcf66c0c385263497329f6ef7450d778d21d672ea4cf
0c5e76959d65167a95167519428dedb4df7bed01bf0ff82e87f8c776b4fda4e1
0fece58eda9698a0bcc52eeca6a69fdc79b09093a74d603e22055c6364ee2788
1cb900398abbe5504fecaf2c0403918774451c5c5cf24f96e406bf94666d3fa4
2396be3100ab60f863d6dd62a7da8e2e1d51417b26f9af3421420ad9c26286d1
2850fbfb23de4dfcde9ea9efdff8775a0343713a3bedab6f80f3f26866f809a9
2b8ed6d7d9167206490de37bbb48412a392738f43fb8ba37fc9433c5fafe7f5f
2ea5b0e78b57c2f809544de82ac395aea97a358b40dc6866c242270aacafc498
2fc9bd717b4e566cdae28db297ff3dc0f37a9b072df4c1dd0bff725a2a0f7ccc
326a1054d254a5ce0b9ce93badf5a39f72a851e523a395572f35dc9586a1869f
326a1054d254a5ce0b9ce93badf5a39f72a851e523a395572f35dc9586a1869f
3476ad72c2e782470fe67d735f3820abf5868d1b29e605e548ad78b024d776db
3745e193a81ac4cb348e08bd6ffae0cfca8a6e0bfcd23fea28e90c67fdca5c91
3b19b46810ca6fd417be115c5eb74fdc520b089093791b76d9031dea3257b002
3b2f721d99d77344fbb4930b0f324aea07cc81d0e917cb9d9d745c31a3ff3ea7
3c997312f6723aaf14b92e0a45b46d2049bfa50fec9250796ab9b43256a7a536
415bb7ba0039cc6a0c741738ee3692b2fcb6284db0b57bb13a9c8154dd5a38b9
428773e1fffdcb9ee4a4ebbaff2ac4ab730dfc9aba8d7d7353568c47d33f9335
4a85b3bbf74de48aeb34d9b3a3e9e03ae7fc52b31999dbac2b220274e9d06262
4e5f882887f7ff3bd4729dca655318c8110e0d256969680cf7a54e550135d23c
50280dee83953b23a31a480402d848bc47e18b1f6a00c770f292e42b6f9f4659
511d5b92b847ee9650ce015e401bdff2ec229d2e9cea1570a015d0952a24cae2
51b13884db68880e90c2778eb1fe662ff70674ded4d56bdc63e15252508bb1aa
52751c9b4cff3c2a10f2e307a941649a8bfe4070e6eed59e4bbaf304334e0054
52da1d1a6cd64813485513178373b48045f664e163598a6de0efbb5e9dbade5f
539bd07bc4bbebdc9aa39f1a40a72f39501c183f543dbc829f2b182e5ca79721
5433b0ae97165995b37f6d59d165e7264887ad0283225e986e1b29f7e764f99f
54ae309438025b335ec6452d807fdcf4def38f74553a223383e2eafe34e2e353
57e92009f42610f97d8cdb023692e2745be842c2aac433325694ef00e4b56dc2
588417889bc18e79e532d4be5f48c64326d973dc7b2a839c81f3dea4b9b94959
5e0ea2e8cb91cb39f458653cdef55ca406ccc38ec2727ae69b2372bd9241ff3b
5e2e53ab4aea31e59d75aaa15a41c19ee430cd3155c4e0170958e2dae221443b
5e666afa27370f47fe0a429dd02ccb49588dee48f56bb906afc05ee1320ce42f
62b8e408826d058b6d221ce680fe3cd3a7fca680b9f72785a36d626b5b6af1d0
64ed2262b7e27942559e297525866ffa06ee83de4aede363a848e804f993365b
6757016e3f4e0c1e3e7aa295d4e78b10b169bb8c24b43d0d59b313e10af0ac77
6b1dbc0f5ea61737a43e74b1251fb970d9c77a97f4f5731debc38c52b815b8b4
6b9a3358b1db569a8beb43970b3683cdab55f2091d9a5ed8e9913974a2269c9e
6ebfdcfe8ac2a88bec95649a8dc4466e67c62be364ed6babc74046fa620af712
70f1dd31aa1481dbd93fa14d0ca3579df9cb809551aad6d0d399efc74e16a6f2
7c6bc1e435924f7b733fa4403b51c10c11efd6c7e7407952c5b30ca87f522d17
7dcab0c944dc654fb62b40208ff0a2d8f010674ac6e17998ac5ba89ab9ccf4a2
7e1792875d326a73fdb767e84b8a1f1120cece9608cca1a4e44961239892d45f
7eee236a06440a60b4b7adb925a911a7eef3d096273467edc9ef4ba8860b6050
836f07e38cf61ffe545918226b0c0b7a55797b63d4e0a15ccbf7882c999bf608
83a4f75572a820c9679e9933af225011fe1317e4342a3b52bd2e16057473eb5b
8832e81ca576ddb11f59dcf222517b8711cb5cbc9c233f47d890553b031462c4
88b0888323666cb70d9a73535174eeb3cbd4aee45bb61f740fd82e7f2892dee1
8f9579aa517c2338f9ad8083cfd954a32f9b68e5f0c958b3ab72d255a9e18221
90a725fd3f3a7235241941ebf227fe0df6e5bde893d7c3885b0928b422de4899
965b164e889733996322dd8b4128e7c7277077dbb688369613e488892958eeb6
985ad915273a2a2565df35c7a9fbec949d97c73da71c6167928d070a355469c6
9984230d1b4660717f409d5db150d3e5210c8c6402d2fd4231b6413487b58a62
9f9625e06e3344dbfe752a93c49b34b63eb64a6fef52d74283817076717c69da
a2f5e6cd139d078aec591d43c32c75b4ab025bf6c2abb03ce8afd6737bcbe9e7
a52f96c09604419b39a7287173702a12644d293882615bace90758cd4c920fed
a7b8c269e0f287aae104589299815d3edb1140117493ca8045c1063a6de180e5
a7fc05500aae06ded1184f92c8bba62d6ce1aa7688acc96389e6ff13b3a0b7e0
abeebff3ed16f1a1dbb3666e0ea1a1bff6759226c25bc922b9b1265bc06bcb53
ac503c6f59ccdf7ebde7197bcfc54a9e8a10ea1f52bec63b0e6c4b13a80fa722
ae02ad844157e1cf2fbfd8bc00925e7d8f44e8113e3f9abdefc7bfae2ad83b44
b8fb81afb3531bcba946dac33450c3a82d2c78ad3cc9ac67677ef1452379a7f9
c12cd64326372d6b92d7a994d0ff25c31f502311f2a8bb52b9f922e551943336
c178eca72528a26f0f867bb076d0b8c2937839248fe204344afb5e395143a92a
c4d57d8433346fd113049683c147e4b1771b186e4b7d3d40f2b125c84444f79f
c71601d355c0e9aaf027b6166a549922f5619e94b2c74dcaad7a0b0281222b13
cc67285b058f35e6a66bdb9d5565fe4700661167b0df220537ebaa3f1f634bcd
ce6682851084bdd5e8bfac7cdf27fff97d0512faeb08ddcd4b0f517bcb606825
cfb047a4208025a4534fed76b0f727dcd018ae9738246d14428211c4fb2c18ec
d1b0de717b4d454fbeefa7d3deff68f9ca197a0df097778d17344b6d3f6842cc
d9a982cb27dc2e12387c5c5f54aa1ce2721e6c1f662dcb86a356a14bd55cbed9
de4e3775f188c5f96287ac85e6fbf0395cb34288405b697c2ff12cf55deb0eba
e7f4b51c5be3d25ccfc36467e4c8dd00a59b16bdc5330f3a599fe227961a2a72
ea509ceca596375e40dfc39e0dcf2a62fde0001b9092652ee98bf906fdb8fa4e
f014ecfe1ecd624742f0f91eb9724238cf9b37e9db69a15e5ee8795e66ef57d8
f1e89d0ad11c0d7303a573da4d5791435e243d107a95c99c00143a13d43f06bd
f5b2dc15a407a2278182312cd65cf22fcb8f7f3cc65aa9fa5914939524506e71
f86c38023917d2668a0f9909e3415d3ff3b4f0d3aaaecff7b1666c4fdbde866a
f8987b6699e729c71bcb7f6ae15359ff6bda72cf822795800cc60457ded9565e
f906db90996c180e5887050b1916cd5ed2f877f60022dfd20cd21a35fa0d2d34
f9b1cd3789075620466fab6ce18c613684d077f832e4d37038126c7b4527bcfb
fb0c58a8514c2c85b964483fa58fd5dfa8a851ebb75967ea7708dcff0fd26fdd
fb22345b90b5d2771dc7f6c638ad64727705dab459eb798f0b3e4b9b52436bd5
fdb871ea91f52b24c3577cbabf4b66f5cfbd18bc1a5764b50172e2cac5556afd
fe1e4f3909267244ec67786187a63434a34aea05103218f1bb1662025f521658
fe2570e63edc8c529474b25cf53474e3712397f3c9e9af151fbf3ce87b6cd083
fe843ed48c63d033f3149e5ffed61434c606184ff56ec5dbfc58a631db6e6111
ff9d123da6be0bd217cf58f357f0588ae5b3569d6cf3a4470b1ef6dc93a9c74e
'''.split())


def normalized(node):
    """Semantic AST fields, stable across Python 3.11-3.13 optional fields."""
    if isinstance(node, ast.AST):
        return [type(node).__name__, {name: normalized(value)
                for name, value in ast.iter_fields(node) if value is not None and value != []}]
    if isinstance(node, list):
        return [normalized(value) for value in node]
    if isinstance(node, bytes):
        return {'bytes': node.hex()}
    if node is Ellipsis or isinstance(node, complex):
        return repr(node)
    return node


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':')).encode('ascii')).hexdigest()


def wait_calls(source):
    """Conservative source inventory, never executing a test or its imports.

    Keep all possible import/assignment bindings: a reassignment cannot erase
    a real sleeper. Unknown timed wait/join receivers fail closed as possible
    synchronization objects, including objects passed in through parameters.
    Source strings are data, not module AST calls; child-program source requires
    a separate execution/data-flow guard and is outside this inventory.
    """
    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    bindings = {}

    def symbol(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            parent = symbol(node.value)
            return parent + '.' + node.attr if parent else None
        return None

    def bind(target, values):
        name = symbol(target)
        if name is None:
            return False
        old = bindings.setdefault(name, set())
        added = values - old
        old.update(added)
        return bool(added)

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bind(ast.Name(id=alias.asname or alias.name.split('.')[0]),
                     {alias.name if alias.asname else alias.name.split('.')[0]})
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == '*':
                    exported = {'time': ('sleep', 'monotonic', 'time'),
                                'asyncio': ('sleep',),
                                'threading': ('Event', 'Condition', 'Barrier', 'Thread', 'Timer')}
                    for name in exported.get(node.module, ()):
                        bind(ast.Name(id=name), {node.module + '.' + name})
                else:
                    bind(ast.Name(id=alias.asname or alias.name),
                         {(node.module or '') + '.' + alias.name})

    def names(node):
        direct = bindings.get(symbol(node), set())
        if isinstance(node, ast.Name):
            return direct | {node.id}
        if isinstance(node, ast.Attribute):
            return direct | {parent + '.' + node.attr for parent in names(node.value)}
        if isinstance(node, ast.Call):
            return names(node.func)
        return direct

    assignments = [node for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                   and node.value is not None]
    constructors = {'threading.' + kind for kind in ('Event', 'Condition', 'Barrier', 'Thread', 'Timer')}
    instances = set()
    # Each pass propagates another edge in the finite assignment graph. Only
    # relevant canonical symbols propagate, so cyclic attributes cannot grow.
    relevant = ('time', 'threading', 'asyncio', 'subprocess', 'os', 'posixpath', 'ntpath')
    for _ in range(len(assignments) + 1):
        changed = False
        for node in assignments:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            values = {name for name in names(node.value)
                      if (name.split('.')[0] in relevant or name.endswith(('.wait', '.join')))
                      and len(name.split('.')) <= 5}
            for target in targets:
                changed = bind(target, values) or changed
                if ((isinstance(node.value, ast.Call) and names(node.value.func) & constructors)
                        or symbol(node.value) in instances):
                    if symbol(target) not in instances:
                        instances.add(symbol(target))
                        changed = True
        if not changed:
            break

    string_symbols = set()
    for assignment in assignments:
        value = assignment.value
        if (isinstance(value, ast.Constant) and isinstance(value.value, (str, bytes))
                or isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == 'chr'):
            for target in (assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]):
                string_symbols.add(symbol(target))

    scopes = {}
    parents = {}

    def scope(node, enclosing=()):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            enclosing += (node.name,)
        scopes[id(node)] = '.'.join(enclosing) or '<module>'
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
            scope(child, enclosing)

    scope(tree)
    calls = []
    sleep_nodes = set()

    def emit(node, form):
        # The control envelope is part of a site: moving an admitted sleeper
        # into a loop or a different branch must not reuse its old exception.
        context = []
        child = node
        parent = parents.get(id(child))
        while parent is not None and not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            branch = next((field for field, value in ast.iter_fields(parent)
                           if value is child or isinstance(value, list) and any(item is child for item in value)), '')
            if isinstance(parent, (ast.If, ast.While, ast.IfExp)):
                context.append([type(parent).__name__, branch, normalized(parent.test)])
            elif isinstance(parent, (ast.For, ast.AsyncFor)):
                context.append([type(parent).__name__, branch, normalized(parent.target), normalized(parent.iter)])
            elif isinstance(parent, (ast.With, ast.AsyncWith)):
                context.append([type(parent).__name__, normalized(parent.items)])
            elif isinstance(parent, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                context.append([type(parent).__name__, normalized(parent.generators)])
            elif isinstance(parent, (ast.Try, ast.ExceptHandler)):
                context.append([type(parent).__name__, branch])
            child, parent = parent, parents.get(id(parent))
        calls.append(dict(function=scopes[id(node)], form=form,
                          fingerprint=digest([normalized(node), context]),
                          call=ast.unparse(node), line=node.lineno))

    def timed(node, unbound=False):
        for keyword in node.keywords:
            if keyword.arg in ('timeout', None):
                return not isinstance(keyword.value, ast.Constant) or keyword.value.value is not None
        position = int(unbound)
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            return True
        return (len(node.args) > position and
                (not isinstance(node.args[position], ast.Constant)
                 or node.args[position].value is not None))

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        resolved = names(node.func)
        for sleeper in ('time.sleep', 'asyncio.sleep'):
            if sleeper in resolved:
                emit(node, sleeper)
                sleep_nodes.add(id(node))
        for method, classes in (('wait', ('Event', 'Condition', 'Barrier')),
                                ('join', ('Thread', 'Timer'))):
            matches = [kind for kind in classes if 'threading.' + kind + '.' + method in resolved]
            unbound = (isinstance(node.func, ast.Attribute)
                       and not isinstance(node.func.value, ast.Call)
                       and symbol(node.func.value) not in instances
                       and bool(names(node.func.value) & constructors))
            if matches and timed(node, unbound):
                emit(node, 'threading.' + matches[0] + '.' + method)
            elif not matches and any(name.endswith('.' + method) for name in resolved) and timed(node):
                # String/path joins and subprocess waits are distinguishable
                # when their receiver/argument is explicit; unknown objects
                # remain reviewable rather than an alias escape hatch.
                if method == 'join' and (resolved & {'os.path.join', 'posixpath.join', 'ntpath.join', 'str.join', 'bytes.join'}
                        or isinstance(node.func, ast.Attribute) and symbol(node.func.value) in string_symbols):
                    continue
                if method == 'join' and node.args and isinstance(node.args[0], (ast.List, ast.Tuple, ast.GeneratorExp,
                                                                              ast.ListComp, ast.SetComp)):
                    continue
                if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Constant):
                    continue
                if any(name.startswith('subprocess.') for name in resolved):
                    continue
                emit(node, 'possible-threading.' + method)

    # Detect clocks in the loop condition, including a condition variable
    # assigned from a clock expression. Sleeps retain their own exact entries;
    # polling rows record the complete loop and its overall cost separately.
    clock_symbols = set()
    dependencies = {}

    def direct_clock(node):
        return (isinstance(node, ast.Call) and
                bool(names(node.func) & {'time.time', 'time.monotonic'}))

    for node in assignments:
        descendants = list(ast.walk(node.value))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target]):
            name = symbol(target)
            if name is not None:
                dependencies.setdefault(name, set()).update(filter(None, map(symbol, descendants)))
                if any(direct_clock(child) for child in descendants):
                    clock_symbols.add(name)
    while True:
        reached = {name for name, dependencies_ in dependencies.items() if dependencies_ & clock_symbols}
        if reached <= clock_symbols:
            break
        clock_symbols.update(reached)

    for node in nodes:
        if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
            condition = node.test if isinstance(node, ast.While) else node.iter
            conditions = [node if isinstance(node, ast.While) else condition]
            conditions.extend(child.test for child in ast.walk(node) if isinstance(child, (ast.If, ast.Assert)))
            if (any(direct_clock(child) or symbol(child) in clock_symbols
                    for test in conditions for child in ast.walk(test))
                    and any(id(child) in sleep_nodes for child in ast.walk(node))):
                emit(node, 'polling-loop')
    return sorted(calls, key=lambda row: (row['line'], row['form']))


def inventory(root):
    rows = []
    for directory in TEST_ROOTS:
        for path in sorted((root / directory).rglob('*.py')):
            for row in wait_calls(path.read_text(encoding='utf-8')):
                rows.append(dict(path=path.relative_to(root).as_posix(), **row))
    return rows


def review_identity(section, row):
    return digest([section, *key(row)])


def reviewed_rows(document):
    if set(document) != {'base', 'DESIGNED', 'BASELINE'} or document['base'] != BASE:
        raise ValueError('Expected the frozen comparison base and both review sections')
    rows, identities = [], Counter()
    for section in ('DESIGNED', 'BASELINE'):
        if not isinstance(document[section], list):
            raise ValueError('Review sections must be lists')
        for row in document[section]:
            if not row.get('justification', '').strip() or '\n' in row['justification']:
                raise ValueError('Every exception needs a one-line justification')
            if section == 'BASELINE':
                if (type(row.get('estimated_seconds')) not in (int, float)
                        or row['estimated_seconds'] < 0 or row.get('conversion') not in ('logical clock', 'event', 'fake')
                        or not row.get('cost_basis', '').strip()):
                    raise ValueError('Every baseline entry needs a cost, basis and conversion')
            identities[review_identity(section, row)] += 1
            rows.append(row)
    if identities - REVIEWED_IDENTITIES:
        raise ValueError('Exceptions may only shrink; new identities/counts need independent review')
    return rows


def key(row):
    return tuple(row[field] for field in ('path', 'function', 'form', 'fingerprint'))


def compare(actual, expected):
    observed = Counter(map(key, actual))
    reviewed = Counter(map(key, expected))
    return {'unreviewed': list((observed - reviewed).elements()),
            'stale': list((reviewed - observed).elements())}


class RealWaitGuardTests(unittest.TestCase):
    def assert_injection(self, source, forms):
        rows = [dict(path='scripts/tests/test_injected.py', **row)
                for row in wait_calls(source)]
        self.assertCountEqual(forms, [row['form'] for row in rows])
        self.assertEqual(len(forms), len(compare(rows, [])['unreviewed']))
        self.assertEqual({'unreviewed': [], 'stale': []}, compare(rows, rows))
        self.assertEqual(len(forms), len(compare([], rows)['stale']))

    def test_time_sleep_and_import_aliases(self):
        for imports, call in (('import time', 'time.sleep(.1)'),
                              ('import time as t', 't.sleep(.1)'),
                              ('from time import sleep as s', 's(.1)'),
                              ('import time\ns = time.sleep', 's(.1)')):
            with self.subTest(call=call):
                self.assert_injection(imports + '\n' + call, ['time.sleep'])

    def test_event_wait(self):
        self.assert_injection('import threading\ne = threading.Event()\ne.wait(1)',
                              ['threading.Event.wait'])

    def test_condition_wait(self):
        self.assert_injection('from threading import Condition as C\nc = C()\nc.wait(timeout=1)',
                              ['threading.Condition.wait'])

    def test_thread_join(self):
        self.assert_injection('import threading as t\nw = t.Thread()\nw.join(timeout=1)',
                              ['threading.Thread.join'])

    def test_asyncio_sleep(self):
        self.assert_injection('from asyncio import sleep as s\nasync def work():\n await s(1)',
                              ['asyncio.sleep'])

    def test_polling_loop(self):
        for clock in ('monotonic', 'time'):
            self.assert_injection('import time as t\nfrom time import sleep as s\n'
                                  f'deadline = t.{clock}() + 2\n'
                                  f'while t.{clock}() < deadline:\n s(.01)',
                                  ['time.sleep', 'polling-loop'])

    def test_duplicate_call_does_not_reuse_an_exception(self):
        rows = [dict(path='scripts/tests/test_injected.py', **row)
                for row in wait_calls('import time\ntime.sleep(1)\ntime.sleep(1)')]
        self.assertEqual(1, len(compare(rows, rows[:1])['unreviewed']))


    def test_shipped_calls_have_exact_reviewed_entries(self):
        document = json.loads(ALLOWLIST.read_text(encoding='utf-8'))
        self.assertEqual({'unreviewed': [], 'stale': []},
                         compare(inventory(ROOT), reviewed_rows(document)))
        self.assertEqual(set(TEST_ROOTS),
                         {str(Path(row['path']).parent).replace(chr(92), '/')
                          for row in inventory(ROOT)})

    def test_baseline_can_shrink_but_cannot_grow_or_move_sections(self):
        document = json.loads(ALLOWLIST.read_text(encoding='utf-8'))
        reduced = json.loads(json.dumps(document))
        reduced['BASELINE'].pop()
        self.assertEqual(len(reviewed_rows(document)) - 1, len(reviewed_rows(reduced)))
        for mutation in ('new', 'duplicate', 'move'):
            changed = json.loads(json.dumps(document))
            if mutation == 'new':
                changed['BASELINE'][0]['fingerprint'] = '0' * 64
            elif mutation == 'duplicate':
                changed['BASELINE'].append(changed['BASELINE'][0])
            else:
                changed['DESIGNED'].append(changed['BASELINE'].pop())
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'only shrink'):
                reviewed_rows(changed)

    def test_baseline_requires_cost_conversion_and_justification(self):
        for field, value in (('estimated_seconds', -1), ('estimated_seconds', True),
                             ('conversion', 'leave it'), ('cost_basis', ''), ('justification', '')):
            document = json.loads(ALLOWLIST.read_text(encoding='utf-8'))
            document['BASELINE'][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                reviewed_rows(document)

    def test_identity_binds_path_function_form_and_semantics_not_lines(self):
        row = dict(path='scripts/tests/test_injected.py',
                   **wait_calls('import time\ndef work():\n time.sleep(1)')[0])
        shifted = dict(row, line=999)
        self.assertEqual({'unreviewed': [], 'stale': []}, compare([shifted], [row]))
        for field, value in (('path', '.agentic/tests/test_injected.py'), ('function', 'other'),
                             ('form', 'asyncio.sleep'), ('fingerprint', '0' * 64)):
            with self.subTest(field=field):
                result = compare([dict(row, **{field: value})], [row])
                self.assertEqual(1, len(result['unreviewed']))
                self.assertEqual(1, len(result['stale']))
        changed = dict(path=row['path'], **wait_calls('import time\ndef work():\n time.sleep(2)')[0])
        self.assertNotEqual(row['fingerprint'], changed['fingerprint'])

    def test_method_and_object_aliases(self):
        self.assert_injection('from threading import Event as E\ne = E()\nother = e\n'
                              'pause = other.wait\npause(1)', ['threading.Event.wait'])
        self.assert_injection('def work(event):\n pause = event.wait\n pause(timeout=1)',
                              ['possible-threading.wait'])
        self.assert_injection('import threading as t\nw = t.Thread()\n'
                              'other = w\njoiner = other.join\njoiner(1)', ['threading.Thread.join'])

    def test_unbound_methods_and_constructor_receivers(self):
        self.assert_injection('import threading as t\nt.Event.wait(event, timeout=1)',
                              ['threading.Event.wait'])
        self.assert_injection('from threading import Thread as T\nT.join(worker, 1)',
                              ['threading.Thread.join'])
        self.assert_injection('import threading as t\nt.Condition().wait(1)',
                              ['threading.Condition.wait'])

    def test_alias_reassignment_cannot_hide_a_sleeper(self):
        self.assert_injection('from time import sleep as s\npause = s\npause = fake\npause(1)',
                              ['time.sleep'])
        self.assert_injection('import asyncio as a\npause = a.sleep\nasync def run():\n await pause(1)',
                              ['asyncio.sleep'])

    def test_polling_clock_in_assertion_or_conditional(self):
        for check in ('assert t.monotonic() < deadline',
                      'if t.time() > deadline: break', 'self.assertLess(t.monotonic(), deadline)'):
            source = 'import time as t\nwhile not ready():\n ' + check + '\n t.sleep(.01)'
            with self.subTest(check=check):
                self.assert_injection(source, ['time.sleep', 'polling-loop'])

    def test_untimed_waits_path_joins_and_logical_sleepers_are_not_real_waits(self):
        source = ('import threading as t\nimport os as native\nimport subprocess as sp\n'
                  'e = t.Event()\nw = t.Thread()\ne.wait()\ne.wait(None)\nw.join()\n'
                  'native.path.join("a", "b")\nseparator = chr(92)\nseparator.join(parts)\n'
                  'child = sp.Popen(argv)\nchild.wait(timeout=1)\nclock.sleep(1)')
        self.assert_injection(source, [])

    def test_optional_empty_ast_fields_do_not_change_fingerprint(self):
        first = ast.parse('time.sleep(1)').body[0].value
        second = ast.parse('time.sleep(1)').body[0].value
        second.synthetic_empty = []
        second._fields += ('synthetic_empty',)
        self.assertEqual(digest(normalized(first)), digest(normalized(second)))


    def test_star_import_aliases_cannot_hide_waits(self):
        for source, form in (
                ('from time import *\nsleep(1)', 'time.sleep'),
                ('from asyncio import *\nasync def work():\n await sleep(1)', 'asyncio.sleep'),
                ('from threading import *\ne = Event()\ne.wait(1)', 'threading.Event.wait')):
            with self.subTest(form=form):
                self.assert_injection(source, [form])

    def test_moving_a_call_into_a_loop_or_branch_needs_new_review(self):
        original = wait_calls('import time\ndef work():\n time.sleep(1)')[0]
        for body in ('for _ in range(2):\n  time.sleep(1)',
                     'if ready:\n  time.sleep(1)'):
            moved = wait_calls('import time\ndef work():\n ' + body)[0]
            with self.subTest(body=body):
                self.assertNotEqual(original['fingerprint'], moved['fingerprint'])
                self.assertEqual(original['function'], moved['function'])


if __name__ == '__main__':
    unittest.main()
