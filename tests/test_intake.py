"""tools/intake.py, the automatic intake of submissions, without GitHub.

    python3 -m unittest discover -s tests

GitHub is a fake that records every call; downloads are replaced by the bytes under test. The tests that run the
real validator use the Gunkata tools at the commit pinned in .github/workflows/submission.yml, as
tools/publish_site.sh keeps them under .tools/ (or GUNKATA_SHARE_TOOL), and real levels of this library as the
submissions; without those tools they are skipped.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import intake        # noqa: E402
import review        # noqa: E402
sys.path.pop(0)

REPOSITORY = 'owner/gunkata-levels'
ATTACHED = 'https://github.com/user-attachments/files/35583930/derezzed-grid-pursuit.gunkata-submission.zip'
WORKFLOWS = ROOT / '.github' / 'workflows'


def pinned_ref():
    found = re.search(r'^\s*GUNKATA_REF:\s*([0-9a-f]{40})', (WORKFLOWS / 'submission.yml').read_text(), re.M)
    return found.group(1) if found else None


def share_tool():
    ref = pinned_ref()
    for candidate in (os.environ.get('GUNKATA_SHARE_TOOL'), ref and ROOT / '.tools' / f'gunkata-{ref}' / 'tools' / 'share_level.py'):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


TOOL = share_tool()


def zip_bytes(entries):
    """A ZIP of (name or ZipInfo, bytes) pairs."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, body in entries:
            archive.writestr(name if isinstance(name, zipfile.ZipInfo) else zipfile.ZipInfo(name), body)
    return buffer.getvalue()


def folder_entries(folder, slug=None):
    folder = Path(folder)
    slug = slug or folder.name
    return [(f'{slug}/{path.relative_to(folder).as_posix()}', path.read_bytes())
            for path in sorted(folder.rglob('*')) if path.is_file()]


OWNER = {'login': 'owner', 'id': 4242, 'type': 'User'}
MAPPER = {'login': 'mapper1', 'id': 501, 'type': 'User'}


def event(body=ATTACHED, *, labels=('submission',), number=7, state='open', action='opened', comment=None,
          login='mike', user_type='User', label=None, author=MAPPER):
    issue = {'number': number, 'state': state, 'body': f'### Submission file\n\n[file]({body})\n' if body else '',
             'labels': [{'name': name} for name in labels], 'user': dict(author)}
    payload = {'action': action, 'issue': issue,
               'repository': {'full_name': REPOSITORY, 'owner': {'login': OWNER['login'], 'id': OWNER['id']}}}
    if comment is not None:
        payload['action'] = 'created' if action == 'opened' else action
        payload['comment'] = {'id': 99, 'body': comment, 'user': {'login': login, 'type': user_type}}
    if label:
        payload['label'] = {'name': label}
    return payload


class FakeGitHub:
    """Records calls; answers permission, comments and users from its state."""

    def __init__(self, permissions=None, comments=None):
        self.repository = REPOSITORY
        self.permissions = permissions or {'mike': 'admin'}
        self.comment_list = list(comments or [])
        self.labels = set()
        self.calls = []
        self.closed = None

    def permission(self, login):
        self.calls.append(('permission', login))
        return self.permissions.get(login, 'none')

    def comments(self, number):
        self.calls.append(('comments', number))
        return list(self.comment_list)

    def post_comment(self, number, body):
        self.calls.append(('post', number, body))
        self.comment_list.append({'id': len(self.comment_list) + 1000, 'body': body,
                                  'user': {'login': intake.BOT, 'type': 'Bot'}})

    def edit_comment(self, comment_id, body):
        self.calls.append(('edit', comment_id, body))
        for comment in self.comment_list:
            if comment['id'] == comment_id:
                comment['body'] = body

    def add_label(self, number, name):
        self.calls.append(('add_label', number, name))
        self.labels.add(name)

    def remove_label(self, number, name):
        self.calls.append(('remove_label', number, name))
        self.labels.discard(name)

    def close(self, number, reason):
        self.calls.append(('close', number, reason))
        self.closed = reason

    def user(self, login):
        self.calls.append(('user', login))
        return {'login': login, 'name': 'The Owner'}

    def writes(self):
        return [call for call in self.calls if call[0] not in ('permission', 'comments', 'user')]

    def posted(self):
        return [call[2] for call in self.calls if call[0] == 'post']


def intake_comment(sha, ok=True, login=intake.BOT, kind='Bot'):
    return {'id': 5, 'body': f'<!-- gunkata-intake sha256={sha} ok={int(ok)} -->\nchecked',
            'user': {'login': login, 'type': kind}}


# ---------------------------------------------------------------- the attachment and the download

class AttachmentTests(unittest.TestCase):
    def test_only_a_github_attachment_of_this_issue_is_taken(self):
        self.assertEqual(intake.find_attachment(f'see [it]({ATTACHED}).', REPOSITORY), ATTACHED)
        older = 'https://github.com/owner/gunkata-levels/files/99/my-level.gunkata-submission.zip'
        self.assertEqual(intake.find_attachment(older, REPOSITORY), older)
        # The same link twice is one attachment.
        self.assertEqual(intake.find_attachment(f'{ATTACHED} and again {ATTACHED}', REPOSITORY), ATTACHED)

    def test_other_hosts_and_shapes_are_refused_by_name(self):
        for body in ('https://evil.example/files/1/x.gunkata-submission.zip',
                     'http://github.com/user-attachments/files/1/x.gunkata-submission.zip',
                     'https://github.com.evil.example/user-attachments/files/1/x.gunkata-submission.zip',
                     'https://objects.githubusercontent.com/github-production-repository-file-5c1aeb/1/x.gunkata-submission.zip',
                     'https://github.com/someone-else/repo/files/99/x.gunkata-submission.zip',
                     'https://raw.githubusercontent.com/o/r/main/x.gunkata-submission.zip',
                     'https://github.com/user-attachments/files/1/../../x.gunkata-submission.zip'):
            with self.subTest(body=body):
                with self.assertRaises(intake.IntakeError) as caught:
                    intake.find_attachment(body, REPOSITORY)
                self.assertIn('not a file attached', str(caught.exception))

    def test_no_file_or_two_files(self):
        for body in ('', 'I forgot', 'https://github.com/user-attachments/files/12/level.zip'):
            with self.assertRaises(intake.IntakeError) as caught:
                intake.find_attachment(body, REPOSITORY)
            self.assertIn('no attached', str(caught.exception))
        with self.assertRaises(intake.IntakeError) as caught:
            intake.find_attachment(ATTACHED + ' ' + ATTACHED.replace('35583930', '7'), REPOSITORY)
        self.assertIn('2 different', str(caught.exception))

    def test_download_refuses_other_hosts_before_connecting(self):
        with mock.patch.object(intake, '_opener', side_effect=AssertionError('no connection')):
            for url in ('https://evil.example/x.gunkata-submission.zip', 'http://github.com/x',
                        'https://objects.githubusercontent.com/x', 'https://user@github.com/x',
                        'https://github.com:8443/x', 'file:///etc/passwd'):
                with self.subTest(url=url), self.assertRaises(intake.IntakeError):
                    intake.download(url)

    def test_redirects_go_only_to_githubs_file_store(self):
        handler = intake._GitHubOnlyRedirects()
        request = urllib.request.Request(ATTACHED)
        allowed = 'https://objects.githubusercontent.com/github-production-repository-file-5c1aeb/1/2?X-Amz=1'
        self.assertEqual(handler.redirect_request(request, None, 302, 'Found', {}, allowed).full_url, allowed)
        for target in ('https://evil.example/x', 'http://objects.githubusercontent.com/x',
                       'https://objects.githubusercontent.com.evil.example/x', 'file:///etc/passwd'):
            with self.subTest(target=target), self.assertRaises(intake.IntakeError):
                handler.redirect_request(request, None, 302, 'Found', {}, target)
        self.assertLessEqual(handler.max_redirections, 3)

    def test_download_is_capped_and_sends_no_token(self):
        seen = []

        class Response:
            def __init__(self, size, length=None, url='https://objects.githubusercontent.com/x'):
                self.size, self.url = size, url
                self.headers = {'Content-Length': str(length)} if length else {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def geturl(self):
                return self.url

            def read(self, limit):
                return b'x' * min(self.size, limit)

        class Opener:
            def __init__(self, response):
                self.response = response

            def open(self, request, timeout):
                seen.append(request)
                return self.response
        cap = intake.MAX_DOWNLOAD_BYTES
        with mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'secret-token'}):
            with mock.patch.object(intake, '_opener', lambda context=None: Opener(Response(10))):
                self.assertEqual(intake.download(ATTACHED), b'x' * 10)
            self.assertFalse(any('secret' in str(value) for value in seen[0].header_items()))
            for response, words in ((Response(cap + 1), 'larger than'), (Response(5, length=cap + 5), 'the limit is'),
                                    (Response(5, url='https://evil.example/x'), 'not GitHub')):
                with mock.patch.object(intake, '_opener', lambda context=None, r=response: Opener(r)):
                    with self.assertRaises(intake.IntakeError) as caught:
                        intake.download(ATTACHED)
                    self.assertIn(words, str(caught.exception))


class UnpackTests(unittest.TestCase):
    GOOD = [('a-level/manifest.json', b'{}'), ('a-level/level.gunkata.zip', b'PK'), ('a-level/cover.png', b'x'),
            ('a-level/preview-1.png', b'x')]

    def unpacked(self, entries):
        with tempfile.TemporaryDirectory() as scratch:
            slug, folder = intake.read_and_unpack(zip_bytes(entries), scratch)
            return slug, sorted(path.relative_to(folder).as_posix() for path in folder.rglob('*') if path.is_file())

    def refused(self, entries, raw=None):
        with tempfile.TemporaryDirectory() as scratch:
            with self.assertRaises(intake.IntakeError) as caught:
                intake.read_and_unpack(raw if raw is not None else zip_bytes(entries), scratch)
            self.assertEqual(list(Path(scratch).iterdir()), [], 'nothing was written')
            return str(caught.exception)

    def test_a_plain_level_is_unpacked(self):
        self.assertEqual(self.unpacked(self.GOOD), ('a-level', ['cover.png', 'level.gunkata.zip', 'manifest.json',
                                                                'preview-1.png']))

    def test_traversal_absolute_and_odd_names_are_refused(self):
        for name in ('../x', 'a-level/../../x', '/etc/passwd', 'a-level/notes.txt', 'a-level/run.sh',
                     'a-level/song.mp3', 'C:/x', 'a-level\\..\\x', 'a-level/.git/config', 'a-level/deeper/manifest.json'):
            with self.subTest(name=name):
                self.assertIn('Nothing was unpacked', self.refused(self.GOOD + [(name, b'x')]))

    def test_links_and_special_files_are_refused(self):
        for mode in (0o120777, 0o010644, 0o020644, 0o060644, 0o140644):        # link, pipe, devices, socket
            entry = zipfile.ZipInfo('a-level/cover.png')
            entry.external_attr = mode << 16
            with self.subTest(mode=oct(mode)):
                self.assertIn('cover\\.png', self.refused(None, zip_bytes(self.GOOD[:2] + [(entry, b'/etc/passwd')])))
        # A plain file with its permissions recorded (as zip and the app write them) is fine.
        entry = zipfile.ZipInfo('a-level/cover.png')
        entry.external_attr = 0o100644 << 16
        self.assertEqual(self.unpacked(self.GOOD[:2] + [(entry, b'x')])[0], 'a-level')

    def test_size_and_count_limits(self):
        self.assertIn('limits', self.refused(self.GOOD + [('a-level/preview-2.png', b'\0' * (review.MAX_UNPACKED_BYTES + 1))]))
        many = [(f'a-level/packs/me.pack/m{n}.mesh', b'x') for n in range(review.MAX_ENTRIES + 1)]
        self.assertIn('limits', self.refused(self.GOOD + many))
        self.assertIn('not a ZIP', self.refused(None, b'not a zip'))

    def test_a_hostile_name_is_escaped_in_the_message(self):
        message = self.refused(self.GOOD + [('a-level/@someone <b>[x](https://evil.example)', b'x')])
        self.assertNotIn('@someone', message)
        self.assertNotIn('<b>', message)
        self.assertNotIn('](https', message)


# ---------------------------------------------------------------- composing safely

class EscapeTests(unittest.TestCase):
    def test_text_is_inert_markdown(self):
        hostile = ('Hi @maintainer see #12 <img src=x onerror=alert(1)> [click](https://evil.example) **bold** '
                   '`code` | table | www.evil.example\n## heading\u202e\u200b ::set-output name=x::y')
        escaped = intake.text(hostile, 400)
        self.assertNotIn('\n', escaped)
        self.assertNotIn('@maintainer', escaped)
        self.assertNotIn('#12', escaped)
        self.assertNotRegex(escaped, r'(?<!\\)[<>\[\]*`|]')
        self.assertNotIn('](', escaped)
        self.assertNotIn('**', escaped)
        self.assertNotIn('https://', escaped)
        self.assertNotIn('www.', escaped)
        self.assertNotIn('\u202e', escaped)
        self.assertTrue(len(intake.text('x' * 500, 100)) <= 100)

    def test_backup_links_and_the_release_are_shown(self):
        manifest = {'title': 'T', 'song': {'title': 'S', 'artist': 'A'}, 'duration_seconds': 60,
                    'source': {'kind': 'link', 'url': 'https://example.org/a'},
                    'backup_sources': [{'kind': 'link', 'url': 'https://example.org/b'},
                                       {'kind': 'link', 'url': 'https://example.net/c', 'start_offset_hint': 2.5}, 'junk'],
                    'release': 'Album version'}
        lines = '\n'.join(intake.describe_level(manifest, None))
        self.assertIn('- Backup link 1: ` https://example.org/b `', lines)
        self.assertIn('- Backup link 2: ` https://example.net/c ` (the music starts 2.5 s in)', lines)
        self.assertNotIn('Backup link 3', lines)
        self.assertIn('- Release: Album version', lines)
        manifest.pop('backup_sources')
        manifest['release'] = 7
        lines = '\n'.join(intake.describe_level(manifest, None))
        self.assertNotIn('Backup', lines)
        self.assertNotIn('Release', lines)

    def test_code_spans_hold_any_text(self):
        self.assertEqual(intake.code('a`b``c'), '``` a`b``c ```')
        self.assertEqual(intake.code('line\none'), '` line one `')
        self.assertEqual(intake.code(''), '(empty)')

    def test_log_lines_cannot_be_workflow_commands(self):
        with mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            intake.say('::set-output name=x::y')
            intake.say('ok', '\n::add-mask::secret')
        for line in out.getvalue().splitlines():
            self.assertFalse(line.lstrip().startswith('::'), line)

    def test_outputs_take_only_plain_tokens(self):
        with tempfile.NamedTemporaryFile('r', suffix='.txt') as handle, \
                mock.patch.dict(os.environ, {'GITHUB_OUTPUT': handle.name}):
            intake.set_output('run', 'true')
            for value in ('a\nb=c', 'x y', '$(id)'):
                with self.assertRaises(ValueError):
                    intake.set_output('run', value)
            self.assertEqual(handle.read(), 'run=true\n')


class CommandTests(unittest.TestCase):
    def test_parse(self):
        cases = {'/accept 0123456789abcdef': ('accept', '0123456789abcdef'), '\n  /ACCEPT ABC  \nthanks': ('accept', 'ABC'),
                 '/reject The link is dead.\nAnd more.': ('reject', 'The link is dead.\nAnd more.'),
                 '/reject': ('reject', ''), '/recheck': ('recheck', ''), '/recheck now': None,
                 'please /accept abc': None, 'Looks good!': None, '': None, None: None, '/acceptable': None}
        for body, expected in cases.items():
            with self.subTest(body=body):
                self.assertEqual(intake.parse_command(body), expected)


# ---------------------------------------------------------------- the Submission workflow's gate and report

class GateTests(unittest.TestCase):
    def test_issue_events(self):
        self.assertTrue(intake.gate(event()))
        self.assertTrue(intake.gate(event(action='edited')))
        self.assertTrue(intake.gate(event(action='labeled', label='submission')))
        self.assertFalse(intake.gate(event(action='labeled', label='ready-to-play')))
        self.assertFalse(intake.gate(event(labels=())))
        self.assertFalse(intake.gate(event(state='closed')))
        pull = event()
        pull['issue']['pull_request'] = {'url': 'x'}
        self.assertFalse(intake.gate(pull))

    def test_only_the_maintainer_can_recheck(self):
        gh = FakeGitHub(permissions={'mike': 'write', 'stranger': 'read'})
        self.assertTrue(intake.gate(event(comment='/recheck'), gh))
        self.assertFalse(intake.gate(event(comment='/recheck', login='stranger'), gh))
        self.assertFalse(intake.gate(event(comment='/recheck', login='nobody'), gh))
        self.assertFalse(intake.gate(event(comment='/recheck', login='mike', user_type='Bot'), gh))
        self.assertFalse(intake.gate(event(comment='thanks!'), gh))
        self.assertEqual(gh.writes(), [])


class ReportTests(unittest.TestCase):
    SHA = 'a' * 64

    def result(self, ok=True, sha=SHA):
        return {'issue': 7, 'ok': ok, 'sha256': sha, 'label': intake.READY if ok else intake.NEEDS_FIXES,
                'comment': 'details\n'}

    def test_one_comment_edited_in_place_and_labels_swapped(self):
        gh = FakeGitHub()
        intake.report(self.result(ok=False), gh, 7)
        self.assertEqual(len(gh.posted()), 1)
        self.assertTrue(gh.posted()[0].startswith(f'<!-- gunkata-intake sha256={self.SHA} ok=0 -->'))
        self.assertEqual(gh.labels, {intake.NEEDS_FIXES})
        # A new file passes: the same comment is edited, the labels swap, and it says the file changed.
        intake.report(self.result(ok=True, sha='b' * 64), gh, 7)
        self.assertEqual(len(gh.posted()), 1)
        edits = [call for call in gh.calls if call[0] == 'edit']
        self.assertEqual(len(edits), 1)
        self.assertIn('A new file was attached', edits[0][2])
        self.assertEqual(gh.labels, {intake.READY})
        # Checked again with no change: the note goes, and after that the comment stays as it is.
        intake.report(self.result(ok=True, sha='b' * 64), gh, 7)
        intake.report(self.result(ok=True, sha='b' * 64), gh, 7)
        self.assertEqual(len([call for call in gh.calls if call[0] == 'edit']), 2)
        self.assertEqual(len(gh.posted()), 1)

    def test_a_copied_marker_by_someone_else_is_not_the_intake_comment(self):
        gh = FakeGitHub(comments=[intake_comment('c' * 64, login='mapper1', kind='User'),
                                  intake_comment('c' * 64, login='github-actions[bot]', kind='User')])
        intake.report(self.result(), gh, 7)
        self.assertEqual(len(gh.posted()), 1, 'a new comment, not an edit of theirs')
        self.assertNotIn('edit', [call[0] for call in gh.calls])

    def test_a_check_that_died_takes_ready_away_and_blames_nobody(self):
        gh = FakeGitHub()
        gh.labels.add(intake.READY)
        intake.report(None, gh, 7)
        self.assertEqual(gh.labels, set())
        self.assertIn('could not run', gh.posted()[0])

    def test_a_malformed_result_is_refused(self):
        for bad in ({'issue': 7, 'ok': True, 'sha256': 'x', 'label': intake.READY, 'comment': ''},
                    {'issue': 7, 'ok': True, 'sha256': self.SHA, 'label': 'merged', 'comment': ''},
                    {'issue': 7, 'ok': False, 'sha256': self.SHA, 'label': intake.READY, 'comment': ''}):
            with self.assertRaises(intake.IntakeError):
                intake.report(bad, FakeGitHub(), 7)
        with self.assertRaises(intake.IntakeError):
            intake.report(self.result(), FakeGitHub(), 8)


# ---------------------------------------------------------------- the Accept workflow's decision

class DecideTests(unittest.TestCase):
    SHA = hashlib.sha256(b'the checked file').hexdigest()

    def decide(self, comment, *, login='mike', labels=('submission', 'ready-to-play'), comments=None, **options):
        gh = FakeGitHub(permissions={'mike': 'admin', 'helper': 'write', 'reader': 'read'},
                        comments=[intake_comment(self.SHA)] if comments is None else comments)
        return intake.decide(event(comment=comment, login=login, labels=labels, **options), gh), gh

    def test_a_non_maintainer_command_does_nothing_and_says_nothing(self):
        for login in ('reader', 'stranger'):
            for body in (f'/accept {self.SHA[:16]}', '/reject spam'):
                (action, checked), gh = self.decide(body, login=login)
                self.assertEqual((action, checked), ('none', None))
                self.assertEqual(gh.writes(), [])
        (action, _), gh = self.decide(f'/accept {self.SHA[:16]}', user_type='Bot')
        self.assertEqual((action, gh.writes()), ('none', []))

    def test_the_maintainer_accepts_with_a_matching_prefix(self):
        for login in ('mike', 'helper'):
            (action, checked), gh = self.decide(f'/accept {self.SHA[:12].upper()}', login=login)
            self.assertEqual((action, checked), ('accept', self.SHA))
            self.assertEqual(gh.writes(), [])

    def test_refusals_are_explained_to_the_maintainer(self):
        cases = [(f'/accept {self.SHA[:11]}', {}, 'at least 12'),
                 ('/accept not-hex-at-all', {}, 'at least 12'),
                 (f'/accept {"0" * 16}', {}, 'is not the start'),
                 (f'/accept {self.SHA[:16]}', {'labels': ('submission', 'needs-fixes')}, 'not labelled'),
                 (f'/accept {self.SHA[:16]}', {'comments': []}, 'no passing automatic check'),
                 (f'/accept {self.SHA[:16]}', {'comments': [intake_comment(self.SHA, ok=False)]}, 'no passing'),
                 (f'/accept {self.SHA[:16]}', {'comments': [intake_comment(self.SHA, login='mike', kind='User')]},
                  'no passing'),
                 (f'/accept {self.SHA[:16]}', {'labels': ('ready-to-play',)}, 'not a level submission'),
                 ('/reject', {}, 'write the reason')]
        for body, options, words in cases:
            with self.subTest(body=body, options=options):
                (action, checked), gh = self.decide(body, **options)
                self.assertEqual((action, checked), ('replied', None))
                self.assertEqual(len(gh.posted()), 1)
                self.assertIn(words, gh.posted()[0])
                self.assertIsNone(gh.closed)

    def test_a_replacement_needs_the_explicit_form(self):
        labels = ('submission', 'needs-maintainer')
        (action, _), gh = self.decide(f'/accept {self.SHA[:16]}', labels=labels)
        self.assertEqual(action, 'replied')
        self.assertIn('replace', gh.posted()[0])
        (action, checked), gh = self.decide(f'/accept {self.SHA[:16]} replace', labels=labels)
        self.assertEqual((action, checked, gh.writes()), ('accept', self.SHA, []))
        (action, _), gh = self.decide(f'/accept {self.SHA[:16]} replace please', labels=labels)
        self.assertEqual(action, 'replied')

    def test_reject_comments_labels_and_closes_as_not_planned(self):
        (action, _), gh = self.decide('/reject The link is dead. cc @someone', labels=('submission', 'needs-fixes'))
        self.assertEqual(action, 'rejected')
        self.assertIn('The link is dead', gh.posted()[0])
        self.assertNotIn('@someone', gh.posted()[0])
        self.assertEqual((gh.labels, gh.closed), ({intake.REJECTED}, 'not_planned'))

    def test_pull_requests_and_other_comments_are_ignored(self):
        (action, _), gh = self.decide('Nice level!')
        self.assertEqual((action, gh.calls), ('none', []))
        pull = event(comment=f'/accept {self.SHA[:16]}')
        pull['issue']['pull_request'] = {'url': 'x'}
        gh = FakeGitHub()
        self.assertEqual(intake.decide(pull, gh), ('none', None))
        self.assertEqual(gh.calls, [])


# ---------------------------------------------------------------- with the real validator and real levels

@unittest.skipUnless(TOOL, 'needs the pinned Gunkata tools (.tools/, as tools/publish_site.sh fetches them) or GUNKATA_SHARE_TOOL')
class WithTheValidatorTests(unittest.TestCase):
    SLUG = 'derezzed-grid-pursuit'
    # The listed level's version, and a higher one for an update: read from this library, so the tests do not
    # depend on which version of the level is listed.
    LISTED = json.loads((ROOT / 'levels' / SLUG / 'manifest.json').read_text()).get('version') or '1.0.0'
    HIGHER = '.'.join(str(int(part) + (1 if index == 1 else 0)) if index < 2 else '0'
                      for index, part in enumerate(LISTED.split('.')))
    OTHER = 'genesis-hotel-after-hours'

    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix='gunkata-intake-test-'))
        self.addCleanup(shutil.rmtree, self.scratch, ignore_errors=True)
        self.submission = zip_bytes(folder_entries(ROOT / 'levels' / self.SLUG))

    def library(self, *slugs, git=False, submitters=None):
        """A library like this one holding ``slugs``, as a git clone with an origin when ``git``, with a submitter
        record when ``submitters`` ({slug: user}) is given."""
        root = self.scratch / 'library'
        levels = root / 'levels'
        levels.mkdir(parents=True)
        if submitters is not None:
            (root / intake.SUBMITTERS).write_text(json.dumps({'format': 1, 'levels': {
                slug: {'login': user['login'], 'id': user['id'], 'issue': 1, 'version': self.LISTED}
                for slug, user in submitters.items()}}))
        for slug in slugs:
            shutil.copytree(ROOT / 'levels' / slug, levels / slug)
        subprocess.run([sys.executable, str(TOOL), 'index', str(levels)], check=True, capture_output=True)
        if git:
            run = lambda *argv, cwd=root: subprocess.run(['git', '-c', 'user.name=T', '-c', 'user.email=t@example.org',
                                                          *argv], cwd=cwd, check=True, capture_output=True, text=True)
            origin = self.scratch / 'origin.git'
            subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], check=True)
            run('init', '-q', '-b', 'main')
            shutil.copytree(ROOT / 'tools', root / 'tools', ignore=shutil.ignore_patterns('__pycache__'))
            run('add', '-A')
            run('commit', '-q', '-m', 'start')
            run('remote', 'add', 'origin', str(origin))
            run('push', '-q', 'origin', 'main')
            self.origin = origin
        return root

    def with_manifest(self, change, extra=()):
        entries = []
        for name, body in folder_entries(ROOT / 'levels' / self.SLUG):
            if name.endswith('/manifest.json'):
                manifest = json.loads(body)
                change(manifest)
                body = (json.dumps(manifest, indent=1, ensure_ascii=False) + '\n').encode()
            entries.append((name, body))
        return zip_bytes(entries + list(extra))

    def check(self, data, library, author=MAPPER):
        urls = []
        result = intake.check(event(author=author), TOOL, library / 'levels', ref=pinned_ref() or '',
                              fetch=lambda url: urls.append(url) or data)
        self.assertEqual(urls, [ATTACHED])
        return intake.valid_result(result)

    def test_a_good_submission_is_ready_to_play(self):
        result = self.check(self.submission, self.library(self.OTHER))
        self.assertTrue(result['ok'], result['comment'])
        self.assertEqual((result['label'], result['sha256']), (intake.READY, hashlib.sha256(self.submission).hexdigest()))
        comment = result['comment']
        for words in ('ready to play', 'Derezzed', 'Daft Punk', '1:45 long', 'squats', 'leans', 'hand strikes',
                      'hidden obstacles', 'the enemy set Programs (from the mod kit)', 'Its own enemies: none',
                      'not included', '` preview-1.png ` 960\u00d7540', 'A new level', f"/accept {result['sha256'][:16]}",
                      result['sha256'], '` https://www.youtube.com/watch?v=m4lkg-vdsgY `'):
            self.assertIn(words, comment)

    def test_audio_is_refused(self):
        data = zip_bytes(folder_entries(ROOT / 'levels' / self.SLUG) + [(f'{self.SLUG}/audio.ogg', b'OggS' + b'\0' * 64)])
        result = self.check(data, self.library(self.OTHER))
        self.assertFalse(result['ok'])
        self.assertEqual(result['label'], intake.NEEDS_FIXES)
        self.assertIn('` undeclared_audio `', result['comment'])
        self.assertNotIn('/accept', result['comment'])

    def test_a_stock_level_and_a_missing_link_are_refused(self):
        def stock(manifest):
            manifest['source'] = None
            manifest['requires'] = []
            manifest['modkit'] = None
        result = self.check(self.with_manifest(stock), self.library(self.OTHER))
        self.assertFalse(result['ok'])
        for code in ('no_source', 'stock_level'):
            self.assertIn(f'` {code} `', result['comment'])

    def test_hostile_files_never_reach_the_validator(self):
        library = self.library(self.OTHER)
        traversal = zip_bytes(folder_entries(ROOT / 'levels' / self.SLUG) + [('../escaped.txt', b'x')])
        huge = zip_bytes(folder_entries(ROOT / 'levels' / self.SLUG)
                         + [(f'{self.SLUG}/preview-5.png', b'\0' * (review.MAX_UNPACKED_BYTES + 1))])
        link = zipfile.ZipInfo(f'{self.SLUG}/preview-4.png')
        link.external_attr = 0o120777 << 16
        symlink = zip_bytes(folder_entries(ROOT / 'levels' / self.SLUG) + [(link, b'/etc/passwd')])
        with mock.patch.object(intake, 'run_validate', side_effect=AssertionError('validated')):
            for data, words in ((traversal, 'Nothing was unpacked'), (huge, 'limits'), (symlink, 'preview\\-4\\.png')):
                result = self.check(data, library)
                self.assertFalse(result['ok'])
                self.assertIn(words, result['comment'])
        self.assertFalse((self.scratch / 'escaped.txt').exists())

    def test_a_download_refusal_is_reported(self):
        def too_big(url):
            raise intake.IntakeError('The attached file is larger than 33554432 bytes. It was not kept.')
        levels = self.library(self.OTHER) / 'levels'
        result = intake.check(event(), TOOL, levels, fetch=too_big)
        self.assertEqual((result['ok'], result['label']), (False, intake.NEEDS_FIXES))
        self.assertIn('larger than', result['comment'])
        result = intake.check(event('https://evil.example/files/1/x.gunkata-submission.zip'), TOOL,
                              levels, fetch=lambda url: self.fail('downloaded'))
        self.assertIn('not a file attached', result['comment'])

    def test_the_same_version_again_is_refused_and_a_higher_one_is_an_update(self):
        library = self.library(self.SLUG, self.OTHER)
        result = self.check(self.submission, library)
        self.assertFalse(result['ok'])
        self.assertIn('already listed', result['comment'])
        newer = self.with_manifest(lambda manifest: manifest.update(version=self.HIGHER))
        result = self.check(newer, library)
        self.assertTrue(result['ok'], result['comment'])
        self.assertIn('it would replace the listed level', result['comment'])
        # No submitter is recorded for the level, so it counts as the owner's: this update is someone else's.
        self.assertEqual(result['label'], intake.NEEDS_MAINTAINER)
        self.assertIn('**This would replace a level submitted by someone else** (owner, the repository owner', result['comment'])
        older = self.with_manifest(lambda manifest: manifest.update(version='0.9.0'))
        self.assertFalse(self.check(older, library)['ok'])

    # ---- accept

    def accept(self, root, data, checked, comment=None, author=MAPPER):
        prefix = checked[:16] if checked else 'x'
        payload = event(comment=comment or f'/accept {prefix}', labels=('submission', 'ready-to-play'), author=author)
        outcome = intake.accept_prepare(payload, TOOL, root, checked, today='2026-12-01', fetch=lambda url: data)
        gh = FakeGitHub()
        with mock.patch.dict(os.environ, {'GUNKATA_SITE_URL': ''}):
            status = intake.accept_publish(json.loads(json.dumps(outcome)), gh, root, owner='owner', owner_id='4242')
        return outcome, status, gh

    def git(self, root, *argv):
        return subprocess.run(['git', '-C', str(root), *argv], check=True, capture_output=True, text=True).stdout.strip()

    def test_accept_adds_commits_pushes_publishes_and_closes(self):
        root = self.library(self.OTHER, git=True)
        sha = hashlib.sha256(self.submission).hexdigest()
        outcome, status, gh = self.accept(root, self.submission, sha)
        self.assertTrue(outcome['ok'], outcome)
        self.assertEqual(status, 0)
        # main on the origin has the level, committed as the owner's no-reply address.
        self.assertEqual(self.git(self.origin, 'log', '-1', '--format=%an <%ae>|%cn <%ce>|%s', 'main'),
                         'The Owner <4242+owner@users.noreply.github.com>|The Owner <4242+owner@users.noreply.github.com>|'
                         'Add Derezzed - Grid Pursuit')
        self.assertIn(sha, self.git(self.origin, 'log', '-1', '--format=%b', 'main'))
        index = json.loads(self.git(self.origin, 'show', 'main:levels/index.json'))
        self.assertEqual([(level['slug'], level['added']) for level in index['levels']],
                         [(self.SLUG, '2026-12-01'), (self.OTHER, ROOT_ADDED[self.OTHER])])
        self.assertIn(self.SLUG, self.git(self.origin, 'show', 'main:levels/index.html'))
        # gh-pages is exactly levels/ of main.
        self.assertEqual(self.git(self.origin, 'rev-parse', 'gh-pages^{tree}'), self.git(self.origin, 'rev-parse', 'main:levels'))
        # The level files are the submission's, byte for byte, but for the date stamped in the manifest.
        for path in (ROOT / 'levels' / self.SLUG).iterdir():
            if path.name != 'manifest.json':
                self.assertEqual((root / 'levels' / self.SLUG / path.name).read_bytes(), path.read_bytes())
        # The whole library still passes.
        self.assertTrue(intake.run_validate(TOOL, [], all_in=root / 'levels')['ok'])
        comment = gh.posted()[-1]
        self.assertIn('https://owner.github.io/gunkata-levels/index.html#derezzed-grid-pursuit', comment)
        self.assertIn('![cover.png](https://owner.github.io/gunkata-levels/derezzed-grid-pursuit/cover.png)', comment)
        self.assertEqual(gh.closed, 'completed')
        # The submitter is recorded beside levels/, not in it, and committed with it.
        self.assertEqual(json.loads(self.git(self.origin, 'show', f'main:{intake.SUBMITTERS}')),
                         {'format': 1, 'levels': {self.SLUG: {'login': 'mapper1', 'id': 501, 'issue': 7, 'version': self.LISTED}}})
        self.assertNotIn(intake.SUBMITTERS, self.git(self.origin, 'ls-tree', '--name-only', 'gh-pages'))

    def test_accept_refuses_a_changed_file_and_a_wrong_prefix(self):
        root = self.library(self.OTHER, git=True)
        sha = hashlib.sha256(self.submission).hexdigest()
        other = hashlib.sha256(b'another file').hexdigest()
        before = self.git(self.origin, 'rev-parse', 'main')
        for checked, comment, words in ((other, None, 'is not the file the automatic check passed'),
                                        (sha, f'/accept {other[:16]}', 'prefix does not match')):
            outcome, status, gh = self.accept(root, self.submission, checked, comment)
            self.assertFalse(outcome['ok'])
            self.assertEqual(status, 1)
            self.assertIn(words, gh.posted()[0])
            self.assertIsNone(gh.closed)
            self.assertEqual(self.git(root, 'status', '--porcelain'), '', 'nothing left behind')
            self.assertEqual(self.git(self.origin, 'rev-parse', 'main'), before)
            self.assertNotIn('gh-pages', self.git(self.origin, 'branch', '--list'))

    def test_accept_refuses_the_same_version_and_takes_a_higher_one(self):
        root = self.library(self.SLUG, self.OTHER, git=True, submitters={self.SLUG: MAPPER})
        same = self.submission
        outcome, status, gh = self.accept(root, same, hashlib.sha256(same).hexdigest())
        self.assertFalse(outcome['ok'])
        self.assertIn('already listed', gh.posted()[0])
        newer = self.with_manifest(lambda manifest: manifest.update(version=self.HIGHER))
        outcome, status, gh = self.accept(root, newer, hashlib.sha256(newer).hexdigest())
        self.assertTrue(outcome['ok'], outcome)
        self.assertEqual((outcome['replaced'], outcome['previous_version'], outcome['version']), (True, self.LISTED, self.HIGHER))
        self.assertEqual(self.git(self.origin, 'log', '-1', '--format=%s', 'main'), f'Update Derezzed - Grid Pursuit to {self.HIGHER}')
        self.assertIn('replaces the earlier version', gh.posted()[-1])

    # ---- who may update a listed level

    def newer(self):
        return self.with_manifest(lambda manifest: manifest.update(version=self.HIGHER))

    def record(self, root):
        return json.loads(self.git(self.origin, 'show', f'main:{intake.SUBMITTERS}'))['levels'][self.SLUG]

    def test_an_update_by_the_same_submitter_is_ready_and_accepted_plainly(self):
        root = self.library(self.SLUG, self.OTHER, git=True, submitters={self.SLUG: MAPPER})
        data = self.newer()
        result = self.check(data, root)
        self.assertEqual(result['label'], intake.READY, result['comment'])
        self.assertIn('comes from the account that submitted the listed level (mapper1)', result['comment'])
        self.assertNotIn(' replace', result['comment'].split('```')[-2])
        outcome, status, gh = self.accept(root, data, result['sha256'])
        self.assertTrue(outcome['ok'], outcome)
        self.assertEqual(self.record(root), {'login': 'mapper1', 'id': 501, 'issue': 7, 'version': self.HIGHER})

    def test_an_update_by_someone_else_needs_the_replace_form(self):
        root = self.library(self.SLUG, self.OTHER, git=True, submitters={self.SLUG: MAPPER})
        data = self.newer()
        stranger = {'login': 'someone-else', 'id': 777, 'type': 'User'}
        result = self.check(data, root, author=stranger)
        self.assertTrue(result['ok'])
        self.assertEqual((result['label'], result['replace']), (intake.NEEDS_MAINTAINER, True))
        self.assertIn('**This would replace a level submitted by someone else** (mapper1)', result['comment'])
        self.assertIn(f"/accept {result['sha256'][:16]} replace", result['comment'])
        gh = FakeGitHub()
        intake.report(result, gh, 7)
        self.assertEqual(gh.labels, {intake.NEEDS_MAINTAINER})
        self.assertIn('ok=1 replace=1 -->', gh.posted()[0].splitlines()[0])
        before = self.git(self.origin, 'rev-parse', 'main')
        outcome, status, gh = self.accept(root, data, result['sha256'], author=stranger)
        self.assertFalse(outcome['ok'])
        self.assertIn('replace a level submitted by someone else', gh.posted()[0])
        self.assertEqual((self.git(self.origin, 'rev-parse', 'main'), self.git(root, 'status', '--porcelain')), (before, ''))
        outcome, status, gh = self.accept(root, data, result['sha256'], f"/accept {result['sha256'][:16]} replace",
                                          author=stranger)
        self.assertTrue(outcome['ok'], outcome)
        self.assertEqual(self.record(root), {'login': 'someone-else', 'id': 777, 'issue': 7, 'version': self.HIGHER})

    def test_a_level_without_a_record_counts_as_the_owners(self):
        root = self.library(self.SLUG, self.OTHER, git=True)
        data = self.newer()
        self.assertEqual(self.check(data, root, author=MAPPER)['label'], intake.NEEDS_MAINTAINER)
        result = self.check(data, root, author=OWNER)
        self.assertEqual(result['label'], intake.READY, result['comment'])
        self.assertIn('owner, the repository owner: no submitter is recorded', result['comment'])
        outcome, status, gh = self.accept(root, data, result['sha256'], author=OWNER)
        self.assertTrue(outcome['ok'], outcome)
        self.assertEqual(self.record(root)['id'], 4242)
        # A new level is recorded as its submitter's.
        self.assertTrue((root / intake.SUBMITTERS).is_file())
        self.assertTrue(intake.run_validate(TOOL, [], all_in=root / 'levels')['ok'], 'the record is outside levels/')

    def test_a_renamed_account_is_still_the_same_submitter(self):
        root = self.library(self.SLUG, self.OTHER, git=True,
                            submitters={self.SLUG: {'login': 'old-name', 'id': 501}})
        data = self.newer()
        renamed = {'login': 'new-name', 'id': 501, 'type': 'User'}
        result = self.check(data, root, author=renamed)
        self.assertEqual(result['label'], intake.READY, result['comment'])
        outcome, status, gh = self.accept(root, data, result['sha256'], author=renamed)
        self.assertTrue(outcome['ok'], outcome)
        self.assertEqual(self.record(root)['login'], 'new-name')
        # Same login, another id: not the same account.
        impostor = {'login': 'new-name', 'id': 999, 'type': 'User'}
        even_higher = '.'.join(str(int(part) + (2 if index == 1 else 0)) if index < 2 else '0' for index, part in enumerate(self.LISTED.split('.')))
        self.assertEqual(self.check(self.with_manifest(lambda manifest: manifest.update(version=even_higher)), root,
                                    author=impostor)['label'], intake.NEEDS_MAINTAINER)

    def test_accept_refuses_a_level_that_fails_validation(self):
        root = self.library(self.OTHER, git=True)
        data = self.with_manifest(lambda manifest: manifest.update(source=None))
        outcome, status, gh = self.accept(root, data, hashlib.sha256(data).hexdigest())
        self.assertFalse(outcome['ok'])
        self.assertIn('no_source', gh.posted()[0])
        self.assertEqual(self.git(root, 'status', '--porcelain'), '')

    def test_accept_prepare_will_not_touch_a_clone_with_changes(self):
        root = self.library(self.OTHER, git=True)
        (root / 'tools' / 'note.txt').write_text('mine')
        outcome = intake.accept_prepare(event(comment='/accept ' + 'a' * 16), TOOL, root, 'a' * 64,
                                        fetch=lambda url: self.fail('downloaded'))
        self.assertFalse(outcome['ok'])
        self.assertTrue((root / 'tools' / 'note.txt').is_file())


@unittest.skipUnless(TOOL, 'needs the pinned Gunkata tools')
class CommandLineTests(unittest.TestCase):
    """The commands the workflows run, end to end: check writes a base64 job output that report reads back."""

    def test_check_then_report_through_the_job_output(self):
        scratch = Path(tempfile.mkdtemp(prefix='gunkata-intake-cli-'))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        payload = event()
        payload['issue']['body'] += '\n@someone ::set-output name=result::forged\n'
        (scratch / 'event.json').write_text(json.dumps(payload))
        output = scratch / 'output.txt'
        data = zip_bytes(folder_entries(ROOT / 'levels' / 'derezzed-grid-pursuit'))
        environment = {'GITHUB_OUTPUT': str(output), 'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': REPOSITORY}
        levels = scratch / 'levels'
        levels.mkdir()
        with mock.patch.dict(os.environ, environment), mock.patch.object(intake, 'download', lambda url: data), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as out:
            status = intake.main(['check', '--event', str(scratch / 'event.json'), '--tool', str(TOOL),
                                  '--levels', str(levels), '--out', str(scratch / 'result.json')])
        self.assertEqual(status, 0)
        self.assertTrue(out.getvalue().startswith('::stop-commands::'))
        lines = output.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith('result='))
        gh = FakeGitHub()
        with mock.patch.dict(os.environ, {'RESULT_B64': lines[0][len('result='):]}), \
                mock.patch.object(intake, 'github_from_environment', lambda: gh), mock.patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(intake.main(['report', '--event', str(scratch / 'event.json')]), 0)
        self.assertEqual(gh.labels, {intake.READY})
        self.assertIn('/accept ' + hashlib.sha256(data).hexdigest()[:16], gh.posted()[0])
        # A missing outcome (the prepare step died) is reported to the maintainer, and nothing is pushed.
        gh = FakeGitHub()
        with mock.patch.object(intake, 'github_from_environment', lambda: gh), mock.patch('sys.stdout', new_callable=io.StringIO):
            status = intake.main(['accept-publish', '--event', str(scratch / 'event.json'),
                                  '--outcome', str(scratch / 'missing.json'), '--root', str(scratch)])
        self.assertEqual(status, 1)
        self.assertIn('Not accepted', gh.posted()[0])
        self.assertIsNone(gh.closed)


ROOT_ADDED = {slug: json.loads((ROOT / 'levels' / slug / 'manifest.json').read_text()).get('added')
              for slug in ('genesis-hotel-after-hours',)}


# ---------------------------------------------------------------- the workflow files

class WorkflowTests(unittest.TestCase):
    def setUp(self):
        try:
            import yaml
        except ImportError:
            self.skipTest('needs PyYAML to read the workflows')
        self.files = {path.name: (path.read_text(), yaml.safe_load(path.read_text())) for path in WORKFLOWS.glob('*.yml')}

    def runs(self, workflow):
        for name, job in workflow['jobs'].items():
            for step in job['steps']:
                yield name, job, step

    def test_no_stranger_text_in_a_script_and_actions_pinned(self):
        # levels.yml is the disabled publishing workflow (it uploads a Pages artifact); it is not part of the intake.
        for file, (raw, workflow) in self.files.items():
            if file == 'levels.yml':
                continue
            for name, job, step in self.runs(workflow):
                with self.subTest(file=file, job=name, step=step.get('name')):
                    self.assertNotIn('${{', step.get('run', ''))
                    if 'uses' in step:
                        self.assertRegex(step['uses'], r'^[\w.-]+/[\w.-]+@[0-9a-f]{40}$')
                        self.assertNotRegex(step['uses'], r'upload-artifact|download-artifact|cache')
            self.assertNotIn('github.event.issue.body', raw)
            self.assertNotIn('github.event.comment.body }}', raw.replace("startsWith(github.event.comment.body, '", ''))
            self.assertNotIn('pull_request_target', raw.replace('never pull_request_target', ''))

    def test_the_jobs_that_touch_a_submission_hold_no_usable_token(self):
        for file, job_name in (('submission.yml', 'check'),):
            workflow = self.files[file][1]
            self.assertEqual(workflow['permissions'], {})
            self.assertEqual(workflow['jobs'][job_name]['permissions'], {})
            self.assertFalse(any('github.token' in json.dumps(step) for step in workflow['jobs'][job_name]['steps']))
        accept = self.files['accept.yml'][1]
        self.assertEqual(accept['permissions'], {})
        steps = accept['jobs']['accept']['steps']
        prepare = next(step for step in steps if 'accept-prepare' in step.get('run', ''))
        publish = next(step for step in steps if 'accept-publish' in step.get('run', ''))
        self.assertNotIn('GITHUB_TOKEN', json.dumps(prepare))
        self.assertIn('GITHUB_TOKEN', json.dumps(publish))
        self.assertEqual(accept['jobs']['accept']['permissions'], {'contents': 'write', 'issues': 'write'})
        self.assertEqual(self.files['submission.yml'][1]['jobs']['report']['permissions'], {'issues': 'write'})

    def test_the_tools_are_pinned_alike_everywhere(self):
        refs = {file: re.findall(r'^\s*GUNKATA_REF:\s*(\S+)', raw, re.M) for file, (raw, _) in self.files.items()}
        values = {value for found in refs.values() for value in found}
        self.assertEqual(len(values), 1, refs)
        self.assertRegex(values.pop(), r'^[0-9a-f]{40}$')
        self.assertTrue(all(refs.get(name) for name in ('submission.yml', 'accept.yml', 'levels.yml')))


if __name__ == '__main__':
    unittest.main()
