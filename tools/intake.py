#!/usr/bin/env python3
"""The automatic intake of level submissions: what the Submission and Accept workflows run.

The workflows are thin wrappers. Every decision is made here, so it can be tested without GitHub
(tests/test_intake.py).

    intake.py gate            --event FILE                     Submission workflow: should this event be checked?
    intake.py check           --event FILE --tool SHARE --levels DIR [--ref REF] --out FILE
    intake.py report          --result FILE                    Submission workflow: the one comment, the labels
    intake.py decide          --event FILE                     Accept workflow: who asked for what; /reject is done here
    intake.py accept-prepare  --event FILE --tool SHARE --root DIR --checked SHA256 --out FILE
    intake.py accept-publish  --event FILE --outcome FILE --root DIR

Which steps hold a token, and which touch the submission, never overlap:

- ``gate``, ``report`` and ``decide`` call GitHub's API (GITHUB_TOKEN) and never download or open a submission.
- ``check`` and ``accept-prepare`` download and open the submission and run the pinned share tool on it. They
  get no token: they read the event from the file GitHub writes (GITHUB_EVENT_PATH) and hand their result on
  as a file or a job output.
- ``accept-publish`` holds the token, commits what ``accept-prepare`` staged, pushes, comments and closes. It
  reads no file of the submission and runs nothing from it.

Everything from an issue, a comment or a manifest is a stranger's text. It reaches this program only through
the event file, never through a shell line; it is printed only through ``say`` (no workflow commands), and goes
into a comment only through ``text`` and ``code`` below (no markdown, HTML, mentions, links or references).
"""
import argparse
import base64
import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review          # noqa: E402  the safe reader and unpacker of a submission file, shared with the maintainer's tool
sys.path.pop(0)

SUBMISSION_LABEL = review.LABEL                 # put on by the issue form
READY = 'ready-to-play'
NEEDS_FIXES = 'needs-fixes'
NEEDS_MAINTAINER = 'needs-maintainer'           # passes, but replaces a level someone else submitted
CHECK_LABELS = (READY, NEEDS_FIXES, NEEDS_MAINTAINER)
REJECTED = 'rejected'
LABELS = {
    READY: ('0e8a16', 'The attached level passes every automatic check; the maintainer plays it next.'),
    NEEDS_FIXES: ('d93f0b', 'The attached level does not pass the automatic checks yet.'),
    NEEDS_MAINTAINER: ('fbca04', 'Passes the checks, but would replace a level someone else submitted: '
                                 'only "/accept <prefix> replace" takes it.'),
    REJECTED: ('b60205', 'The maintainer turned the submission down; the reason is in the issue.'),
}
BOT = 'github-actions[bot]'                      # who the workflows comment as
MARKER = '<!-- gunkata-intake'
MARKER_LINE = review.INTAKE_MARKER                # the first line of the intake comment
MAINTAINER_PERMISSIONS = ('admin', 'write')      # "write" also stands for the maintain role in this field
MIN_PREFIX = 12
SHA256 = re.compile(r'[0-9a-f]{64}')
LEVEL_VERSION = re.compile(r'(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})')
DEFAULT_VERSION = '1.0.0'                        # what "pack" writes when no version is given

# Where an attachment may be downloaded from. The issue must link it as a GitHub attachment address; GitHub
# answers that with a redirect to its file store, and nothing else is followed.
ATTACHMENT_HOST = 'github.com'
DOWNLOAD_HOSTS = ('github.com', 'objects.githubusercontent.com')
MAX_REDIRECTS = 3
MAX_DOWNLOAD_BYTES = review.MAX_DOWNLOAD_BYTES  # GitHub itself takes ZIP attachments up to 25 MB
ANY_SUBMISSION_LINK = re.compile(r'https?://[^\s<>()\[\]"\'`]+?\.gunkata-submission\.zip', re.IGNORECASE)
NEW_ATTACHMENT = re.compile(r'https://github\.com/user-attachments/files/[0-9]{1,15}/[A-Za-z0-9._-]{1,200}'
                            r'\.gunkata-submission\.zip')
OLD_ATTACHMENT = re.compile(r'https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})/files/[0-9]{1,15}/'
                            r'[A-Za-z0-9._-]{1,200}\.gunkata-submission\.zip')
VALIDATE_SECONDS = 600
MAX_PROBLEMS_SHOWN = 40
MAX_COMMENT_CHARS = 60000                        # GitHub refuses comments over 65536


class IntakeError(Exception):
    """A reason, in plain words, that a submission or a command cannot go on."""


# ---------------------------------------------------------------- printing and composing safely

def clean(value, limit=200):
    """One line of plain text: control, format and line-separator characters become spaces, runs of space
    collapse, and the text is cut to ``limit`` characters."""
    text = '' if value is None else str(value)
    text = ''.join(' ' if unicodedata.category(character) in ('Cc', 'Cf', 'Zl', 'Zp', 'Cs', 'Co', 'Cn')
                   else character for character in text)
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + '\u2026'


MARKDOWN_PUNCTUATION = set('!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~')


def text(value, limit=200):
    """A stranger's text as inert markdown prose: every ASCII punctuation mark backslash-escaped (no emphasis,
    links, HTML, tables or headings), and a zero-width space after @ and # and inside :// and www. so GitHub
    makes no mention, issue reference or link of it."""
    plain = clean(value, limit)
    plain = re.sub(r'([@#])', '\\1\u200b', plain)
    plain = plain.replace('://', ':\u200b//')
    plain = re.sub(r'(?i)(www)\.', '\\1\u200b.', plain)
    return ''.join('\\' + character if character in MARKDOWN_PUNCTUATION else character for character in plain)


def code(value, limit=300):
    """A stranger's text as an inline code span, which GitHub renders literally: no link, mention or markup.
    The fence is one backtick longer than the longest run inside."""
    plain = clean(value, limit)
    if not plain:
        return '(empty)'
    fence = '`' * (max((len(run) for run in re.findall('`+', plain)), default=0) + 1)
    return f'{fence} {plain} {fence}'


def say(*parts):
    """Print to the job log. A line from a stranger cannot become a workflow command (``::set-output`` …)."""
    line = ' '.join(clean(part, 2000) for part in parts)
    print(line.replace('::', ': :') if line.lstrip().startswith('::') else line, flush=True)


def stop_workflow_commands():
    """Turn workflow commands off for the rest of this step's output (GitHub's stop-commands)."""
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        print(f'::stop-commands::{secrets.token_hex(16)}', flush=True)


def set_output(name, value):
    """A job output. Values are checked to be one plain token, so nothing can be smuggled into the file."""
    if not re.fullmatch(r'[a-z_]+', name) or not re.fullmatch(r'[A-Za-z0-9+/=_.-]*', value):
        raise ValueError(f'refusing to write output {name!r}')
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(f'{name}={value}\n')
    else:
        print(f'output {name}={value}')


# ---------------------------------------------------------------- the event and the attachment

def load_event(path):
    with open(path, encoding='utf-8') as handle:
        event = json.load(handle)
    if not isinstance(event, dict) or not isinstance(event.get('issue'), dict):
        raise IntakeError('The event has no issue.')
    return event


def label_names(issue):
    return {label.get('name') for label in issue.get('labels') or () if isinstance(label, dict)}


def find_attachment(body, repository):
    """The one submission file attached to an issue body: a GitHub attachment address, nothing else.

    ``repository`` is ``owner/name`` of this repository; an attachment in the older form
    ``github.com/<owner>/<name>/files/...`` must belong to it."""
    found = set()
    for match in ANY_SUBMISSION_LINK.finditer(body or ''):
        url = match.group(0)
        old = OLD_ATTACHMENT.fullmatch(url)
        if NEW_ATTACHMENT.fullmatch(url):
            found.add(url)
        elif old and f'{old.group(1)}/{old.group(2)}'.lower() == (repository or '').lower() \
                and old.group(1).lower() != 'user-attachments':
            found.add(url)
        else:
            raise IntakeError(f'The issue links a submission file at {code(url, 160)}, which is not a file attached '
                              'to this issue on GitHub. Attach the file itself: drag it into the Submission file box.')
    if not found:
        raise IntakeError(f'The issue has no attached {review.SUFFIX} file. Edit the issue and drag the file the '
                          'app made into the Submission file box; wait until a line ending in '
                          f'{review.SUFFIX}) appears.')
    if len(found) > 1:
        raise IntakeError(f'The issue has {len(found)} different submission files attached. Edit it so that only '
                          'the one to check is left.')
    return found.pop()


def _host_allowed(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == 'https' and (parts.hostname or '') in DOWNLOAD_HOSTS and not parts.username \
        and parts.port in (None, 443)


class _GitHubOnlyRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, request, fp, code_, message, headers, new_url):
        if not _host_allowed(new_url):
            raise IntakeError(f'The attachment address redirected to {code(urllib.parse.urlsplit(new_url).hostname, 80)}, '
                              'which is not GitHub\'s file store. It was not downloaded.')
        return super().redirect_request(request, fp, code_, message, headers, new_url)


CA_BUNDLES = review.CA_BUNDLES


def _opener(context=None):
    handlers = [_GitHubOnlyRedirects(), urllib.request.HTTPSHandler(context=context)]
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)


def download(url):
    """The attachment's bytes: https from github.com, redirects only to GitHub's own hosts, at most
    MAX_DOWNLOAD_BYTES. No token is sent. Replaced in the tests."""
    if not _host_allowed(url) or urllib.parse.urlsplit(url).hostname != ATTACHMENT_HOST:
        raise IntakeError('Only an address on github.com is downloaded.')
    request = urllib.request.Request(url, headers={'User-Agent': 'gunkata-intake'})

    def fetch(context=None):
        with _opener(context).open(request, timeout=60) as response:
            if not _host_allowed(response.geturl()):
                raise IntakeError('The download ended on a host that is not GitHub\'s.')
            declared = response.headers.get('Content-Length')
            if declared and declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                raise IntakeError(f'The attached file is {int(declared)} bytes; the limit is {MAX_DOWNLOAD_BYTES}.')
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise IntakeError(f'The attached file is larger than {MAX_DOWNLOAD_BYTES} bytes. It was not kept.')
        return data
    try:
        try:
            return fetch()
        except urllib.error.URLError as error:
            bundle = next((path for path in CA_BUNDLES if os.path.isfile(path)), None)
            if not isinstance(error.reason, ssl.SSLCertVerificationError) or not bundle:
                raise
            return fetch(ssl.create_default_context(cafile=bundle))
    except IntakeError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise IntakeError(f'The attached file could not be downloaded ({clean(type(error).__name__)}). '
                          'Edit the issue and attach it again.') from None


def read_and_unpack(data, scratch):
    """Unpack a submission with the maintainer's own safe reader: only the names a packed level has, no links, no
    special files, no path out of the folder, within the size and count limits. Returns (slug, folder)."""
    try:
        slug, files = review.read_submission(data)
    except review.ReviewError as error:          # its messages quote names from the file: escape them
        raise IntakeError(text(str(error), 600)) from None
    folder = Path(scratch) / slug
    folder.mkdir(parents=True)
    review.unpack(files, folder)
    return slug, folder


# ---------------------------------------------------------------- validation with the pinned tool

def run_validate(tool, folders, *, index=None, all_in=None):
    """``share_level.py validate --strict --json``, as the maintainer runs it. Returns the parsed report."""
    command = [sys.executable, str(tool), 'validate', '--strict', '--json']
    if index is not None:
        command += ['--index', str(index)]
    if all_in is not None:
        command += ['--all', str(all_in)]
    command += [str(folder) for folder in folders]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=VALIDATE_SECONDS,
                                stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise IntakeError('The validation took too long and was stopped.') from None
    try:
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or not isinstance(report.get('levels'), list):
            raise ValueError
    except ValueError:
        say('validate gave no report; exit status', result.returncode, 'stderr:', result.stderr[-800:])
        raise IntakeError('The validator gave no report (an error in the check itself).') from None
    return report


def problems_of(report):
    found = list(report.get('problems') or [])
    for level in report.get('levels') or []:
        found += level.get('problems') or []
    return [problem for problem in found if isinstance(problem, dict)]


# ---------------------------------------------------------------- the level, in plain words

CODE_WORDS = {
    'undeclared_audio': 'audio the level does not declare it may share',
    'audio_in_level': 'audio inside the level file', 'song_in_level': 'the song inside the level file',
    'sequence_data_in_level': "the game's enemy sequence definitions (game data)",
    'no_source': 'no link to the recording', 'bad_source': 'the link to the recording is not a plain https address',
    'stock_level': 'a stock-game level (it uses nothing the mod kit adds)',
    'pack_collision': 'an enemy pack name another level already uses',
    'bad_pack': 'an enemy pack the mod kit refuses', 'missing_pack': 'an enemy pack is missing',
    'pack_mismatch': 'an enemy pack is not the one the level was built with',
    'executable_in_level': 'a program inside the level', 'executable_in_pack': 'a program inside an enemy pack',
    'bad_audio_licence': 'included audio without a valid licence statement',
    'no_cover': 'no cover image', 'no_preview': 'no preview image', 'bad_png': 'an image that is not a usable PNG',
    'hash_mismatch': 'the level file does not match its manifest', 'unexpected_file': 'a file a packed level does not have',
    'inspect_failed': 'the level could not be read',
}

KIT_FEATURES = {'obstacleSet:Hidden': 'hidden obstacles inside themed shells',
                'materials:Paint': 'painted materials', 'materials:Flat': 'flat-colour materials'}


def clock(seconds):
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return '?'
    return f'{int(seconds // 60)}:{int(round(seconds % 60)):02d}'


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def version_of(manifest):
    value = manifest.get('version') if isinstance(manifest, dict) else None
    if value is None:
        return DEFAULT_VERSION
    if isinstance(value, str) and LEVEL_VERSION.fullmatch(value):
        return value
    return None


def version_key(value):
    return tuple(int(part) for part in value.split('.'))


def listed_level(levels, slug):
    """The manifest of the level already listed under ``slug``, or None."""
    path = Path(levels) / slug / 'manifest.json'
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        return {}
    return manifest if isinstance(manifest, dict) else {}


def version_rule(manifest, listed):
    """(problem or None, plain-words line) for a submission against the level listed under the same slug."""
    new = version_of(manifest)
    if listed is None:
        return None, 'A new level: no level with this slug is listed.'
    old = version_of(listed) or DEFAULT_VERSION
    title = text(listed.get('title'), 120)
    if new is None:
        return 'The level version is not three numbers like 1.1.0.', ''
    if version_key(new) <= version_key(old):
        return (f'A level with this slug is already listed ({title}, version {old}). An update must carry a higher '
                f'version than {old}: pack it again with --level-version (for example '
                f'{old.split(".")[0]}.{int(old.split(".")[1]) + 1}.0). If it is a different level, give it another title.',
                '')
    mapper = text(listed.get('mapper'), 80) or 'unknown'
    return None, (f'**An update: it would replace the listed level** {title} (version {old} by {mapper}) with '
                  f'version {new}.')


# Who submitted each listed level: SUBMITTERS at the root of the library repository, outside levels/ (a level
# folder may hold only what "pack" writes, and levels/ only its index files), so it is never published, never
# validated and never read by the apps. Written by the Accept workflow:
#   {"format": 1, "levels": {"<slug>": {"login": "...", "id": 123, "issue": 12, "version": "1.0.0"}}}
# A level without a record (those listed before the record existed) counts as the repository owner's.
SUBMITTERS = 'submitters.json'


def load_submitters(root):
    path = Path(root) / SUBMITTERS
    if not path.is_file():
        return {'format': 1, 'levels': {}}
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(record, dict) or not isinstance(record.get('levels'), dict):
            raise ValueError
    except ValueError:
        raise IntakeError(f'{SUBMITTERS} in the library cannot be read. The maintainer has to repair it.') from None
    return record


def account(user):
    """(login, numeric id) of a GitHub user object from an event, or (None, None)."""
    user = user if isinstance(user, dict) else {}
    login, number_ = user.get('login'), user.get('id')
    if not isinstance(number_, int) or isinstance(number_, bool) or not isinstance(login, str):
        return None, None
    return login, number_


def recorded_submitter(root, slug, owner):
    """(login, id, recorded?) of whoever submitted the listed level ``slug``: the record, or else the owner."""
    entry = load_submitters(root)['levels'].get(slug)
    if isinstance(entry, dict) and isinstance(entry.get('id'), int):
        return entry.get('login'), entry['id'], True
    return owner[0], owner[1], False


def owner_of(event):
    owner = (event.get('repository') or {}).get('owner') or {}
    login, number_ = account(owner)
    if number_ is None:
        login = os.environ.get('GITHUB_REPOSITORY_OWNER') or None
        raw = os.environ.get('GITHUB_REPOSITORY_OWNER_ID', '')
        number_ = int(raw) if raw.isdigit() else None
    return login, number_


def same_submitter(event, root, slug):
    """(same?, words) for an update of the listed level ``slug``: is the issue's author the account that submitted
    it? Accounts are compared by their numeric id, so a renamed account is still the same."""
    login, number_ = account(event['issue'].get('user'))
    held_login, held_id, recorded = recorded_submitter(root, slug, owner_of(event))
    who = text(held_login or 'unknown', 60) + ('' if recorded else ', the repository owner: no submitter is recorded')
    return number_ is not None and number_ == held_id, who


def record_submitter(root, slug, event, version):
    record = load_submitters(root)
    login, number_ = account(event['issue'].get('user'))
    if number_ is None:
        raise IntakeError('The issue has no author id, so the submitter cannot be recorded. Nothing was added.')
    record['format'] = 1
    record['levels'][slug] = {'login': login, 'id': number_, 'issue': int(event['issue']['number']), 'version': version}
    record['levels'] = dict(sorted(record['levels'].items()))
    (Path(root) / SUBMITTERS).write_text(json.dumps(record, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')


def png_size(data):
    if data[:8] == b'\x89PNG\r\n\x1a\n' and len(data) >= 24 and data[12:16] == b'IHDR':
        return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')
    return None


def describe_level(manifest, folder):
    """Bullet lines about a submitted level, from its manifest. The manifest may be anything: every value is
    checked for its type and passed through ``text`` or ``code``."""
    manifest = manifest if isinstance(manifest, dict) else {}
    song = manifest.get('song') if isinstance(manifest.get('song'), dict) else {}
    lines = []
    version = manifest.get('version') if isinstance(manifest.get('version'), str) else None
    lines.append(f"- Title: {text(manifest.get('title'), 120) or '(none)'}"
                 + (f' (version {text(version, 20)})' if version else '')
                 + (f", slug {code(manifest.get('slug'), 90)}" if manifest.get('slug') else ''))
    tempo = f", {manifest['tempo_bpm']:g} BPM" if number(manifest.get('tempo_bpm')) else ''
    lines.append(f"- Song: {text(song.get('artist'), 120) or '?'} \u2013 {text(song.get('title'), 120) or '?'}, "
                 f"{clock(manifest.get('duration_seconds'))} long{tempo}")
    lines.append(f"- Mapper: {text(manifest.get('mapper'), 120) or '?'}")
    source = manifest.get('source') if isinstance(manifest.get('source'), dict) else None
    if source:
        hint = source.get('start_offset_hint')
        lines.append(f"- Link to the recording: {code(source.get('url'), 300)}"
                     + (f' (the music starts {hint:g} s in)' if number(hint) and hint else ''))
    else:
        lines.append('- Link to the recording: none')
    backups = [entry for entry in manifest.get('backup_sources') or () if isinstance(entry, dict)] \
        if isinstance(manifest.get('backup_sources'), list) else []
    for number_, backup in enumerate(backups[:5], 1):
        hint = backup.get('start_offset_hint')
        lines.append(f"- Backup link {number_}: {code(backup.get('url'), 300)}"
                     + (f' (the music starts {hint:g} s in)' if number(hint) and hint else ''))
    if isinstance(manifest.get('release'), str) and manifest['release'].strip():
        lines.append(f"- Release: {text(manifest['release'], 200)}")
    tags = [tag for tag in manifest.get('tags') or () if isinstance(tag, str)] if isinstance(manifest.get('tags'), list) else []
    lines.append(f"- Tags: {', '.join(text(tag, 30) for tag in tags[:8]) or 'none'}")
    if manifest.get('description'):
        lines.append(f"- Description: {text(manifest.get('description'), 400)}")
    requires = [item for item in manifest.get('requires') or () if isinstance(item, str)] \
        if isinstance(manifest.get('requires'), list) else []
    packs = [entry for entry in manifest.get('packs') or () if isinstance(entry, dict)] \
        if isinstance(manifest.get('packs'), list) else []
    own_sets = {name for entry in packs if not entry.get('builtin') for name in entry.get('enemy_sets') or ()
                if isinstance(name, str)}
    features = []
    for item in requires[:20]:
        if item in KIT_FEATURES:
            features.append(KIT_FEATURES[item])
        elif item.startswith('enemySet:'):
            name = item.split(':', 1)[1]
            whose = 'its own enemy pack' if name in own_sets else 'the mod kit'
            features.append(f'the enemy set {text(name, 40)} (from {whose})')
        elif item.startswith('material:'):
            features.append(f"the prop material {text(item.split(':', 1)[1], 80)}")
        else:
            features.append(text(item, 80))
    lines.append('- Needs the Gunkata mod kit for: ' + ('; '.join(features) if features
                                                         else 'nothing (a stock-game level)'))
    workout = manifest.get('workout') if isinstance(manifest.get('workout'), dict) else {}
    if all(number(workout.get(key)) for key in ('squats_per_minute', 'leans_per_minute', 'strikes_per_minute')):
        lines.append(f"- Workout: about {workout['squats_per_minute']:g} squats, {workout['leans_per_minute']:g} leans "
                     f"and {workout['strikes_per_minute']:g} hand strikes a minute"
                     + (f" (intensity {workout['intensity']:g}; squats count double)" if number(workout.get('intensity'))
                        else ''))
    else:
        lines.append('- Workout: not measured')
    own = [entry for entry in packs if not entry.get('builtin')]
    kit = [entry for entry in packs if entry.get('builtin')]
    for entry in own[:4]:
        sets = ', '.join(text(name, 40) for name in entry.get('enemy_sets') or () if isinstance(name, str)) or 'none'
        size = f", {entry['triangles']:,} triangles" if number(entry.get('triangles')) else ''
        size += f", {entry['bytes'] / 1024:,.0f} KB" if number(entry.get('bytes')) else ''
        lines.append(f"- **Brings its own enemies**: pack {code(entry.get('id'), 80)} {text(entry.get('version'), 20)} "
                     f"{text(entry.get('name'), 80)} by {text(entry.get('author'), 80)} "
                     f"(licence {text(entry.get('license'), 40) or 'not named'}; enemy set {sets}{size})")
    if not own:
        lines.append('- Its own enemies: none' + (f" (uses the kit's {', '.join(text(entry.get('name') or entry.get('id'), 40) for entry in kit)})"
                                                  if kit else ''))
    audio = manifest.get('audio') if isinstance(manifest.get('audio'), dict) else {}
    if audio.get('included'):
        lines.append(f"- Audio: **included**, licence {text(audio.get('licence'), 40)}: "
                     f"\u201c{text(audio.get('licence_note'), 600)}\u201d (the maintainer has to believe this)")
    else:
        lines.append('- Audio: not included (players fetch the song from the link)')
    pictures = []
    for path in sorted(Path(folder).glob('*.png')) if folder else ():
        size = png_size(path.read_bytes()[:32])
        pictures.append(code(path.name, 80) + (f' {size[0]}\u00d7{size[1]}' if size else ''))
    lines.append('- Pictures in the file: ' + (', '.join(pictures) if pictures else 'none')
                 + '. They are shown here once the level is accepted and published; until then the maintainer '
                   'looks at them in the fetched copy.')
    return lines


# ---------------------------------------------------------------- check (no token)

def check(event, tool, levels, *, ref='', fetch=None, root=None):
    """Download, unpack and validate the submission an issue event names. Returns the result for ``report``:
    {'issue', 'ok', 'sha256', 'label', 'comment'}. Never raises for a problem with the submission."""
    fetch = fetch or download
    issue = event['issue']
    number_ = int(issue['number'])
    repository = (event.get('repository') or {}).get('full_name') or os.environ.get('GITHUB_REPOSITORY', '')
    root = Path(root) if root is not None else Path(levels).parent
    result = {'issue': number_, 'ok': False, 'sha256': None, 'label': NEEDS_FIXES, 'replace': False}
    facts, problems, notes = [], [], []
    with tempfile.TemporaryDirectory(prefix='gunkata-intake-') as scratch:
        try:
            url = find_attachment(issue.get('body'), repository)
            data = fetch(url)
            result['sha256'] = hashlib.sha256(data).hexdigest()
            facts.append(f"- File: {code(url.rsplit('/', 1)[-1], 220)}, {len(data):,} bytes")
            facts.append(f"- sha256: `{result['sha256']}`")
            slug, folder = read_and_unpack(data, scratch)
            report = run_validate(tool, [folder], index=levels)
            for problem in problems_of(report)[:MAX_PROBLEMS_SHOWN]:
                problem_code = clean(problem.get('code'), 40)
                words = CODE_WORDS.get(problem_code)
                problems.append(f"- {text(words) + ' ' if words else ''}({code(problem_code, 40)}): "
                                f"{text(problem.get('message'), 700)}")
            extra = len(problems_of(report)) - MAX_PROBLEMS_SHOWN
            if extra > 0:
                problems.append(f'- \u2026 and {extra} more.')
            try:
                manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
            except ValueError:
                manifest = {}
            listed = listed_level(levels, slug)
            problem, line = version_rule(manifest, listed)
            if problem:
                problems.append(f'- the level version ({code("version")}): {problem}')
            elif line:
                notes.append(f'- {line}')
            if listed is not None and not problem:
                same, who = same_submitter(event, root, slug)
                if same:
                    notes.append(f'- The update comes from the account that submitted the listed level ({who}).')
                else:
                    result['replace'] = True
                    notes.append(f'- **This would replace a level submitted by someone else** ({who}). It is accepted '
                                 'only if the maintainer decides so, with `/accept <prefix> replace`. If it is a '
                                 'different level, give it another title.')
            facts += describe_level(manifest, folder)
            result['ok'] = bool(report.get('ok')) and not problems
        except IntakeError as error:
            problems.append(f'- {error}')
        except Exception as error:      # a fault in the check itself: say so, do not blame the submitter
            say('the check failed:', type(error).__name__, error)
            result['label'] = None
            problems.append('- The check itself failed. The maintainer will look at it by hand.')
    if result['ok']:
        result['label'] = NEEDS_MAINTAINER if result['replace'] else READY
    result['comment'] = compose(result, facts, problems, notes, ref)
    return result


def compose(result, facts, problems, notes, ref):
    ok = result['ok']
    heading = 'ready to play' if result['label'] == READY else 'passes, needs the maintainer\'s decision' \
        if result['label'] == NEEDS_MAINTAINER else 'needs fixes' if result['label'] else 'could not run'
    lines = ['### Automatic check: ' + heading, '']
    tool = f"`share_level.py validate --strict` (Gunkata `{ref[:12]}`)" if re.fullmatch(r'[0-9a-f]{40}', ref or '') \
        else '`share_level.py validate --strict`'
    if ok:
        lines.append(f'The attached file passes every automatic check: {tool}, against the library as it stands. '
                     'The maintainer plays it on a headset next. Nothing more is needed from you unless they ask.')
    elif result['label']:
        lines.append(f'The attached file does not pass the automatic checks ({tool}) yet. Fix what is listed '
                     'below, make the file again, and edit this issue: remove the old file\'s line from the '
                     'Submission file box and attach the new file. The check runs again by itself.')
    else:
        lines.append('The submission could not be checked.')
    if problems:
        lines += ['', '**What to fix**' if result['label'] else '**What happened**', ''] + problems
    if notes:
        lines += [''] + notes
    if facts:
        lines += ['', '**The submission**', ''] + facts
    if ok:
        lines += ['', '**For the maintainer**: after a good playtest, comment', '', '```',
                  f"/accept {result['sha256'][:16]}" + (' replace' if result.get('replace') else ''), '```',
                  '', 'or `/reject` followed by the reason. Only the maintainer\'s comments do anything.']
    comment = '\n'.join(lines) + '\n'
    return comment if len(comment) <= MAX_COMMENT_CHARS else comment[:MAX_COMMENT_CHARS] + '\n\u2026 (cut)\n'


# ---------------------------------------------------------------- GitHub (token holders only)

class GitHub:
    """The few REST calls the workflows make, with the workflow's own token."""

    def __init__(self, repository, token, api=None):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository or ''):
            raise IntakeError('GITHUB_REPOSITORY is not owner/name.')
        self.repository, self.token = repository, token
        self.api = (api or 'https://api.github.com').rstrip('/')

    def request(self, method, path, body=None, *, missing_ok=False):
        data = None if body is None else json.dumps(body).encode('utf-8')
        request = urllib.request.Request(self.api + path, data=data, method=method, headers={
            'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'gunkata-intake', 'Authorization': f'Bearer {self.token}',
            **({'Content-Type': 'application/json'} if data is not None else {})})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                answer = response.read()
        except urllib.error.HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise IntakeError(f'GitHub answered {error.code} to {method} {path}.') from None
        except (urllib.error.URLError, OSError) as error:
            raise IntakeError(f'GitHub could not be reached ({type(error).__name__}) for {method} {path}.') from None
        return json.loads(answer) if answer.strip() else {}

    def repo(self, path):
        return f'/repos/{self.repository}{path}'

    def permission(self, login):
        answer = self.request('GET', self.repo(f'/collaborators/{urllib.parse.quote(login, safe="")}/permission'),
                              missing_ok=True)
        return (answer or {}).get('permission') or 'none'

    def comments(self, number_):
        found, page = [], 1
        while True:
            batch = self.request('GET', self.repo(f'/issues/{int(number_)}/comments?per_page=100&page={page}'))
            found += batch
            if len(batch) < 100 or page >= 30:
                return found
            page += 1

    def post_comment(self, number_, body):
        return self.request('POST', self.repo(f'/issues/{int(number_)}/comments'), {'body': body})

    def edit_comment(self, comment_id, body):
        return self.request('PATCH', self.repo(f'/issues/comments/{int(comment_id)}'), {'body': body})

    def ensure_label(self, name):
        if self.request('GET', self.repo(f'/labels/{urllib.parse.quote(name)}'), missing_ok=True) is None:
            color, description = LABELS[name]
            self.request('POST', self.repo('/labels'), {'name': name, 'color': color, 'description': description})

    def add_label(self, number_, name):
        self.ensure_label(name)
        self.request('POST', self.repo(f'/issues/{int(number_)}/labels'), {'labels': [name]})

    def remove_label(self, number_, name):
        self.request('DELETE', self.repo(f'/issues/{int(number_)}/labels/{urllib.parse.quote(name)}'), missing_ok=True)

    def close(self, number_, reason):
        self.request('PATCH', self.repo(f'/issues/{int(number_)}'), {'state': 'closed', 'state_reason': reason})

    def user(self, login):
        return self.request('GET', f'/users/{urllib.parse.quote(login, safe="")}', missing_ok=True) or {}


def github_from_environment():
    return GitHub(os.environ.get('GITHUB_REPOSITORY', ''), os.environ.get('GITHUB_TOKEN', ''),
                  os.environ.get('GITHUB_API_URL'))


def intake_comments(comments):
    """The intake comments the workflow itself wrote, oldest first: written by the bot and starting with the marker.
    A comment by anyone else that copies the marker is ignored."""
    return [comment for comment in comments
            if (comment.get('user') or {}).get('login') == BOT and (comment.get('user') or {}).get('type') == 'Bot'
            and MARKER_LINE.match(comment.get('body') or '')]


def checked_attachment(comments):
    """(sha256 or None, ok) from the newest intake comment, or (None, False) when there is none."""
    found = intake_comments(comments)
    if not found:
        return None, False
    match = MARKER_LINE.match(found[-1]['body'])
    return (None if match.group(1) == 'none' else match.group(1)), match.group(2) == '1'


def is_maintainer(gh, user):
    """Whether a comment's author may give commands: asked of GitHub, never decided by name."""
    if not isinstance(user, dict) or user.get('type') != 'User' or not isinstance(user.get('login'), str):
        return False
    return gh.permission(user['login']) in MAINTAINER_PERMISSIONS


def accept_arguments(rest):
    """(prefix, replace?) of '/accept <prefix> [replace]', or None."""
    words = rest.split()
    if len(words) == 1 or (len(words) == 2 and words[1].lower() == 'replace'):
        return words[0].lower(), len(words) == 2
    return None


def parse_command(body):
    """('accept', prefix) / ('reject', reason) / ('recheck', '') / None, from the first line of a comment."""
    lines = (body or '').replace('\r\n', '\n').split('\n')
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return None
    first = lines[0].strip()
    match = re.fullmatch(r'/(accept|reject|recheck)(?:\s+(.*))?', first, re.IGNORECASE)
    if not match:
        return None
    word, rest = match.group(1).lower(), (match.group(2) or '').strip()
    if word == 'reject':
        return 'reject', '\n'.join([rest] + lines[1:]).strip()
    if word == 'recheck':
        return ('recheck', '') if not rest else None
    return 'accept', rest


# ---------------------------------------------------------------- the Submission workflow

def gate(event, gh=None):
    """Whether this event should start a check. For a comment, only the maintainer's ``/recheck`` does."""
    issue = event['issue']
    if issue.get('pull_request') or issue.get('state') != 'open' or SUBMISSION_LABEL not in label_names(issue):
        return False
    if 'comment' in event:
        if event.get('action') != 'created' or parse_command(event['comment'].get('body')) != ('recheck', ''):
            return False
        return gh is not None and is_maintainer(gh, event['comment'].get('user'))
    if event.get('action') == 'labeled':
        return (event.get('label') or {}).get('name') == SUBMISSION_LABEL
    return event.get('action') in ('opened', 'edited', 'reopened')


def valid_result(result):
    if not isinstance(result, dict) or not isinstance(result.get('issue'), int) or not isinstance(result.get('comment'), str):
        raise IntakeError('The check left no usable result.')
    if result.get('sha256') is not None and not SHA256.fullmatch(result['sha256']):
        raise IntakeError('The check\'s result has a malformed sha256.')
    if result.get('label') not in (*CHECK_LABELS, None):
        raise IntakeError('The check\'s result has an unknown label.')
    if result.get('ok') is not (result.get('label') in (READY, NEEDS_MAINTAINER)) \
            or (result.get('label') == NEEDS_MAINTAINER) is not bool(result.get('replace')):
        raise IntakeError('The check\'s result contradicts itself.')
    return result


def report(result, gh, number_):
    """Post the result as the issue's one intake comment (edited in place) and set the labels. ``result`` None means
    the check did not finish: say so and take ``ready-to-play`` away."""
    if result is None:
        result = {'issue': number_, 'ok': False, 'sha256': None, 'label': None,
                  'comment': '### Automatic check: could not run\n\nThe check did not finish. The maintainer will look '
                             'at it, or comment `/recheck` to run it again.\n'}
    result = valid_result(result)
    if result['issue'] != number_:
        raise IntakeError('The result is for another issue.')
    comments = gh.comments(number_)
    previous = intake_comments(comments)
    old_sha, _ = checked_attachment(comments)
    head = (f"{MARKER} sha256={result['sha256'] or 'none'} ok={int(result['ok'])}"
            + (' replace=1' if result.get('replace') else '') + ' -->\n')
    changed = ''
    if old_sha and result['sha256'] and old_sha != result['sha256']:
        changed = (f'_A new file was attached since the last check (that one was `{old_sha[:16]}\u2026`). '
                   'Any earlier result no longer counts._\n\n')
    body = head + changed + result['comment']
    if previous:
        if previous[-1].get('body') != body:
            gh.edit_comment(previous[-1]['id'], body)
    else:
        gh.post_comment(number_, body)
    if result['label']:
        gh.add_label(number_, result['label'])
    for name in CHECK_LABELS:
        if name != result['label']:
            gh.remove_label(number_, name)
    return body


# ---------------------------------------------------------------- the Accept workflow

def decide(event, gh):
    """Read a comment and do what it asks, if the maintainer wrote it. Returns (action, checked sha256):
    action is 'none' (anyone else, or no command: nothing is said), 'replied' (a refusal was posted),
    'rejected', or 'accept' (the next job adds the level)."""
    issue, comment = event['issue'], event.get('comment') or {}
    command = parse_command(comment.get('body'))
    if issue.get('pull_request') or event.get('action') != 'created' or command is None or command[0] == 'recheck':
        return 'none', None
    if not is_maintainer(gh, comment.get('user')):
        say('A command from someone without write access: ignored.')
        return 'none', None
    number_ = int(issue['number'])
    labels = label_names(issue)

    def reply(message):
        gh.post_comment(number_, message)
        return 'replied', None
    if SUBMISSION_LABEL not in labels:
        return reply(f'This issue is not a level submission (it has no `{SUBMISSION_LABEL}` label), so nothing was done.')
    if issue.get('state') != 'open':
        return reply('This submission is closed, so nothing was done. Reopen it first.')
    if command[0] == 'reject':
        reason = command[1]
        if not reason:
            return reply('Nothing was done: write the reason after `/reject`, so the submitter knows what to change.')
        gh.post_comment(number_, 'Not accepted this time:\n\n> ' + text(reason, 1500) + '\n\nYou are welcome to fix '
                        'it and submit again in a new issue. CONTRIBUTING.md lists what a level needs.')
        gh.add_label(number_, REJECTED)
        for name in CHECK_LABELS:
            gh.remove_label(number_, name)
        gh.close(number_, 'not_planned')
        return 'rejected', None
    arguments = accept_arguments(command[1])
    prefix, replace = arguments if arguments else ('', False)
    if not re.fullmatch(r'[0-9a-f]{%d,64}' % MIN_PREFIX, prefix):
        return reply(f'Nothing was done: `/accept` needs the start of the attachment\'s sha256, at least {MIN_PREFIX} '
                     'hexadecimal characters, as the automatic check\'s comment and `review.py fetch` print it.')
    if READY not in labels and NEEDS_MAINTAINER not in labels:
        return reply(f'Nothing was done: the issue is not labelled `{READY}` or `{NEEDS_MAINTAINER}`. The automatic '
                     'check has not passed the attached file (or a new file is being checked). Comment `/recheck` to '
                     'run it again.')
    if NEEDS_MAINTAINER in labels and not replace:
        return reply('Nothing was done: this submission would replace a level submitted by someone else. If that is '
                     'what you want, comment `/accept <prefix> replace`.')
    checked, ok = checked_attachment(gh.comments(number_))
    if not checked or not ok:
        return reply('Nothing was done: there is no passing automatic check of the attached file. Comment '
                     '`/recheck` to run it again.')
    if not checked.startswith(prefix):
        return reply(f'Nothing was done: `{prefix}` is not the start of the checked attachment\'s sha256 '
                     f'(`{checked[:16]}\u2026`). The file you played is not the one attached now: fetch it again '
                     '(`python3 tools/review.py fetch N`), play it, and accept with the new line.')
    return 'accept', checked


def git(root, *arguments, env=None, check=True):
    result = subprocess.run(['git', '-C', str(root), *arguments], capture_output=True, text=True,
                            env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL)
    if check and result.returncode:
        raise IntakeError(f"git {arguments[0]} failed: {code(result.stderr, 400)}")
    return result.stdout.strip()


def accept_prepare(event, tool, root, checked, *, today=None, fetch=None):
    """Everything up to the commit, with no token: download the attachment again, check its sha256 against the
    checked one and the maintainer's prefix, validate it strictly, apply the version rule, put it under levels/,
    rebuild the index with the pinned tool, validate the whole library and stage the change.
    Returns the outcome for ``accept_publish``; a refusal is an outcome with ``ok`` false and a ``message``."""
    fetch = fetch or download
    issue, comment = event['issue'], event.get('comment') or {}
    number_ = int(issue['number'])
    root, levels = Path(root), Path(root) / 'levels'
    repository = (event.get('repository') or {}).get('full_name') or os.environ.get('GITHUB_REPOSITORY', '')
    outcome = {'issue': number_, 'ok': False}
    if git(root, 'status', '--porcelain', check=False) or not (root / '.git').exists():
        # It resets the clone when it refuses, so it only runs on a clean checkout (the workflow's own).
        outcome['message'] = 'The accept step needs a clean checkout of the library. Nothing was added.'
        return outcome
    try:
        command = parse_command(comment.get('body'))
        if not command or command[0] != 'accept' or not SHA256.fullmatch(checked or ''):
            raise IntakeError('The command or the checked sha256 is missing.')
        arguments = accept_arguments(command[1])
        if not arguments:
            raise IntakeError('The command is not `/accept <prefix>` or `/accept <prefix> replace`.')
        prefix, replace = arguments
        if len(prefix) < MIN_PREFIX or not checked.startswith(prefix):
            raise IntakeError('The sha256 prefix does not match the checked attachment.')
        url = find_attachment(issue.get('body'), repository)
        data = fetch(url)
        sha = hashlib.sha256(data).hexdigest()
        outcome['sha256'] = sha
        if sha != checked:
            raise IntakeError(f'The attachment downloaded now (`{sha[:16]}\u2026`) is not the file the automatic check '
                              f'passed (`{checked[:16]}\u2026`): it changed. Nothing was added. Comment `/recheck`, '
                              'play the new file, and accept with its line.')
        with tempfile.TemporaryDirectory(prefix='gunkata-accept-') as scratch:
            slug, folder = read_and_unpack(data, scratch)
            report_ = run_validate(tool, [folder], index=levels)
            if not report_.get('ok'):
                raise IntakeError('It no longer passes `validate --strict` against the library: '
                                  + '; '.join(code(p.get('code'), 40) for p in problems_of(report_)[:10])
                                  + '. Nothing was added.')
            manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
            listed = listed_level(levels, slug)
            problem, _ = version_rule(manifest, listed)
            if problem:
                raise IntakeError(problem + ' Nothing was added.')
            if listed is not None:
                same, who = same_submitter(event, root, slug)
                if not same and not replace:
                    raise IntakeError(f'This update would replace a level submitted by someone else ({who}). Nothing '
                                      'was added. To take it anyway, comment `/accept <prefix> replace`.')
            target = levels / slug
            if target.exists():
                if not (target / 'manifest.json').is_file() or target.is_symlink():
                    raise IntakeError(f'levels/{slug} exists and is not a level folder. Nothing was added.')
                shutil.rmtree(target)
            levels.mkdir(exist_ok=True)
            shutil.copytree(folder, target)
        manifest['added'] = today or datetime.date.today().isoformat()
        (target / 'manifest.json').write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
        built = subprocess.run([sys.executable, str(tool), 'index', str(levels)], capture_output=True, text=True,
                               timeout=VALIDATE_SECONDS, stdin=subprocess.DEVNULL)
        if built.returncode:
            raise IntakeError('The index could not be rebuilt. Nothing was added.')
        whole = run_validate(tool, [], all_in=levels)
        if not whole.get('ok'):
            raise IntakeError('With it the library would not pass `validate --strict --all`: '
                              + '; '.join(code(p.get('code'), 40) for p in problems_of(whole)[:10])
                              + '. Nothing was added.')
        record_submitter(root, slug, event, version_of(manifest))
        git(root, 'add', '-A', '--', 'levels', SUBMITTERS)
        outcome.update(ok=True, slug=slug, title=clean(manifest.get('title'), 120),
                       version=version_of(manifest), replaced=listed is not None,
                       previous_version=(version_of(listed) or DEFAULT_VERSION) if listed is not None else None,
                       images=['cover.png'] + [name for name in (manifest.get('files') or {}).get('previews') or []
                                               if isinstance(name, str) and re.fullmatch(r'preview-[1-9][0-9]?\.png', name)][:6])
    except IntakeError as error:
        outcome['message'] = str(error)
    except Exception as error:      # a fault in the workflow, not the submission
        say('accept failed:', type(error).__name__, error)
        outcome['message'] = 'The accept step itself failed; nothing was added. See the workflow run.'
    if not outcome['ok']:
        git(root, 'reset', '-q', '--hard', check=False)
        git(root, 'clean', '-q', '-fd', '--', 'levels', SUBMITTERS, check=False)
    return outcome


def valid_outcome(outcome):
    if not isinstance(outcome, dict) or not isinstance(outcome.get('issue'), int):
        raise IntakeError('The accept step left no usable outcome.')
    if outcome.get('ok'):
        if not review.SLUG.fullmatch(outcome.get('slug') or '') or not LEVEL_VERSION.fullmatch(outcome.get('version') or '') \
                or not SHA256.fullmatch(outcome.get('sha256') or ''):
            raise IntakeError('The accept step\'s outcome is malformed.')
        if not all(isinstance(name, str) and re.fullmatch(r'cover\.png|preview-[1-9][0-9]?\.png', name)
                   for name in outcome.get('images') or []):
            raise IntakeError('The accept step\'s outcome names an unexpected image.')
    return outcome


def site_url(repository):
    explicit = os.environ.get('GUNKATA_SITE_URL')
    if explicit:
        return explicit.rstrip('/')
    owner, name = repository.split('/', 1)
    return f'https://{owner.lower()}.github.io/{name}'


def owner_identity(gh, owner, owner_id):
    """The repository owner's GitHub no-reply identity, as publish_site.sh uses: never a personal address."""
    if not re.fullmatch(r'[A-Za-z0-9-]{1,39}', owner or '') or not re.fullmatch(r'[0-9]{1,15}', str(owner_id or '')):
        raise IntakeError('The repository owner\'s login or id is missing, so the commit has no safe identity.')
    name = clean(gh.user(owner).get('name') or owner, 100) or owner
    email = f'{owner_id}+{owner}@users.noreply.github.com'
    return {'GIT_AUTHOR_NAME': name, 'GIT_COMMITTER_NAME': name, 'GIT_AUTHOR_EMAIL': email,
            'GIT_COMMITTER_EMAIL': email}


def push_environment(token):
    """git's credentials for this one command, through the environment, never in a file or an argument."""
    if not token:
        return {}
    basic = base64.b64encode(f'x-access-token:{token}'.encode()).decode()
    return {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'http.https://github.com/.extraheader',
            'GIT_CONFIG_VALUE_0': f'AUTHORIZATION: basic {basic}', 'GIT_TERMINAL_PROMPT': '0'}


def accept_publish(outcome, gh, root, *, owner, owner_id, token=''):
    """Commit what accept_prepare staged, push main, publish levels/ to gh-pages (as publish_site.sh does),
    comment with the live link and close the issue as completed. A refusal is posted as a reply instead."""
    outcome = valid_outcome(outcome)
    number_ = outcome['issue']
    if not outcome.get('ok'):
        gh.post_comment(number_, 'Not accepted: ' + outcome.get('message', 'the accept step failed.'))
        return 1
    root = Path(root)
    slug, title, version = outcome['slug'], outcome['title'], outcome['version']
    identity = owner_identity(gh, owner, owner_id)
    verb = f'Update {title} to {version}' if outcome.get('replaced') else f'Add {title}'
    git(root, 'commit', '-q', '-m', f"{verb}\n\nAccepted from #{number_} (submission sha256 {outcome['sha256']}).",
        env=identity)
    auth = push_environment(token)
    pushed = subprocess.run(['git', '-C', str(root), 'push', '-q', 'origin', 'HEAD:refs/heads/main'],
                            capture_output=True, text=True, env={**os.environ, **auth}, stdin=subprocess.DEVNULL)
    if pushed.returncode:
        gh.post_comment(number_, 'Not accepted yet: the library\'s main branch changed while this ran, so nothing was '
                                 'pushed. Comment the same `/accept` line again.')
        return 1
    tree = git(root, 'rev-parse', 'HEAD:levels')
    site_commit = git(root, 'commit-tree', tree, '-m', f"Level index site ({git(root, 'rev-parse', '--short', 'HEAD')})",
                      env=identity)
    published = subprocess.run(['git', '-C', str(root), 'push', '-q', '--force', 'origin',
                                f'{site_commit}:refs/heads/gh-pages'],
                               capture_output=True, text=True, env={**os.environ, **auth}, stdin=subprocess.DEVNULL)
    site = site_url(gh.repository)
    page = f'{site}/index.html#{slug}'
    lines = [f'Accepted. Thank you: **{text(title, 120)}** (version {version}) '
             + ('replaces the earlier version in the library.' if outcome.get('replaced') else 'is in the library.'), '']
    if published.returncode:
        lines.append('The library\'s main branch has it, but publishing the site failed. The maintainer will run '
                     '`tools/publish_site.sh`.')
    else:
        lines.append(f'It is listed at {page} (GitHub Pages takes a minute or two to show it), and the Gunkata app\'s '
                     'library lists it from the next time it refreshes.')
        lines += [''] + [f'![{name}]({site}/{slug}/{name})' for name in outcome.get('images') or []]
    gh.post_comment(number_, '\n'.join(lines) + '\n')
    for name in CHECK_LABELS:
        gh.remove_label(number_, name)
    gh.close(number_, 'completed')
    return 0 if not published.returncode else 1


# ---------------------------------------------------------------- command line

def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    p = commands.add_parser('gate')
    p.add_argument('--event', required=True)
    p = commands.add_parser('check')
    p.add_argument('--event', required=True)
    p.add_argument('--tool', required=True)
    p.add_argument('--levels', required=True)
    p.add_argument('--ref', default='')
    p.add_argument('--out', required=True)
    p = commands.add_parser('report')
    p.add_argument('--event', required=True)
    p.add_argument('--result', help='The file check wrote; or RESULT_B64 in the environment.')
    p = commands.add_parser('decide')
    p.add_argument('--event', required=True)
    p = commands.add_parser('accept-prepare')
    p.add_argument('--event', required=True)
    p.add_argument('--tool', required=True)
    p.add_argument('--root', required=True)
    p.add_argument('--checked', required=True)
    p.add_argument('--out', required=True)
    p = commands.add_parser('accept-publish')
    p.add_argument('--event', required=True)
    p.add_argument('--outcome', required=True)
    p.add_argument('--root', required=True)
    args = parser.parse_args(argv)
    try:
        event = load_event(args.event)
        if args.command == 'gate':
            run = gate(event, github_from_environment() if 'comment' in event else None)
            say('check this event:', 'yes' if run else 'no')
            set_output('run', 'true' if run else 'false')
        elif args.command == 'check':
            stop_workflow_commands()
            result = check(event, args.tool, args.levels, ref=args.ref)
            write_json(args.out, result)
            set_output('result', base64.b64encode(json.dumps(result).encode('utf-8')).decode('ascii'))
            say('result:', 'ready to play' if result['ok'] else 'needs fixes', result['sha256'] or '')
        elif args.command == 'report':
            if args.result:
                result = read_json(args.result)
            else:
                encoded = os.environ.get('RESULT_B64', '')
                try:
                    result = json.loads(base64.b64decode(encoded, validate=True)) if encoded else None
                except ValueError:
                    result = None
            report(result, github_from_environment(), int(event['issue']['number']))
        elif args.command == 'decide':
            action, checked = decide(event, github_from_environment())
            say('action:', action)
            set_output('action', action)
            set_output('checked', checked or '')
        elif args.command == 'accept-prepare':
            stop_workflow_commands()
            outcome = accept_prepare(event, args.tool, args.root, args.checked)
            write_json(args.out, outcome)
            say('accept:', 'ready to publish' if outcome['ok'] else 'refused')
        elif args.command == 'accept-publish':
            outcome = read_json(args.outcome) or {'issue': int(event['issue']['number']), 'ok': False,
                                                  'message': 'The accept step left no outcome; nothing was added.'}
            return accept_publish(outcome, github_from_environment(), args.root,
                                  owner=os.environ.get('GITHUB_REPOSITORY_OWNER', ''),
                                  owner_id=os.environ.get('GITHUB_REPOSITORY_OWNER_ID', ''),
                                  token=os.environ.get('GITHUB_TOKEN', ''))
        return 0
    except IntakeError as error:
        say('Error:', error)
        return 2


if __name__ == '__main__':
    sys.exit(main())
