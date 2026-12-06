"""AWF-164: first-use ownership races use native locks and process barriers."""
from contextlib import ExitStack
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import continuous_controller as controller
from agentic.heavy_validation_controller import FileLeaseBroker

NOW = '2026-10-02T10:00:00Z'
ISSUE = 'EX-42'
BOUND = 30


def _ownership(store, kind):
    if kind == 'claim':
        return controller._jira_claim_ownership(store, 'fixture-operation')
    return controller._batch_jira_ownership(store, issue_id=ISSUE if kind == 'issue' else None)


def _lock_path(path, kind):
    suffix = {'issue': '.jira-issue-' + hashlib.sha256(ISSUE.encode()).hexdigest() + '.lock',
              'claim': '.jira-claim-' + hashlib.sha256(b'fixture-operation').hexdigest() + '.lock',
              'batch': '.t11.lock'}[kind]
    return Path(str(path) + suffix)


def _winner(path, kind, channel):
    try:
        with _ownership(SimpleNamespace(path=Path(path)), kind) as owned:
            channel.send({'owned': owned})
            channel.recv()
    finally:
        channel.close()


def _lifecycle(store, calls, event='WORKER_STARTED'):
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / 'examples/PROJECT_CONFIG.yaml').read_text(encoding='utf-8'))
    jira = config['jira']
    provider = {key: jira[source] for key, source in (
        ('cloud_id', 'cloud_id'), ('site', 'site'), ('project_id', 'provider_project_id'),
        ('project_key', 'project_key'), ('controller_actor_id', 'controller_actor_id'))}

    def write(record):
        calls.append('write')
        return {'operation_id': record['operation_id'], 'issue_id': ISSUE,
                'status': 'ATTEMPTED', 'observed_at': NOW, 'jira_provider': provider}

    def read(record, operation):
        calls.append('readback')
        return {'issue_id': ISSUE, 'status': 'In Progress', 'actor': 'fixture-controller',
                'observed_at': NOW, 'jira_provider': provider}

    return controller.production_jira_lifecycle(store, config=config,
        contract={'owner_closure_required': False}, event=event,
        facts={'run_registered': True, 'worktree_verified': True} if event == 'WORKER_STARTED' else {},
        binding={'issue_id': ISSUE}, issue_type='LEAF', state='DISPATCHED',
        producer_id='fixture-controller', run_id='00000000-0000-4000-8000-000000000164',
        now=NOW, evidence=['urn:awf:fixture:ownership-race'], transition_id='31',
        observe_provider_identity=lambda: dict(provider),
        observe_issue_identity=lambda issue: {'issue_key': issue, 'observed_at': NOW},
        observe_issue_policy=lambda issue: {'issue_key': issue, 'issue_type': 'LEAF',
            'observed_at': NOW, 'snapshot': {'issue_id': issue, 'project_key': 'EX',
                'epic_ids': [], 'component_ids': [], 'labels': ['awf-fixture'], 'summary': 'Routine work'}},
        read_current_status=lambda binding: {'issue_id': ISSUE, 'status_id': 'Ready',
            'observed_at': NOW, 'jira_provider': provider},
        write_transition=write, read_transition=read)


def _contender(path, kind, lifecycle, channel):
    """Pause after observing zero size, or before seek when no size check exists.

    Native open/write/locking remain real. The fstat snapshot is taken BEFORE
    the winner runs, forcing the original stale-empty initialization write.
    """
    target = _lock_path(path, kind).resolve()
    real_open, real_stat, real_seek = os.open, os.fstat, os.lseek
    descriptor = None
    paused = False
    calls = []

    def pause():
        nonlocal paused
        if not paused:
            paused = True
            channel.send({'paused': True})
            channel.recv()

    def opened(name, *args, **kwargs):
        nonlocal descriptor
        result = real_open(name, *args, **kwargs)
        if Path(name).resolve() == target:
            descriptor = result
        return result

    def stat(fd):
        result = real_stat(fd)
        if fd == descriptor and result.st_size == 0:
            pause()
        return result

    def seek(fd, *args):
        if fd == descriptor:
            pause()
        return real_seek(fd, *args)

    try:
        store = (controller.ContinuousControllerStore(Path(path), ['A']) if lifecycle
                 else SimpleNamespace(path=Path(path)))
        with patch.object(os, 'open', opened), patch.object(os, 'fstat', stat), patch.object(os, 'lseek', seek):
            if lifecycle:
                result = _lifecycle(store, calls)
            else:
                with _ownership(store, kind) as owned:
                    result = {'owned': owned}
        channel.send({'result': result, 'calls': calls})
    except Exception as exc:
        channel.send({'error': type(exc).__name__, 'errno': getattr(exc, 'errno', None),
                      'detail': str(exc), 'calls': calls})
    finally:
        channel.close()


def _broker(path):
    return FileLeaseBroker(path, 'ownership-race', {
        'max_workers': 1, 'max_heavy_jobs': 1, 'max_gpu_jobs': 0,
        'resources': {}, 'engines': {}})


def _broker_holder(path, channel):
    def hold(state):
        channel.send({'holding': True})
        channel.recv()
        state['next_fence'] += 1
        return state['next_fence']

    try:
        result = _broker(path)._transaction(hold)
        channel.send({'result': result})
    finally:
        channel.close()


def _broker_contender(path, channel):
    """Retain a real empty-file snapshot until another process owns byte zero."""
    broker = _broker(path)
    real_stat, real_lock = os.fstat, FileLeaseBroker._lock
    paused = False
    calls = []

    def pause():
        nonlocal paused
        if not paused:
            paused = True
            channel.send({'paused': True})
            channel.recv()

    def stat(fd):
        result = real_stat(fd)
        if result.st_size == 0:
            pause()
        return result

    def lock(stream):
        pause()
        # A real nonblocking probe proves the other process owns the lock.
        # The production blocking acquisition must then complete after release.
        if os.name == 'nt':
            import msvcrt
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                pass
            else:
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                raise AssertionError('holder did not own byte zero')
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                raise AssertionError('holder did not own the lock')
        channel.send({'contended': True, 'calls': list(calls)})
        real_lock(stream)

    def operation(state):
        calls.append('operation')
        return state['next_fence']

    try:
        with patch.object(os, 'fstat', stat), patch.object(
                FileLeaseBroker, '_lock', staticmethod(lock)):
            result = broker._transaction(operation)
        channel.send({'result': result, 'calls': calls})
    except Exception as exc:
        channel.send({'error': type(exc).__name__, 'errno': getattr(exc, 'errno', None),
                      'detail': str(exc), 'calls': calls})
    finally:
        channel.close()


class OwnershipInitializationRaceTests(unittest.TestCase):
    def receive(self, channel):
        self.assertTrue(channel.poll(BOUND), 'child did not reach the process barrier')
        return channel.recv()

    def start_child(self, children, target, *args):
        context = multiprocessing.get_context('spawn')
        parent, child = context.Pipe()
        process = context.Process(target=target, args=(*args, child))
        process.start()
        child.close()
        children.callback(parent.close)

        def finish():
            if process.is_alive():
                process.kill()
            process.join(BOUND)
            self.assertFalse(process.is_alive(), 'owned child did not exit')
            process.close()
        children.callback(finish)
        return process, parent

    def race(self, *, killed, lifecycle=False, kind='issue'):
        with tempfile.TemporaryDirectory(prefix='awf164-') as temporary, ExitStack() as children:
            path = Path(temporary) / 'controller.sqlite'
            store = controller.ContinuousControllerStore(path, ['A'])
            contender, contender_channel = self.start_child(children, _contender, str(path), kind, lifecycle)
            self.assertEqual({'paused': True}, self.receive(contender_channel))
            lock_path = _lock_path(path, kind)
            self.assertEqual(0, lock_path.stat().st_size)
            before = lock_path.stat()
            if lifecycle:
                row, = store.jira_operations(ISSUE)
                self.assertEqual('IN_FLIGHT', row['status'])
                self.assertIsNone(row['operation_json'])
            winner, winner_channel = self.start_child(children, _winner, str(path), kind)
            self.assertEqual({'owned': True}, self.receive(winner_channel))
            contender_channel.send('resume')
            outcome = self.receive(contender_channel)
            contender.join(BOUND)
            self.assertEqual(0, contender.exitcode)
            if lifecycle:
                row, = store.jira_operations(ISSUE)
                self.assertNotEqual('IN_FLIGHT', row['status'], outcome)
                self.assertIsNone(row['operation_json'])
                self.assertIsNone(row['readback_json'])
            self.assertEqual([], outcome['calls'])
            # Release the winner before assertions about the original defect,
            # so failed RED cases also prove and cleanly join owned children.
            if killed:
                winner.kill()
            else:
                winner_channel.send('exit normally')
            winner.join(BOUND)
            self.assertFalse(winner.is_alive())
            if killed:
                self.assertNotEqual(0, winner.exitcode)
            else:
                self.assertEqual(0, winner.exitcode)
            self.assertTrue(os.path.samestat(before, lock_path.stat()))
            with _ownership(store, kind) as owned:
                self.assertTrue(owned, 'ownership was not released by winner exit')
            self.assertNotIn('error', outcome, outcome)
            if lifecycle:
                self.assertFalse(outcome['result']['planned'])
                self.assertIn('owned or durably stopped', outcome['result']['reason'])
                self.assertEqual('FAILED', row['status'])
                # Restart and use the existing explicit no-write recovery route.
                restarted = controller.ContinuousControllerStore(path, ['A'])
                calls = []
                recovery = _lifecycle(restarted, calls, event='BLOCK')
                self.assertFalse(recovery['planned'], recovery)
                self.assertEqual([], calls)
                recovered, = restarted.jira_operations(ISSUE)
                self.assertEqual('PENDING', recovered['status'])
                self.assertEqual(row['operation_id'], recovered['operation_id'])
                success = _lifecycle(restarted, calls)
                self.assertEqual('SUCCEEDED', success['record']['status'], success)
                self.assertEqual(['write', 'readback'], calls)
            else:
                self.assertEqual({'owned': False}, outcome['result'])

    def broker_race(self, *, killed):
        with tempfile.TemporaryDirectory(prefix='awf164-broker-') as temporary, ExitStack() as children:
            path = Path(temporary).resolve() / 'broker.json'
            contender, contender_channel = self.start_child(children, _broker_contender, str(path))
            self.assertEqual({'paused': True}, self.receive(contender_channel))
            lock_path = _broker(path).lock_path
            self.assertEqual(b'', lock_path.read_bytes())
            before = lock_path.stat()
            holder, holder_channel = self.start_child(children, _broker_holder, str(path))
            self.assertEqual({'holding': True}, self.receive(holder_channel))
            contender_channel.send('resume')
            waiting = self.receive(contender_channel)
            # Release and join the holder before asserting the defect, also on RED.
            if killed:
                holder.kill()
            else:
                holder_channel.send('release')
                self.assertEqual({'result': 2}, self.receive(holder_channel))
            holder.join(BOUND)
            self.assertFalse(holder.is_alive())
            if killed:
                self.assertNotEqual(0, holder.exitcode)
            else:
                self.assertEqual(0, holder.exitcode)
            outcome = self.receive(contender_channel) if waiting.get('contended') else waiting
            contender.join(BOUND)
            self.assertEqual(0, contender.exitcode)
            self.assertEqual({'contended': True, 'calls': []}, waiting)
            self.assertEqual({'result': 1 if killed else 2, 'calls': ['operation']}, outcome)
            self.assertEqual(b'', lock_path.read_bytes())
            self.assertTrue(os.path.samestat(before, lock_path.stat()))
            self.assertEqual(1 if killed else 2,
                             _broker(path)._transaction(lambda state: state['next_fence']))

    def test_broker_first_use_waits_for_normal_release(self):
        self.broker_race(killed=False)

    def test_broker_first_use_waits_for_killed_holder(self):
        self.broker_race(killed=True)

    def test_broker_empty_and_existing_lock_bytes_are_preserved(self):
        with tempfile.TemporaryDirectory(prefix='awf164-broker-') as temporary:
            broker = _broker(Path(temporary).resolve() / 'broker.json')
            for content in (b'', b'existing lock bytes'):
                with self.subTest(content=content):
                    broker.lock_path.write_bytes(content)
                    before = broker.lock_path.stat()
                    self.assertEqual(1, broker._transaction(lambda state: state['next_fence']))
                    self.assertEqual(content, broker.lock_path.read_bytes())
                    self.assertTrue(os.path.samestat(before, broker.lock_path.stat()))

    def test_first_use_contention_and_normal_exit(self):
        for kind in ('issue', 'claim', 'batch'):
            with self.subTest(kind=kind):
                self.race(killed=False, kind=kind)

    def test_first_use_contention_and_killed_winner(self):
        for kind in ('issue', 'claim', 'batch'):
            with self.subTest(kind=kind):
                self.race(killed=True, kind=kind)

    def test_lifecycle_contender_is_recoverable_after_normal_exit(self):
        self.race(killed=False, lifecycle=True)

    def test_lifecycle_contender_is_recoverable_after_killed_winner(self):
        self.race(killed=True, lifecycle=True)

    def test_empty_and_existing_lock_bytes_are_preserved(self):
        with tempfile.TemporaryDirectory(prefix='awf164-') as temporary:
            store = SimpleNamespace(path=Path(temporary) / 'controller.sqlite')
            for content in (b'', b'existing lock bytes'):
                for kind in ('issue', 'claim', 'batch'):
                    with self.subTest(content=content, kind=kind):
                        path = _lock_path(store.path, kind)
                        path.write_bytes(content)
                        before = path.stat()
                        with _ownership(store, kind) as owned:
                            self.assertTrue(owned)
                            self.assertEqual(len(content), path.stat().st_size)
                        self.assertEqual(content, path.read_bytes())
                        self.assertTrue(os.path.samestat(before, path.stat()))


if __name__ == '__main__':
    unittest.main()
