"""AWF-231: preserve release history without relaxing documentation budgets."""
import hashlib
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from release_hygiene import check_release, count_words, word_budget
from generate_prompts import render_prompts
from agentic import VERSION, ValidationError

ARCHIVE = 'CHANGELOG-ARCHIVE-2026-10-08.md'
ARCHIVE_PAYLOAD_MARKER = b'<!-- Archived release payload; preserve its leading separator. -->\n'
# Git blob identity of CHANGELOG.md on the approved comparison base 819990fe.
BASE_CHANGELOG_BLOB = 'df0ac8c35dc0f5f4289cf155207480740d88eacd'
BASE_ENTRIES = ('1.9.6', '1.9.5', '1.9.4', '1.9.3', '1.9.2', '1.9.1',
                '1.9.0', '1.8.9', '1.8.8', '1.8.7', '1.8.6', '1.8.5',
                '1.8.4', '1.8.3', '1.8.2', '1.8.1', '1.8.0', '1.7.0',
                'Earlier releases')


def entries(raw):
    headings = list(re.finditer(rb'^## ([^\n]+)\n', raw, re.M))
    payload_start = raw.find(ARCHIVE_PAYLOAD_MARKER)
    if payload_start >= 0:
        payload_start += len(ARCHIVE_PAYLOAD_MARKER)
    return [(match.group(1).decode('utf-8').split(' ', 1)[0]
             if not match.group(1).startswith(b'Earlier') else 'Earlier releases',
             raw[payload_start if index == 0 and payload_start >= 0 else match.start():headings[index + 1].start()
                 if index + 1 < len(headings) else len(raw)])
            for index, match in enumerate(headings)]


class ChangelogArchiveTests(unittest.TestCase):
    def test_every_original_entry_is_retained_once_byte_for_byte(self):
        archive = (ROOT / ARCHIVE).read_bytes()
        payload_start = archive.index(ARCHIVE_PAYLOAD_MARKER) + len(ARCHIVE_PAYLOAD_MARKER)
        self.assertTrue(archive[payload_start:].startswith(b'\n## '))
        documents = [ROOT / 'CHANGELOG.md', *sorted(ROOT.glob('CHANGELOG-ARCHIVE-*.md'))]
        retained = {}
        for document in documents:
            for version, raw in entries(document.read_bytes()):
                self.assertNotIn(version, retained, 'duplicate release entry: ' + version)
                retained[version] = raw
        self.assertTrue(set(BASE_ENTRIES).issubset(retained))
        original = b'# Change history\n\n' + b''.join(retained[name] for name in BASE_ENTRIES)
        blob = b'blob ' + str(len(original)).encode('ascii') + b'\0' + original
        self.assertEqual(BASE_CHANGELOG_BLOB, hashlib.sha1(blob).hexdigest())

    def test_current_and_previous_entries_have_release_entry_headroom(self):
        body = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        self.assertFalse(body.endswith('\n\n'))
        releases = [name for name, _ in entries(body.encode('utf-8'))]
        documents = [ROOT / 'CHANGELOG.md', *ROOT.glob('CHANGELOG-ARCHIVE-*.md')]
        versions = {name for document in documents for name, _ in entries(document.read_bytes())
                    if re.fullmatch(r'\d+\.\d+\.\d+', name)}
        latest = sorted(versions, key=lambda name: tuple(map(int, name.split('.'))), reverse=True)
        self.assertEqual(latest[:2], releases)
        self.assertEqual(VERSION, releases[0])
        cap, category = word_budget(Path('CHANGELOG.md'))
        self.assertEqual((800, 'documentation'), (cap, category))
        # Include the release heading in addition to about 150 words of notes.
        candidate = body + '\n## 1.9.7 (release date)\n\n' + 'note ' * 150
        self.assertLessEqual(count_words(candidate), cap)

    def test_archive_and_all_preserved_links_resolve(self):
        body = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        self.assertIn('](' + ARCHIVE + ')', body)
        self.assertTrue((ROOT / ARCHIVE).is_file())
        for document in (ROOT / 'CHANGELOG.md', ROOT / ARCHIVE):
            for target in re.findall(r'\[[^\]]+\]\(([^\s)]+)\)',
                                     document.read_text(encoding='utf-8')):
                self.assertTrue((document.parent / target).is_file(), target)

    def test_publisher_still_extracts_each_retained_release(self):
        from publish_release import changelog_notes, version_problems
        self.assertEqual([], version_problems(ROOT))
        for version, raw in entries((ROOT / 'CHANGELOG.md').read_bytes()):
            self.assertEqual(raw.decode('utf-8').strip(), changelog_notes(ROOT, version))


class ChangelogHygieneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='awf231-changelog-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copytree(ROOT / 'scripts/prompt_templates', self.root / 'scripts/prompt_templates')
        (self.root / '.agentic/prompts').mkdir(parents=True)
        (self.root / '.agentic/docs').mkdir()
        for name, body in render_prompts(self.root).items():
            (self.root / '.agentic/prompts' / name).write_text(body, encoding='utf-8')
        for name in ('AGENTS.md', 'README.md'):
            (self.root / name).write_text('# Current instructions\n', encoding='utf-8')

    def test_changelog_at_cap_passes_and_over_cap_fails(self):
        path = self.root / 'CHANGELOG.md'
        path.write_text('word ' * 800, encoding='utf-8')
        self.assertEqual('PASS', check_release(self.root)['status'])
        path.write_text('word ' * 801, encoding='utf-8')
        with self.assertRaisesRegex(ValidationError, r'CHANGELOG.md: documentation budget exceeded: 801 > 800'):
            check_release(self.root)

    def test_real_changelog_accepts_another_150_word_release_in_hygiene(self):
        body = (ROOT / 'CHANGELOG.md').read_text(encoding='utf-8')
        candidate = body + '\n## 1.9.7 (release date)\n\n' + 'note ' * 150
        (self.root / 'CHANGELOG.md').write_text(candidate, encoding='utf-8')
        result = check_release(self.root)
        budget = next(row for row in result['documentation_file_budgets']
                      if row['path'] == 'CHANGELOG.md')
        self.assertEqual((800, 'documentation'), (budget['limit'], budget['category']))
        self.assertEqual(count_words(candidate), budget['words'])

    def test_archive_keeps_history_version_treatment_and_documentation_cap(self):
        path = self.root / ARCHIVE
        path.write_text('AWF 1.2 historical release\n', encoding='utf-8')
        budget = next(row for row in check_release(self.root)['documentation_file_budgets']
                      if row['path'] == ARCHIVE)
        self.assertEqual((800, 'documentation'), (budget['limit'], budget['category']))
        path.write_text('word ' * 801, encoding='utf-8')
        with self.assertRaisesRegex(ValidationError, 'documentation budget exceeded: 801 > 800'):
            check_release(self.root)

    def test_archive_still_rejects_mojibake(self):
        (self.root / ARCHIVE).write_text('damaged \u00e2\u20ac\u201c text\n', encoding='utf-8')
        with self.assertRaisesRegex(ValidationError, 'suspected mojibake'):
            check_release(self.root)

    def test_archive_history_exception_is_exact_path_only(self):
        for relative in ('docs/' + ARCHIVE, 'CHANGELOG-ARCHIVE-2099-01-01.md'):
            with self.subTest(relative=relative):
                path = self.root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('AWF 1.2 historical release\n', encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, re.escape(relative) + ': stale operational'):
                    check_release(self.root)
                path.write_text('Historical record\n', encoding='utf-8')


if __name__ == '__main__':
    unittest.main()
