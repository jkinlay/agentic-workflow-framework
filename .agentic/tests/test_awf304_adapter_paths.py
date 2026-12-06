"""AWF-304: managed adapter writes retain unrelated namespace objects."""
import ast
import json
import os
from pathlib import Path
import runpy
import stat
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import ValidationError
from agentic.canonical import canonical, sha256
from agentic.safeio import Tree
from test_reference_controller_adapter import _base_config, FakeClock, FakeRunner
from source_only import skip_unless_source_repo


class AdapterPathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='awf304-paths-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.adapter = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))

    def test_private_config_is_exclusive_and_keeps_existing_owner_leaf(self):
        path = self.root / 'config.toml'
        path.write_bytes(b'owner')
        with self.assertRaises((ValidationError, FileExistsError)):
            self.adapter['_write_private'](path, b'new')
        self.assertEqual(b'owner', path.read_bytes())

    def test_record_does_not_truncate_a_preexisting_temporary_hardlink(self):
        owner = self.root / 'owner'
        owner.write_bytes(b'owner')
        temporary = self.root / 'record.tmp'
        os.link(owner, temporary)
        self.adapter['_write_record'](self.root / 'record.json', {'status': 'OBSERVED'})
        self.assertEqual(b'owner', owner.read_bytes())
        self.assertEqual(b'owner', temporary.read_bytes())
        self.assertEqual(canonical({'status': 'OBSERVED'}) + b'\n',
                         (self.root / 'record.json').read_bytes())

    def test_record_refuses_hardlinked_destination_and_preserves_both_names(self):
        owner = self.root / 'owner'
        owner.write_bytes(b'owner')
        path = self.root / 'record.json'
        os.link(owner, path)
        with self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, {'status': 'OBSERVED'})
        self.assertEqual(b'owner', path.read_bytes())
        self.assertEqual(b'owner', owner.read_bytes())

    def test_record_replacement_after_authentication_is_refused(self):
        path = self.root / 'record.json'
        path.write_bytes(b'old')
        replacement = self.root / 'replacement'
        replacement.write_bytes(b'owner')
        original = os.fsync
        def swapped(fd):
            os.replace(replacement, path)
            return original(fd)
        with patch.object(os, 'fsync', swapped), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, {'status': 'OBSERVED'})
        self.assertEqual(b'owner', path.read_bytes())

    def test_valid_record_updates_keep_canonical_bytes(self):
        path = self.root / 'record.json'
        for value in ({'status': 'INTENT'}, {'status': 'OBSERVED', 'id': 'one'}):
            self.adapter['_write_record'](path, value)
            self.assertEqual(canonical(value) + b'\n', path.read_bytes())
        self.adapter['_write_private'](self.root / 'config.toml', b'private\n')
        self.assertEqual(b'private\n', (self.root / 'config.toml').read_bytes())

    def test_watcher_can_replace_handoff_during_parent_publication(self):
        path = self.root / 'run.handoff.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        raw = canonical(value) + b'\n'
        replace = os.replace
        watcher_writes = []

        def publish_then_watcher(source, destination, **kwargs):
            replace(source, destination, **kwargs)
            if Path(destination).name == path.name and not watcher_writes:
                watcher_writes.append(True)
                # The detached watcher publishes this identical handoff on entry,
                # then startup/terminal proofs alongside the parent's record.
                for target in (path, self.root / 'run.startup.json',
                               self.root / 'run.terminal.json'):
                    fd, temporary = tempfile.mkstemp(prefix='.awf-durable-', dir=self.root)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    replace(temporary, target)

        namespace = self.adapter['_write_record'].__globals__
        rename = namespace.get('_rename_record_noreplace')
        def published(tree, source, destination):
            rename(tree, source, destination)
            # Keep the same post-publication watcher injection at the new syscall.
            publish_then_watcher_no_move(tree.root / destination)
        def publish_then_watcher_no_move(destination):
            if Path(destination).name == path.name and not watcher_writes:
                watcher_writes.append(True)
                for target in (path, self.root / 'run.startup.json',
                               self.root / 'run.terminal.json'):
                    fd, temporary = tempfile.mkstemp(prefix='.awf-durable-', dir=self.root)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    replace(temporary, target)
        injection = (patch.dict(namespace, {'_rename_record_noreplace': published}) if rename
                     else patch.object(os, 'replace', publish_then_watcher))
        with injection:
            self.adapter['_write_record'](path, value)
        self.assertEqual([True], watcher_writes)
        for name in ('run.handoff.json', 'run.startup.json', 'run.terminal.json'):
            self.assertEqual(raw, (self.root / name).read_bytes())

    def test_transient_unsafe_metadata_rechecks_and_accepts_identical_arrival(self):
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        raw = canonical(value) + b'\n'
        for phase in ('before', 'after'):
            for field, transient in (('st_nlink', 0), ('st_nlink', 2),
                                     ('st_mode', stat.S_IFDIR), ('st_mode', stat.S_IFLNK),
                                     ('st_file_attributes', 0x400)):
                with self.subTest(phase=phase, field=field, transient=transient):
                    path = self.root / ('handoff-' + phase + field + str(transient))
                    namespace = self.adapter['_write_record'].__globals__
                    rename, exclusive = namespace['_rename_record_noreplace'], Tree.write_exclusive
                    operation = 'lstat' if os.name == 'nt' else 'stat'
                    original = getattr(os, operation)
                    armed, observations, arrivals = [], [], []

                    def create(tree, *args, **kwargs):
                        result = exclusive(tree, *args, **kwargs)
                        if phase == 'before':
                            armed.append(True)
                        return result

                    def publish(tree, source, destination):
                        result = rename(tree, source, destination)
                        if phase == 'after' and destination == path.name:
                            armed.append(True)
                        return result

                    def metadata(leaf, *args, **kwargs):
                        if armed and Path(leaf).name == path.name:
                            if not arrivals:
                                replacement = self.root / 'watcher-arrival'
                                replacement.write_bytes(raw)
                                os.replace(replacement, path)
                                arrivals.append(original(path).st_ino)
                            info = original(leaf, *args, **kwargs)
                            observations.append(True)
                            if len(observations) <= 2:
                                fields = {name: getattr(info, name) for name in
                                          ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_mode', 'st_nlink')}
                                fields[field] = transient
                                return SimpleNamespace(**fields)
                            return info
                        return original(leaf, *args, **kwargs)

                    with patch.object(Tree, 'write_exclusive', create), \
                            patch.dict(namespace, {'_rename_record_noreplace': publish}), \
                            patch.object(os, operation, metadata):
                        self.adapter['_write_record'](path, value)
                    self.assertEqual(3, len(observations))
                    self.assertEqual([path.stat().st_ino], arrivals)
                    self.assertEqual(raw, path.read_bytes())

    def test_transient_metadata_does_not_accept_different_arrival(self):
        for phase in ('before', 'after'):
            with self.subTest(phase=phase):
                path = self.root / ('different-' + phase)
                raw = canonical(dict(status='OTHER')) + b'\n'
                namespace = self.adapter['_write_record'].__globals__
                rename, exclusive = namespace['_rename_record_noreplace'], Tree.write_exclusive
                operation = 'lstat' if os.name == 'nt' else 'stat'
                original = getattr(os, operation)
                armed, observations = [], []

                def create(tree, *args, **kwargs):
                    result = exclusive(tree, *args, **kwargs)
                    if phase == 'before':
                        armed.append(True)
                    return result

                def publish(tree, source, destination):
                    result = rename(tree, source, destination)
                    if phase == 'after' and destination == path.name:
                        armed.append(True)
                    return result

                def metadata(leaf, *args, **kwargs):
                    if armed and Path(leaf).name == path.name:
                        if not observations:
                            replacement = self.root / 'different-arrival'
                            replacement.write_bytes(raw)
                            os.replace(replacement, path)
                        info = original(leaf, *args, **kwargs)
                        observations.append(True)
                        if len(observations) <= 2:
                            fields = {name: getattr(info, name) for name in
                                      ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_mode', 'st_nlink')}
                            fields['st_nlink'] = 0
                            return SimpleNamespace(**fields)
                        return info
                    return original(leaf, *args, **kwargs)

                message = ('changed before publication' if phase == 'before' else
                           'changed at or after publication')
                with patch.object(Tree, 'write_exclusive', create), \
                        patch.dict(namespace, {'_rename_record_noreplace': publish}), \
                        patch.object(os, operation, metadata), \
                        self.assertRaisesRegex(ValidationError, message):
                    self.adapter['_write_record'](path, dict(status='LAUNCHED'))
                self.assertEqual(3, len(observations))
                self.assertEqual(raw, path.read_bytes())

    def test_persistently_unsafe_arrival_is_refused_without_overwriting_it(self):
        for kind in ('hardlink', 'directory'):
            with self.subTest(kind=kind):
                path = self.root / ('unsafe-' + kind)
                owner = self.root / ('owner-' + kind)
                owner.write_bytes(b'owner')
                exclusive = Tree.write_exclusive
                arrivals = []

                def create(tree, *args, **kwargs):
                    result = exclusive(tree, *args, **kwargs)
                    if not arrivals:
                        if kind == 'hardlink':
                            os.link(owner, path)
                        else:
                            path.mkdir()
                        arrivals.append(True)
                    return result

                with patch.object(Tree, 'write_exclusive', create), self.assertRaises(ValidationError):
                    self.adapter['_write_record'](path, dict(status='LAUNCHED'))
                self.assertEqual([True], arrivals)
                self.assertEqual(b'owner', owner.read_bytes())
                if kind == 'hardlink':
                    self.assertEqual(2, path.stat().st_nlink)
                    self.assertEqual(b'owner', path.read_bytes())
                else:
                    self.assertTrue(path.is_dir())
                    self.assertEqual([], list(path.iterdir()))

    def test_overlapping_record_writers_own_distinct_temporaries(self):
        path = self.root / 'run.handoff.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        fsync, mkstemp, exclusive = os.fsync, tempfile.mkstemp, Tree.write_exclusive
        watcher_writes, temporaries = [], []

        def created(*args, **kwargs):
            fd, temporary = mkstemp(*args, **kwargs)
            temporaries.append(temporary)
            return fd, temporary

        def create_record(tree, relative, *args, **kwargs):
            temporaries.append(str(tree.root / relative))
            return exclusive(tree, relative, *args, **kwargs)

        def flushed(fd):
            fsync(fd)
            if not watcher_writes:
                watcher_writes.append(True)
                self.adapter['_write_record'](path, value)
                self.adapter['_write_record'](self.root / 'run.startup.json', value)

        with patch.object(os, 'fsync', flushed), patch.object(tempfile, 'mkstemp', created), \
                patch.object(Tree, 'write_exclusive', create_record):
            self.adapter['_write_record'](path, value)
        self.assertEqual([True], watcher_writes)
        self.assertEqual(3, len(temporaries))
        self.assertEqual(3, len(set(temporaries)))
        for name in ('run.handoff.json', 'run.startup.json'):
            self.assertEqual(canonical(value) + b'\n', (self.root / name).read_bytes())

    def publication_interleaving(self, path, value, concurrent):
        # Pause A at the publication syscall, after every identity observation.
        function = self.adapter['_write_record']
        namespace = function.__globals__
        key = '_rename_record_noreplace'
        original = namespace.get(key, os.replace)
        arrivals = []
        initially_present = path.exists()
        def paused(*args, **kwargs):
            destination = args[-1] if key in namespace else args[1]
            if Path(destination).name == path.name and not arrivals:
                arrivals.append(None)
                if initially_present and not path.exists():
                    # A different API retry in this gap now fails closed. Inject
                    # a noncooperating publisher to test the latest fault window.
                    replacement = self.root / 'concurrent-fault'
                    with replacement.open('wb') as stream:
                        stream.write(canonical(concurrent) + b'\n')
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(replacement, path)
                else:
                    function(path, concurrent)
                arrivals[0] = path.stat().st_ino
            return original(*args, **kwargs)
        target = patch.dict(namespace, {key: paused}) if key in namespace else patch.object(os, 'replace', paused)
        with target:
            function(path, value)
        return arrivals

    def test_different_arrival_at_final_publication_is_never_overwritten(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                path = self.root / ('existing.json' if existing else 'absent.json')
                if existing:
                    path.write_bytes(b'old')
                other = dict(status='OTHER')
                with self.assertRaises(ValidationError):
                    self.publication_interleaving(path, dict(status='A'), other)
                self.assertEqual(canonical(other) + b'\n', path.read_bytes())
                self.assertTrue(list(self.root.glob('.awf-record-*')))

    def test_identical_arrival_at_final_publication_is_accepted_without_replacement(self):
        path = self.root / 'run.handoff.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        arrivals = self.publication_interleaving(path, value, value)
        self.assertEqual(1, len(arrivals))
        self.assertEqual(arrivals[0], path.stat().st_ino)
        self.assertEqual(canonical(value) + b'\n', path.read_bytes())

    def test_metadata_verification_allows_an_identical_watcher_rename(self):
        path = self.root / 'run.handoff.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        raw = canonical(value) + b'\n'
        observed = []
        stat_call = os.lstat if os.name == 'nt' else os.stat
        def reading(target, *args, **kwargs):
            info = stat_call(target, *args, **kwargs)
            matches = (Path(target) == path if os.name == 'nt' else
                       target == path.name and kwargs.get('dir_fd') is not None)
            if matches and not observed:
                replacement = self.root / 'watcher'
                replacement.write_bytes(raw)
                os.replace(replacement, path)
                observed.append(True)
            return info
        with patch.object(os, 'lstat' if os.name == 'nt' else 'stat', reading):
            self.adapter['_write_record'](path, value)
        self.assertEqual([True], observed)
        self.assertEqual(raw, path.read_bytes())

    def test_different_arrival_at_displacement_is_restored_and_refused(self):
        path = self.root / 'existing.json'
        path.write_bytes(b'old')
        other = canonical(dict(status='OTHER')) + b'\n'
        namespace = self.adapter['_write_record'].__globals__
        rename = namespace.get('_rename_record_noreplace')
        if rename is None:
            self.skipTest('No displacement syscall on slice 2; final-publication regression covers baseline')
        arrivals = []
        def paused(tree, source, destination):
            if source == path.name and not arrivals:
                arrivals.append(True)
                replacement = self.root / 'other'
                replacement.write_bytes(other)
                os.replace(replacement, path)
            return rename(tree, source, destination)
        with patch.dict(namespace, {'_rename_record_noreplace': paused}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, dict(status='A'))
        self.assertEqual([True], arrivals)
        self.assertEqual(other, path.read_bytes())

    def test_interrupted_update_refuses_different_retry_without_recreating_record(self):
        path = self.root / 'interrupted.json'
        path.write_bytes(b'old')
        namespace = self.adapter['_write_record'].__globals__
        rename = namespace['_rename_record_noreplace']
        def interrupted(tree, source, destination):
            rename(tree, source, destination)
            if source == path.name:
                raise OSError('injected crash after prior retention')
        with patch.dict(namespace, {'_rename_record_noreplace': interrupted}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, dict(status='A'))
        self.assertFalse(path.exists())
        with self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, dict(status='DIFFERENT'))
        self.assertFalse(path.exists())
        self.assertIn(b'old', [p.read_bytes() for p in self.root.iterdir()])

    def test_stale_failed_proposal_cannot_complete_another_interrupted_update(self):
        path = self.root / 'bound-recovery.json'
        path.write_bytes(b'old')
        namespace = self.adapter['_write_record'].__globals__
        rename = namespace['_rename_record_noreplace']
        first, stale = dict(status='A'), dict(status='B')
        def failed(tree, source, destination):
            if source == path.name:
                raise OSError('injected failure before prior retention')
            return rename(tree, source, destination)
        with patch.dict(namespace, {'_rename_record_noreplace': failed}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, stale)
        self.assertEqual(b'old', path.read_bytes())
        self.assertTrue(any(p.read_bytes() == canonical(stale) + b'\n'
                            for p in self.root.glob('.awf-record-*')))
        def interrupted(tree, source, destination):
            rename(tree, source, destination)
            if source == path.name:
                raise OSError('injected crash after prior retention')
        with patch.dict(namespace, {'_rename_record_noreplace': interrupted}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, first)
        self.assertFalse(path.exists())
        retained = {p.name: p.read_bytes() for p in self.root.iterdir()}
        for other in (stale, dict(status='UNSEEN'), dict(status='old')):
            with self.subTest(other=other), self.assertRaises(ValidationError):
                self.adapter['_write_record'](path, other)
            self.assertFalse(path.exists())
            self.assertEqual(retained, {p.name: p.read_bytes() for p in self.root.iterdir()})
        proposal = next(p for p in self.root.glob('.awf-record-*')
                        if p.read_bytes() == canonical(first) + b'\n')
        proposal_identity = proposal.stat().st_ino
        self.adapter['_write_record'](path, first)
        self.assertEqual(canonical(first) + b'\n', path.read_bytes())
        self.assertEqual(proposal_identity, path.stat().st_ino)
        self.assertFalse(proposal.exists(), 'completion consumes its bound proposal')
        self.assertIn(b'old', [p.read_bytes() for p in self.root.iterdir()])
        self.adapter['_write_record'](path, dict(status='NEXT'))
        self.assertEqual(canonical(dict(status='NEXT')) + b'\n', path.read_bytes())

    @skip_unless_source_repo()
    def test_virtual_removal_of_native_noreplace_flag_fails_mutation_guard(self):
        guard = runpy.run_path(str(ROOT / 'scripts/tests/test_path_mutation_guard.py'))
        source = ROOT / '.agentic/adapters/reference_controller_adapter.py'
        program = ast.parse(source.read_text(encoding='utf-8'))
        helper = next(node for node in program.body if isinstance(node, ast.FunctionDef)
                      and node.name == '_rename_record_noreplace')
        native = [node for node in ast.walk(helper) if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Name) and node.func.id in {'operation', 'rename'}]
        self.assertEqual(1, len(native))
        native[0].args[-1] = ast.Constant(0)  # Native rename may now overwrite.
        altered = self.root / 'without-noreplace.py'
        altered.write_text(ast.unparse(program), encoding='utf-8')
        fingerprints = lambda path: {call['fingerprint'] for call in guard['mutation_calls'](path)}
        original, weakened = fingerprints(source), fingerprints(altered)
        self.assertTrue(weakened - original, 'removing RENAME_NOREPLACE must be unreviewed')
        reviewed = {row['fingerprint'] for row in json.loads(guard['ALLOWLIST'].read_text(encoding='utf-8'))
                    if row['path'] == source.relative_to(ROOT).as_posix()}
        self.assertTrue(weakened - reviewed)

    def test_recovery_refuses_a_different_displaced_prior_even_with_matching_proposal(self):
        path = self.root / 'changed-prior.json'
        path.write_bytes(b'old')
        replacement = self.root / 'replacement'
        replacement.write_bytes(b'owner')
        value = dict(status='A')
        namespace = self.adapter['_write_record'].__globals__
        rename = namespace['_rename_record_noreplace']
        def interrupted(tree, source, destination):
            if source == path.name:
                os.replace(replacement, path)
            rename(tree, source, destination)
            if source == path.name:
                raise OSError('injected crash before displaced identity verification')
        with patch.dict(namespace, {'_rename_record_noreplace': interrupted}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, value)
        self.assertFalse(path.exists())
        retained = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, value)
        self.assertFalse(path.exists())
        self.assertEqual(retained, {p.name: p.read_bytes() for p in self.root.iterdir()})
        self.assertIn(b'owner', retained.values())

    def test_ambiguous_interrupted_transactions_refuse_every_completion(self):
        path = self.root / 'ambiguous.json'
        path.write_bytes(b'old')
        namespace = self.adapter['_write_record'].__globals__
        rename = namespace['_rename_record_noreplace']
        first, second = dict(status='A'), dict(status='B')
        def interrupted(tree, source, destination):
            rename(tree, source, destination)
            if source == path.name:
                raise OSError('injected crash after prior retention')
        with patch.dict(namespace, {'_rename_record_noreplace': interrupted}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, first)
        # A noncooperating writer occupies the name before another update.
        path.write_bytes(b'owner arrival')
        with patch.dict(namespace, {'_rename_record_noreplace': interrupted}), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, second)
        self.assertFalse(path.exists())
        retained = {p.name: p.read_bytes() for p in self.root.iterdir()}
        for value in (first, second, dict(status='UNSEEN')):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.adapter['_write_record'](path, value)
            self.assertFalse(path.exists())
            self.assertEqual(retained, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_identical_writer_in_the_displacement_gap_is_accepted(self):
        path = self.root / 'run.handoff.json'
        path.write_bytes(b'old')
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        namespace = self.adapter['_write_record'].__globals__
        rename = namespace['_rename_record_noreplace']
        arrivals = []
        def paused(tree, source, destination):
            rename(tree, source, destination)
            if source == path.name and not arrivals:
                self.assertFalse(path.exists())
                arrivals.append(None)
                self.adapter['_write_record'](path, value)
                arrivals[0] = path.stat().st_ino
        with patch.dict(namespace, {'_rename_record_noreplace': paused}):
            self.adapter['_write_record'](path, value)
        self.assertEqual(1, len(arrivals))
        self.assertEqual(arrivals[0], path.stat().st_ino)
        self.assertEqual(canonical(value) + b'\n', path.read_bytes())

    def test_ticket_creation_displacement_gap_cannot_allow_a_second_post(self):
        from test_awf316_w8 import creation_host
        from test_reference_controller_adapter import FakeHttp
        config = _base_config(self.root)
        config.update(usage={}, test_reporting_on=False)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        accepted = json.loads(accepted_path.read_text(encoding='utf-8'))
        accepted['jira']['scope'].update(allow_entire_project=True, included_epics=[],
            labels_any=[], components_any=[], additional_jql='')
        accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        ports = creation_host(config)
        request = dict(operation_id='gap-retry', preparation=None, fields=dict(
            project=dict(id='project-1'), issuetype=dict(name='Task'),
            summary='Synthetic ticket', labels=['awf-created']))
        namespace = ports['create_ticket'].__globals__
        rename = namespace['_rename_record_noreplace']
        http_request = FakeHttp.request
        posts, arrivals = [], []
        def counted(http, method, url, **kwargs):
            if method == 'POST' and url.endswith('/rest/api/3/issue'):
                posts.append(True)
            return http_request(http, method, url, **kwargs)
        def paused(tree, source, destination):
            rename(tree, source, destination)
            if source.startswith('ticket-create-') and not arrivals:
                arrivals.append(True)
                self.assertFalse((tree.root / source).exists())
                with self.assertRaises(ValidationError):
                    ports['create_ticket'](request)
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), \
                patch.object(FakeHttp, 'request', counted), \
                patch.dict(namespace, {'_rename_record_noreplace': paused}):
            self.assertEqual(dict(id='100', key='EX-42'), ports['create_ticket'](request))
            self.assertEqual(dict(id='100', key='EX-42'), ports['create_ticket'](request))
        self.assertEqual([True], arrivals)
        self.assertEqual([True], posts)

    def test_watcher_handoff_contains_only_the_parents_identical_process_identity(self):
        handoff = self.root / 'watcher.handoff.json'
        spec = self.root / 'spec.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        spec.write_text(json.dumps(dict(launch_nonce='fixture', handoff_path=str(handoff),
            terminal_proof_path=str(self.root / 'terminal'), startup_proof_path=str(self.root / 'startup'))))
        script = self.adapter['_SubprocessRunner']._WATCHER
        program = ast.parse(script)
        # Execute exactly the shipped prelude through its first durable call.
        handoffs = [node for node in program.body if isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id == 'durable'
                    and isinstance(node.value.args[0], ast.Name) and node.value.args[0].id == 'handoff']
        self.assertEqual(1, len(handoffs))
        prefix = ast.Module(body=program.body[:program.body.index(handoffs[0]) + 1], type_ignores=[])
        with patch.object(sys, 'argv', ['watcher', str(spec)]), patch.object(os, 'getpid', return_value=123):
            exec(compile(prefix, '<watcher-prelude>', 'exec'), {})
        self.assertEqual(canonical(value) + b'\n', handoff.read_bytes())
        self.adapter['_write_record'](handoff, value)
        self.assertEqual(canonical(value) + b'\n', handoff.read_bytes())

    @unittest.skipIf(os.name == 'nt', 'POSIX directory-descriptor swap; Windows pins deny directory replacement')
    def test_parent_swap_before_temporary_creation_never_writes_outward(self):
        parent, retained, outward = (self.root / name for name in ('parent', 'retained', 'outward'))
        parent.mkdir()
        outward.mkdir()
        original_create, original_temp = Tree.write_exclusive, tempfile.mkstemp
        swapped = []
        def swap():
            if not swapped:
                swapped.append(True)
                parent.rename(retained)
                parent.symlink_to(outward, target_is_directory=True)
        def create(tree, *args, **kwargs):
            swap()
            return original_create(tree, *args, **kwargs)
        def temporary(*args, **kwargs):
            swap()
            return original_temp(*args, **kwargs)
        with patch.object(Tree, 'write_exclusive', create), patch.object(tempfile, 'mkstemp', temporary):
            with self.assertRaises(ValidationError):
                self.adapter['_write_record'](parent / 'record.json', dict(status='A'))
        self.assertEqual([True], swapped)
        self.assertEqual([], list(outward.iterdir()))

    @unittest.skipUnless(os.name == 'nt', 'Windows directory sharing denial; POSIX uses descriptor confinement')
    def test_windows_parent_pin_prevents_reparse_redirection_before_creation(self):
        parent, moved, outward = (self.root / name for name in ('parent', 'moved', 'outward'))
        parent.mkdir()
        outward.mkdir()
        original_create, original_temp = Tree.write_exclusive, tempfile.mkstemp
        denied = []
        def redirect():
            if not denied:
                # Renaming the pinned directory is the prerequisite to installing
                # an outward junction/reparse point at this pathname.
                with self.assertRaises(PermissionError):
                    os.rename(parent, moved)
                denied.append(True)
        def create(tree, *args, **kwargs):
            redirect()
            return original_create(tree, *args, **kwargs)
        def temporary(*args, **kwargs):
            redirect()
            return original_temp(*args, **kwargs)
        with patch.object(Tree, 'write_exclusive', create), patch.object(tempfile, 'mkstemp', temporary):
            self.adapter['_write_record'](parent / 'record.json', dict(status='A'))
        self.assertEqual([True], denied)
        self.assertEqual([], list(outward.iterdir()))
        self.assertFalse(moved.exists())

    def ports(self):
        return self.adapter['build_adapters']({**_base_config(self.root),
            '_runner': FakeRunner(), '_clock': FakeClock()})

    def test_outbox_hardlink_is_refused_without_touching_owner_bytes(self):
        ports = self.ports()
        outbox = self.root / 'outbox'
        outbox.mkdir(exist_ok=True)
        owner = self.root / 'owner'
        owner.write_bytes(b'')
        os.link(owner, outbox / 'controller-status.jsonl')
        with self.assertRaises(ValidationError):
            ports['deliver_status']({'delivery_id': 'one'})
        self.assertEqual(b'', owner.read_bytes())

    def test_outbox_valid_receipt_bytes_order_and_idempotency_are_preserved(self):
        ports = self.ports()
        first = ports['deliver_status']({'delivery_id': 'one'})
        path = self.root / 'outbox/controller-status.jsonl'
        raw = path.read_bytes()
        self.assertEqual(first, ports['deliver_status']({'delivery_id': 'one'}))
        self.assertEqual(raw, path.read_bytes())
        ports['deliver_status']({'delivery_id': 'two'})
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        self.assertEqual(['one', 'two'], [row['delivery_id'] for row in rows])
        self.assertTrue(path.read_bytes().startswith(raw))

    def test_ticket_intent_checks_parent_custody_before_provider_post(self):
        from test_awf316_w8 import creation_host
        config = _base_config(self.root)
        config.update(usage={}, test_reporting_on=False)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        accepted = json.loads(accepted_path.read_text(encoding='utf-8'))
        accepted['jira']['scope'].update(allow_entire_project=True, included_epics=[],
            labels_any=[], components_any=[], additional_jql='')
        accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        ports = creation_host(config)
        request = dict(operation_id='scope-case', preparation=None, fields=dict(
            project=dict(id='project-1'), issuetype=dict(name='Task'),
            summary='Synthetic ticket', labels=['awf-created']))
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), \
                patch.object(Tree, 'write_exclusive', side_effect=ValidationError('lost parent custody')), \
                self.assertRaisesRegex(ValidationError, 'lost parent custody'):
            ports['create_ticket'](request)
        self.assertEqual([], list(Path(config['codex']['run_record_directory']).glob('ticket-create-*.json')))

    def test_ticket_intent_tolerates_watchers_vanishing_sibling_temporary(self):
        from test_awf316_w8 import creation_host
        config = _base_config(self.root)
        config.update(usage={}, test_reporting_on=False)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        accepted = json.loads(accepted_path.read_text(encoding='utf-8'))
        accepted['jira']['scope'].update(allow_entire_project=True, included_epics=[],
            labels_any=[], components_any=[], additional_jql='')
        accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        ports = creation_host(config)
        records = Path(config['codex']['run_record_directory'])
        fd, temporary_name = tempfile.mkstemp(prefix='.awf-durable-', dir=records)
        temporary = Path(temporary_name)
        raw = canonical(dict(status='RUNNING')) + b'\n'
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        published = records / 'run.startup.json'
        watcher_writes = []
        scandir, exclusive = os.scandir, Tree.write_exclusive

        def publish():
            if not watcher_writes:
                os.replace(temporary, published)
                watcher_writes.append(True)

        class VanishingEntry:
            def __enter__(self):
                self.entries = scandir(records)
                return self

            def __iter__(self):
                for entry in self.entries:
                    if entry.name == temporary.name:
                        publish()
                    yield entry

            def __exit__(self, *args):
                self.entries.close()

        def concurrent_scan(directory):
            matches = (os.fstat(directory).st_ino == records.stat().st_ino
                       if isinstance(directory, int) else Path(directory) == records)
            return VanishingEntry() if matches else scandir(directory)

        def create(tree, *args, **kwargs):
            if tree.root == records:
                publish()
            return exclusive(tree, *args, **kwargs)

        request = dict(operation_id='concurrent-intent', preparation=None, fields=dict(
            project=dict(id='project-1'), issuetype=dict(name='Task'),
            summary='Synthetic ticket', labels=['awf-created']))
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), \
                patch.object(os, 'scandir', concurrent_scan), \
                patch.object(Tree, 'write_exclusive', create):
            self.assertEqual(dict(id='100', key='EX-42'), ports['create_ticket'](request))
        self.assertEqual([True], watcher_writes)
        self.assertEqual(raw, published.read_bytes())

    def test_outbox_parent_refusal_precedes_any_directory_creation(self):
        ports = self.ports()
        outbox = self.root / 'outbox'
        self.assertFalse(outbox.exists())
        with patch.object(Tree, '__init__', side_effect=ValidationError('unsafe parent')), \
                self.assertRaises(ValidationError):
            ports['deliver_status']({'delivery_id': 'one'})
        self.assertFalse(outbox.exists())
