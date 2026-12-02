#!/usr/bin/env python3
"""The maintainer's side of level submissions: list them, fetch one for a playtest, accept or reject it.

    python3 tools/review.py list
    python3 tools/review.py fetch N [--file PATH] [--any-file]
    python3 tools/review.py accept N [--replace] [--dry-run]
    python3 tools/review.py reject N --reason "..." [--post]
    python3 tools/review.py rating-thread SLUG [--post]

A submission is an issue labelled ``submission`` with one attached file, ``<slug>.gunkata-submission.zip``:
a ZIP holding one packed level folder. ``fetch`` downloads it into ``review/<N>-<slug>/`` (which git
ignores), unpacks it there entry by entry, and runs ``share_level.py validate --strict`` on it, against the
library as it stands (``--index levels``). A level may bring asset packs of its own (its enemies, as plain data
under ``packs/<id>/``): they are checked with the mod kit's reader, listed with their preview sheet and
figures, and refused when a pack id or an enemy-set name already belongs to another pack in the library. The
Gunkata app's Maintainer page lists that folder and sends the level to your headset as a test level.
The Submission workflow (tools/intake.py) comments on each submission with the sha256 of the file it checked;
``fetch`` refuses a file whose sha256 is not that one (``--any-file`` overrides), and after a pass prints the
``/accept <sha256 prefix>`` line to comment on the issue after a good playtest: the Accept workflow then adds and
publishes the level. The rest of this tool is the way to do the same by hand.
After you have played it, ``accept`` copies it under ``levels/`` with its packs, stamps the date, rebuilds the
index (which lists each level's packs and a catalogue of them) and stages the change. It prints the commands that publish it (``tools/publish_site.sh``), close the issue and
open the level's rating thread. It does not run them. ``accept --dry-run`` does the same on a scratch copy
of ``levels/`` and shows what would be added, changing nothing. ``reject`` prints the command that closes
the issue with your reason, and runs it only with ``--post``.

``gh`` (GitHub's command-line tool, signed in) does the talking to GitHub; set GUNKATA_GH to use another
program. The share tool is ``tools/share_level.py`` of the Gunkata repository: ``--tool PATH``, else the
GUNKATA_SHARE_TOOL environment variable, else a ``gunkata`` or ``whipfit`` folder beside this repository.
"""
import argparse
import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

LABEL = 'submission'
RATING_LABEL = 'level-rating'
SUFFIX = '.gunkata-submission.zip'
ATTACHMENT = re.compile(
    r'https://github\.com/(?:user-attachments/files|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/files)/[0-9]+/'
    r'[A-Za-z0-9._-]+\.gunkata-submission\.zip')
SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
PACK_ID = r'[a-z0-9]+(?:[.-][a-z0-9]+)*'
# What a packed level folder holds: its own files, a preview sheet for each asset pack it brings, and the packs
# themselves, each a pack.json and the mesh files it lists, at most one folder deep (docs/packs.md).
PACK_FILE = re.compile(r'manifest\.json|level\.gunkata\.zip|cover\.png|poster\.jpg|preview-[1-9][0-9]?\.png|audio\.(?:ogg|opus|mp3)'
                       rf'|pack-{PACK_ID}\.png'
                       rf'|packs/{PACK_ID}/(?:pack\.json|(?:[a-z0-9][a-z0-9_-]{{0,31}}/)?[a-z0-9][a-z0-9_.-]{{0,63}}\.mesh)')
PACK_FOLDER = re.compile(rf'packs(?:/{PACK_ID}(?:/[a-z0-9][a-z0-9_-]{{0,31}})?)?')
MAX_DOWNLOAD_BYTES = 32 << 20
# The first line of the Submission workflow's comment (tools/intake.py writes it): the sha256 of the file it checked.
INTAKE_MARKER = re.compile(r'<!-- gunkata-intake sha256=(none|[0-9a-f]{64}) ok=([01])( replace=1)? -->')
INTAKE_AUTHORS = ('github-actions', 'github-actions[bot]')      # as gh's GraphQL and the REST API name the bot
ACCEPT_PREFIX = 16
MAX_UNPACKED_BYTES = 32 << 20
MAX_ENTRIES = 16 + 4 * 65               # a level's own files, and up to four packs of at most 64 files and a pack.json


class ReviewError(Exception):
    """A problem the maintainer can act on."""


def root_of(explicit=None):
    return Path(explicit).resolve() if explicit else Path(__file__).resolve().parents[1]


def gh(*arguments, check=True):
    program = os.environ.get('GUNKATA_GH') or 'gh'
    try:
        result = subprocess.run([program, *arguments], capture_output=True, text=True)
    except OSError as error:
        raise ReviewError(f'Could not run {program}: {error}. Install GitHub\'s command-line tool (cli.github.com) '
                          'and sign in with "gh auth login".') from None
    if check and result.returncode:
        raise ReviewError(f"{program} {' '.join(arguments[:2])} failed: "
                          f"{(result.stderr.strip().splitlines() or ['no message'])[-1]}")
    return result.stdout


def load_share_tool(root, explicit=None):
    candidates = [explicit, os.environ.get('GUNKATA_SHARE_TOOL'),
                  root.parent / 'gunkata' / 'tools' / 'share_level.py',
                  root.parent / 'whipfit' / 'tools' / 'share_level.py']
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            spec = importlib.util.spec_from_file_location('share_level', candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ReviewError('tools/share_level.py of the Gunkata repository was not found. Pass --tool with its path, '
                      'or set GUNKATA_SHARE_TOOL.')


CA_BUNDLES = ('/etc/ssl/cert.pem', '/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt')


def open_url(request, timeout):
    """urlopen, and once more with the system's certificate bundle when this Python has none of its own
    (python.org and Xcode builds on macOS: "certificate verify failed: unable to get local issuer")."""
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.URLError as error:
        if not isinstance(error.reason, ssl.SSLCertVerificationError):
            raise
        bundle = next((path for path in CA_BUNDLES if os.path.isfile(path)), None)
        if not bundle:
            raise
        return urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context(cafile=bundle))


def download(url):
    """The attached file's bytes. Replaced in the tests."""
    request = urllib.request.Request(url, headers={'User-Agent': 'gunkata-review'})
    try:
        with open_url(request, 60) as response:
            data = response.read(MAX_DOWNLOAD_BYTES + 1)
    except (urllib.error.URLError, OSError) as error:
        raise ReviewError(f'The attachment could not be downloaded ({error}). Download it in the browser and '
                          'pass it with --file.') from None
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ReviewError(f'The attachment is larger than {MAX_DOWNLOAD_BYTES} bytes. It was not kept.')
    return data


def attachment_url(body):
    found = sorted(set(ATTACHMENT.findall(body or '')))
    if not found:
        raise ReviewError(f'The issue has no attached {SUFFIX} file. Ask the submitter to attach it, or pass a '
                          'file you already have with --file.')
    if len(found) > 1:
        raise ReviewError(f'The issue has {len(found)} attached submission files. Ask which one is meant, '
                          'download it and pass it with --file.')
    return found[0]


def read_submission(data):
    """(slug, {file name: bytes}) of a submission ZIP. Nothing is written; anything unexpected is refused.

    A file name is relative to the level folder: `manifest.json`, or `packs/<id>/meshes/x.mesh` for a file of an
    asset pack the level brings. `unpack` writes them."""
    import io
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as error:
        raise ReviewError(f'The submission file is not a ZIP ({error}).') from None
    with archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        folders = [info for info in archive.infolist() if info.is_dir()]
        if len(infos) > MAX_ENTRIES or sum(info.file_size for info in infos) > MAX_UNPACKED_BYTES:
            raise ReviewError(f'The submission holds {len(infos)} files unpacking to '
                              f'{sum(info.file_size for info in infos)} bytes; the limits are {MAX_ENTRIES} and '
                              f'{MAX_UNPACKED_BYTES}. Nothing was unpacked.')
        slugs, files, seen = set(), {}, set()
        for info in infos + folders:
            name = info.orig_filename
            parts = name.rstrip('/').split('/')
            kind = (info.external_attr >> 16) & 0o170000
            # A link, a device, a pipe or a socket: anything but a plain file or folder (0: no type recorded).
            link = kind not in (0, 0o100000, 0o040000) or (kind == 0o040000 and not info.is_dir())
            plain = not (name.startswith('/') or '\\' in name or ':' in name or link or info.flag_bits & 0x01
                         or any(part in ('', '.', '..') for part in parts)
                         or any(ord(character) < 32 or ord(character) == 127 for character in name))
            inside = '/'.join(parts[1:])
            if info.is_dir():
                if not plain or info.file_size or (len(parts) != 1 and not PACK_FOLDER.fullmatch(inside)):
                    raise ReviewError(f'The submission holds a folder it should not: {name!r}. Nothing was unpacked.')
                slugs.add(parts[0])
                continue
            if not plain or len(parts) < 2 or not PACK_FILE.fullmatch(inside) or name in seen:
                raise ReviewError(f'The submission holds something a packed level does not: {name!r}. '
                                  'Nothing was unpacked.')
            slugs.add(parts[0])
            seen.add(name)
            try:
                body = archive.read(info)
            except Exception as error:      # zipfile raises several kinds for a damaged entry
                raise ReviewError(f'{name!r} in the submission cannot be read ({error}).') from None
            if len(body) != info.file_size:
                raise ReviewError(f'{name!r} in the submission is not the size it declares.')
            files[inside] = body
        if len(slugs) != 1 or not SLUG.fullmatch(next(iter(slugs))) or len(next(iter(slugs))) > 80:
            raise ReviewError('The submission must hold exactly one level folder named by its slug. '
                              'Nothing was unpacked.')
        if 'manifest.json' not in files or 'level.gunkata.zip' not in files:
            raise ReviewError('The submission has no manifest.json or no level.gunkata.zip.')
        return next(iter(slugs)), files


def unpack(files, folder):
    """Write the files `read_submission` returned under `folder`. Every name has passed PACK_FILE: plain, relative,
    and of a kind a packed level holds. Nothing is executed and no archive is unpacked by another program."""
    for name, body in files.items():
        target = Path(folder).joinpath(*name.split('/'))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)


def library(root):
    """The library a submission is meant to join, for the collision rule; None before there is one."""
    levels = Path(root) / 'levels'
    return levels if levels.is_dir() else None


def check(share, pack, root):
    """validate --strict on one fetched level, against the library as it stands. A share tool from before asset
    packs takes no library."""
    try:
        return share.validate([pack], strict=True, index=library(root))
    except TypeError:
        return share.validate([pack], strict=True)


def packs_of(pack):
    """The asset packs a fetched level brings, from its manifest: what the maintainer looks at before playing."""
    try:
        listed = json.loads((Path(pack) / 'manifest.json').read_text(encoding='utf-8')).get('packs') or []
    except (OSError, ValueError, AttributeError):
        return []
    return [entry for entry in listed if isinstance(entry, dict)]


def say_packs(pack):
    for entry in packs_of(pack):
        if entry.get('builtin'):
            print(f"  uses the kit's own pack {entry.get('id')} {entry.get('version')}")
            continue
        print(f"  BRINGS A PACK: {entry.get('id')} {entry.get('version')}  \"{entry.get('name')}\" by {entry.get('author')}"
              f" ({entry.get('license') or 'no licence named'})")
        print(f"    enemy sets: {', '.join(entry.get('enemy_sets') or []) or 'none'}; "
              f"prop materials: {', '.join(entry.get('prop_materials') or []) or 'none'}")
        print(f"    {entry.get('triangles')} triangles, {entry.get('bytes')} bytes, sha256 {entry.get('sha256')}")
        if entry.get('preview'):
            print(f"    look at its enemies: {Path(pack) / entry['preview']}")
        print('    It is data only and was checked by the mod kit\'s reader. Sending the level from the app\'s Maintainer '
              'page adds the pack to your game file first (a rebuild and a 1.5 GB copy to the headset: one to two minutes).')


def say_links(pack):
    """The links to the charted recording the level gives: its own, then its backup links (other uploads of the same
    recording, for players the first does not play for). The app uses one only when its audio matches the level."""
    try:
        manifest = json.loads((pack / 'manifest.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    source = manifest.get('source') if isinstance(manifest.get('source'), dict) else None
    print(f"Link to the recording: {source.get('url') if source else 'none'}")
    backups = manifest.get('backup_sources') if isinstance(manifest.get('backup_sources'), list) else []
    for number, backup in enumerate(backups, 1):
        if isinstance(backup, dict):
            print(f"  backup link {number}: {backup.get('url')}")
    if isinstance(manifest.get('release'), str) and manifest['release'].strip():
        print(f"  release: {manifest['release'].strip()}")


def review_folder(root, number):
    found = sorted(path for path in (root / 'review').glob(f'{int(number)}-*') if (path / 'review.json').is_file())
    if not found:
        raise ReviewError(f'Submission {number} has not been fetched. Run: python3 tools/review.py fetch {number}')
    return found[0]


def today():
    return datetime.date.today().isoformat()


def say_validation(share, report):
    print('\n'.join(share.describe_validation(report)))


def cmd_list(args):
    issues = json.loads(gh('issue', 'list', '--label', LABEL, '--state', 'open', '--limit', '200',
                           '--json', 'number,title,author,createdAt,url'))
    if not issues:
        print('No open submissions.')
        return 0
    fetched = {path.name.split('-')[0] for path in (args.root / 'review').glob('*-*')} \
        if (args.root / 'review').is_dir() else set()
    for issue in sorted(issues, key=lambda item: item['number']):
        author = (issue.get('author') or {}).get('login', '?')
        mark = 'fetched' if str(issue['number']) in fetched else 'new    '
        print(f"#{issue['number']:<5} {mark}  {issue.get('createdAt', '')[:10]}  {author:<20} {issue['title']}")
    print(f'{len(issues)} open. Next: python3 tools/review.py fetch N')
    return 0


def intake_check(comments):
    """(sha256 or None, ok, replace) named by the newest comment of the Submission workflow, or None when it has not
    commented. Only the bot's comments count: anyone can type the marker."""
    found = None
    for comment in comments or ():
        author = (comment.get('author') or comment.get('user') or {}).get('login')
        match = INTAKE_MARKER.match(comment.get('body') or '')
        if author in INTAKE_AUTHORS and match:
            found = (None if match.group(1) == 'none' else match.group(1), match.group(2) == '1', bool(match.group(3)))
    return found


def cmd_fetch(args):
    issue = json.loads(gh('issue', 'view', str(args.number), '--json', 'number,title,author,body,url,comments'))
    if args.file:
        data, attachment = Path(args.file).read_bytes(), str(args.file)
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ReviewError(f'{args.file} is larger than {MAX_DOWNLOAD_BYTES} bytes.')
    else:
        attachment = attachment_url(issue.get('body'))
        data = download(attachment)
    sha256 = hashlib.sha256(data).hexdigest()
    intake = intake_check(issue.get('comments'))
    if intake and intake[0] != sha256 and not args.any_file:
        named = f'{intake[0][:16]}...' if intake[0] else 'no file'
        raise ReviewError(f'This file (sha256 {sha256[:16]}...) is not the one the automatic check names ({named}). '
                          'The attachment changed after the check, or you passed another file. Wait for the check '
                          'to run again (or comment /recheck on the issue), then fetch again. --any-file fetches it '
                          'anyway; the /accept line will not match it.')
    slug, files = read_submission(data)
    share = load_share_tool(args.root, args.tool)
    folder = args.root / 'review' / f'{args.number}-{slug}'
    for old in (args.root / 'review').glob(f'{args.number}-*') if (args.root / 'review').is_dir() else ():
        if not (old / 'review.json').is_file():
            raise ReviewError(f'{old} exists and was not written by this tool. Remove it yourself.')
        shutil.rmtree(old)
    pack = folder / slug
    pack.mkdir(parents=True)
    unpack(files, pack)
    report = check(share, pack, args.root)
    level = report['levels'][0]
    record = {'issue': args.number, 'title': issue.get('title', ''),
              'author': (issue.get('author') or {}).get('login', ''), 'url': issue.get('url', ''),
              'attachment': attachment, 'sha256': sha256, 'slug': slug,
              'fetched': today(), 'ok': bool(report['ok']), 'problems': level['problems'] + report['problems'],
              'skipped': level['skipped'], 'packs': packs_of(pack),
              'intake': {'sha256': intake[0], 'ok': intake[1], 'replace': intake[2]} if intake else None}
    (folder / 'review.json').write_text(json.dumps(record, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    print(f"Submission #{args.number} by {record['author'] or '?'}: {record['title']}")
    print(f'Unpacked to {pack}')
    say_packs(pack)
    say_links(pack)
    say_validation(share, report)
    if report['ok']:
        print('It passes every check. Now play it: open the Gunkata app, turn on "Maintainer" in Settings, choose '
              f'{args.root / "review"} as the review folder, and send it to your headset from the Maintainer page.')
        if intake and intake[0] == sha256 and intake[1]:
            print(f'This is the file the automatic check passed (sha256 {sha256}).')
            print('After a good playtest, comment this on the issue; the Accept workflow adds and publishes it:')
            if intake[2]:
                print('IT WOULD REPLACE A LEVEL SUBMITTED BY SOMEONE ELSE (see the intake comment). Only this form '
                      'accepts it:')
            print(f"\n    /accept {sha256[:ACCEPT_PREFIX]}{' replace' if intake[2] else ''}\n")
            print('or "/reject " followed by the reason.')
        elif intake and intake[0] == sha256:
            print('The automatic check did not pass this file on GitHub, so /accept will be refused. Comment /recheck '
                  'on the issue if the library changed since.')
        else:
            print('No automatic check has commented on this issue, so /accept will be refused until it has '
                  '(comment /recheck). The line will be:')
            print(f'\n    /accept {sha256[:ACCEPT_PREFIX]}\n')
        print(f'By hand instead: python3 tools/review.py accept {args.number}   or   reject {args.number} --reason "..."')
    else:
        print(f'It fails the checks. Tell the submitter: python3 tools/review.py reject {args.number} --reason "..."')
    return 0 if report['ok'] else 1


def describe_entry(entry):
    song = entry.get('song') or {}
    return (f"{entry.get('title')} (version {entry.get('version') or 'none'}) by {entry.get('mapper')}; "
            f"song: {song.get('artist')} - {song.get('title')}; tags: {', '.join(entry.get('tags') or []) or 'none'}; "
            f"added {entry.get('added')}")


def accept_dry_run(args, share, pack, slug):
    """Do the accept on a scratch copy of levels/ and say what it would change. Nothing here is touched."""
    levels = args.root / 'levels'
    before = json.loads((levels / 'index.json').read_text(encoding='utf-8'))['levels'] \
        if (levels / 'index.json').is_file() else []
    with tempfile.TemporaryDirectory(prefix='gunkata-accept-') as scratch:
        stage = Path(scratch) / 'levels'
        if levels.is_dir():
            shutil.copytree(levels, stage)
        else:
            stage.mkdir()
        if (stage / slug).exists():
            shutil.rmtree(stage / slug)
        shutil.copytree(pack, stage / slug)
        share.set_details(stage / slug, added=today())
        index = share.build_index(stage)
        whole = share.validate(all_in=stage, strict=True)
        entry = next(level for level in index['levels'] if level['slug'] == slug)
        print(f'DRY RUN. Nothing was changed. Accepting #{args.number} would:')
        print(f"  {'replace' if (levels / slug).exists() else 'add'} levels/{slug}/")
        for path in sorted(entry for entry in (stage / slug).rglob('*') if entry.is_file()):
            print(f'    {path.relative_to(stage / slug).as_posix():<44} {path.stat().st_size:>9} bytes')
        held = {(item['id'], item['sha256']) for item in json.loads((levels / 'index.json').read_text(encoding='utf-8')).get('packs', [])} \
            if (levels / 'index.json').is_file() else set()
        for item in index.get('packs', []):
            if slug in item['levels']:
                print(f"  {'reuse' if (item['id'], item['sha256']) in held else 'add'} the pack {item['id']} {item['version']} "
                      f"in the catalogue (enemy sets: {', '.join(item['enemy_sets']) or 'none'}; fetched from {item['path']})")
        print(f"  list it in levels/index.json and index.html: {len(before)} -> {len(index['levels'])} levels")
        print(f'    {describe_entry(entry)}')
        print('  the library as a whole would ' + ('still pass validate --strict.' if whole['ok']
                                                    else 'NOT pass validate --strict:'))
        if not whole['ok']:
            say_validation(share, whole)
    print(f'To do it: python3 tools/review.py accept {args.number}' + (' --replace' if args.replace else ''))
    return 0 if whole['ok'] else 1


def cmd_accept(args):
    folder = review_folder(args.root, args.number)
    record = json.loads((folder / 'review.json').read_text(encoding='utf-8'))
    slug = record['slug']
    pack = folder / slug
    share = load_share_tool(args.root, args.tool)
    # Against the library as it stands now: a pack id or enemy-set name another level's pack took since the fetch
    # is refused here (pack_collision). With --replace the level's own entry is not held against it.
    report = check(share, pack, args.root)
    if not report['ok']:
        say_validation(share, report)
        raise ReviewError('The submission does not pass validate --strict, so it is not accepted. Nothing was changed.')
    target = args.root / 'levels' / slug
    if target.exists():
        if not args.replace:
            raise ReviewError(f'levels/{slug} already exists. Pass --replace if this submission updates that level.')
        if not (target / 'manifest.json').is_file():
            raise ReviewError(f'levels/{slug} exists and is not a level folder. Remove it yourself.')
    if args.dry_run:
        return accept_dry_run(args, share, pack, slug)
    if target.exists():
        shutil.rmtree(target)
    (args.root / 'levels').mkdir(exist_ok=True)
    shutil.copytree(pack, target)
    manifest = share.set_details(target, added=today())
    index = share.build_index(args.root / 'levels')
    subprocess.run(['git', '-C', str(args.root), 'add', '--', f'levels/{slug}', 'levels/index.json',
                    'levels/index.html'], check=True)
    title = manifest['title']
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import ratings
    finally:
        sys.path.pop(0)
    quote = shlex.quote
    print(f"Added levels/{slug} ({title}); the index now lists {len(index['levels'])} levels. The change is staged.")
    for item in index.get('packs', []):
        if slug in item['levels']:
            print(f"  with the pack {item['id']} {item['version']} ({', '.join(item['enemy_sets']) or 'no enemy sets'}); the "
                  f"catalogue now holds {len(index['packs'])} pack(s). Players' apps fetch it from {item['path']}.")
    print('Nothing was committed and the issue is still open. When you are ready, run:')
    print(f"  tools/publish_site.sh -m {quote('Add ' + title)}     # checks, commits, pushes, republishes the site")
    print(f"  gh issue close {args.number} --comment {quote('Accepted. Thank you: ' + title + ' is in the index.')}")
    if args.replace:
        print('This replaces a level that is already listed, so its rating thread stays as it is.')
    else:
        print(f"  gh issue create --label {RATING_LABEL} --title {quote('Rate: ' + title)} "
              f"--body {quote(ratings.thread_body(slug, title))}")
    print(f'To undo before publishing: git restore --staged levels && git checkout -- levels && git clean -fd levels/{slug}')
    return 0


def cmd_rating_thread(args):
    """Open (or print the command that opens) the rating thread of a listed level: what the Accept workflow
    leaves to the maintainer."""
    if not SLUG.fullmatch(args.slug or ''):
        raise ReviewError('Give the level\'s slug, the name of its folder under levels/.')
    path = args.root / 'levels' / args.slug / 'manifest.json'
    if not path.is_file():
        raise ReviewError(f'levels/{args.slug} is not in this clone. Run "git pull" first.')
    title = json.loads(path.read_text(encoding='utf-8'))['title']
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import ratings
    finally:
        sys.path.pop(0)
    command = ['issue', 'create', '--label', RATING_LABEL, '--title', 'Rate: ' + title,
               '--body', ratings.thread_body(args.slug, title)]
    if args.post:
        print(gh(*command).strip())
    else:
        program = os.environ.get('GUNKATA_GH') or 'gh'
        print('Nothing was posted. To open the rating thread, run (or repeat with --post):')
        print('  ' + ' '.join(shlex.quote(part) for part in [program, *command]))
    return 0


def cmd_reject(args):
    reason = args.reason.strip()
    if not reason:
        raise ReviewError('Give the reason, so the submitter knows what to change.')
    comment = (f'Not accepted this time: {reason}\n\nYou are welcome to fix it and submit again. '
               'CONTRIBUTING.md lists what a level needs.')
    command = ['issue', 'close', str(args.number), '--reason', 'not planned', '--comment', comment]
    if args.post:
        gh(*command)
        print(f'Closed #{args.number} with your reason.')
        # The fetched copy has served its purpose; leaving it would keep it on the app's Maintainer page.
        for old in (args.root / 'review').glob(f'{args.number}-*') if (args.root / 'review').is_dir() else ():
            if (old / 'review.json').is_file():
                shutil.rmtree(old)
                print(f'Removed {old}')
    else:
        program = os.environ.get('GUNKATA_GH') or 'gh'
        print('Nothing was posted. To close the issue with this reason, run (or repeat with --post):')
        print('  ' + ' '.join(shlex.quote(part) for part in [program, *command]))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', help='The index repository (default: the folder above this tool).')
    parser.add_argument('--tool', help='Path of tools/share_level.py in the Gunkata repository.')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='Open submissions.')
    p = commands.add_parser('fetch', help='Download a submission into review/ and validate it.')
    p.add_argument('number', type=int)
    p.add_argument('--file', type=Path, help='A submission file you already downloaded.')
    p.add_argument('--any-file', action='store_true',
                   help='Fetch even when the file is not the one the automatic check names.')
    p = commands.add_parser('accept', help='Add a fetched submission under levels/ and stage it.')
    p.add_argument('number', type=int)
    p.add_argument('--replace', action='store_true', help='Replace a level with the same slug.')
    p.add_argument('--dry-run', action='store_true',
                   help='Show what accepting would add, on a scratch copy. Nothing is changed.')
    p = commands.add_parser('rating-thread', help='Open the rating thread of a listed level.')
    p.add_argument('slug')
    p.add_argument('--post', action='store_true', help='Run the command instead of printing it.')
    p = commands.add_parser('reject', help='Close a submission with a reason.')
    p.add_argument('number', type=int)
    p.add_argument('--reason', required=True)
    p.add_argument('--post', action='store_true', help='Run the command instead of printing it.')
    args = parser.parse_args(argv)
    args.root = root_of(args.root)
    try:
        return globals()['cmd_' + args.command.replace('-', '_')](args)
    except ReviewError as error:
        print(f'Error: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
