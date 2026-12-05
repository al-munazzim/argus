"""Independent, read-only-on-GitHub proactive work queue."""
import json
import fcntl
import os
import re
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

URL = re.compile(r'https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+)/(?:(issues)|(pull))/([1-9][0-9]*)\Z', re.ASCII)
REPOS_FILE = Path.home() / '.argus' / 'work-repos.json'
REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+\Z', re.ASCII)
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+#[1-9][0-9]*\Z', re.ASCII)


def watched_repos():
    """Strict allowlist; a broken config must not silently retire assigned work."""
    if not REPOS_FILE.exists():
        raise ValueError(f'Missing {REPOS_FILE}: configure work repositories before monitoring')
    if REPOS_FILE.stat().st_mode & 0o022:
        raise ValueError(f'Unsafe permissions on {REPOS_FILE}: group/other must not write')
    data = json.loads(REPOS_FILE.read_text())
    if (not isinstance(data, dict) or set(data) != {'repos'} or
            not isinstance(data['repos'], list) or not 1 <= len(data['repos']) <= 10 or
            any(not isinstance(repo, str) or not REPO.fullmatch(repo) or
                repo != repo.lower() for repo in data['repos']) or
            len(set(data['repos'])) != len(data['repos'])):
        raise ValueError('Invalid work-repos.json: expected 1-10 unique lowercase owner/repo entries')
    return tuple(data['repos'])


@contextmanager
def _repo_lock():
    REPOS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(REPOS_FILE) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write_repos(repos):
    if not 1 <= len(repos) <= 10:
        raise ValueError('Work repository count must be between 1 and 10')
    fd, path = tempfile.mkstemp(prefix='.work-repos-', dir=REPOS_FILE.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump({'repos': repos}, stream)
            stream.write('\n')
        os.replace(path, REPOS_FILE)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def add_work_repo(repo, fetch=None):
    """Enroll an accessible GitHub repo, without touching notification subscriptions."""
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo != repo.lower():
        raise ValueError('Expected lowercase owner/repo')
    with _repo_lock():
        repos = list(watched_repos()) if REPOS_FILE.exists() else []
        if repo in repos:
            return False
        if len(repos) >= 10:
            raise ValueError('Work repository limit reached')
        remote = (fetch or github_get)(f'repos/{repo}')
        if (not isinstance(remote, dict) or not isinstance(remote.get('full_name'), str)
                or remote['full_name'].lower() != repo):
            raise ValueError('GitHub repo identity mismatch')
        _write_repos([*repos, repo])
        return True


def remove_work_repo(repo):
    """Remove a work-discovery repo, retaining at least one configured repo."""
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or repo != repo.lower():
        raise ValueError('Expected lowercase owner/repo')
    with _repo_lock():
        repos = list(watched_repos())
        if repo not in repos:
            return False
        _write_repos([item for item in repos if item != repo])
        return True


def canonical(url):
    match = URL.fullmatch(url)
    if not match:
        raise ValueError('Expected exact https://github.com/owner/repo/issues/N or /pull/N URL')
    return f'{match[1].lower()}/{match[2].lower()}#{match[5]}'


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS work_items (
        id TEXT PRIMARY KEY, url TEXT NOT NULL, source TEXT NOT NULL CHECK(source IN ('explicit','assignment')),
        mode TEXT NOT NULL CHECK(mode IN ('act','watch')),
        state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','blocked','done')),
        next_action TEXT, blocker_trigger TEXT, observed_fingerprint TEXT,
        delivered_fingerprint TEXT, last_check TEXT, due_at TEXT, recheck_at TEXT,
        pending INTEGER NOT NULL DEFAULT 1 CHECK(pending IN (0,1)),
        inflight_fingerprint TEXT, inflight_payload TEXT, attempt INTEGER NOT NULL DEFAULT 0,
        attempted_at TEXT
    )''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(work_items)')}
    for name, declaration in (('inflight_fingerprint', 'TEXT'), ('inflight_payload', 'TEXT'),
                              ('attempt', 'INTEGER NOT NULL DEFAULT 0'), ('attempted_at', 'TEXT')):
        if name not in columns:
            conn.execute(f'ALTER TABLE work_items ADD COLUMN {name} {declaration}')
    conn.commit()


def add(conn, url, mode='act', source='explicit'):
    identity = canonical(url)
    if mode not in ('act', 'watch') or source not in ('explicit', 'assignment'):
        raise ValueError('Invalid mode or source')
    result = conn.execute('INSERT OR IGNORE INTO work_items (id,url,source,mode) VALUES (?,?,?,?)',
                          (identity, url, source, mode))
    conn.commit()
    return bool(result.rowcount)


def set_state(conn, identity, state, next_action=None, blocker_trigger=None, due_at=None, recheck_at=None):
    if not ID.fullmatch(identity) or state not in ('active', 'blocked', 'done'):
        raise ValueError('Invalid identity or state')
    if state == 'blocked' and not blocker_trigger:
        raise ValueError('Blocked work needs a blocker trigger')
    for value in (due_at, recheck_at):
        if value is not None:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                raise ValueError('Require timezone-aware scheduling time')
    result = conn.execute('''UPDATE work_items SET state=?, next_action=?, blocker_trigger=?, due_at=?, recheck_at=?,
                             pending=CASE WHEN ?='active' AND (state!='active' OR
                               COALESCE(next_action,'')!=COALESCE(?,'') ) THEN 1 ELSE pending END WHERE id=?''',
                          (state, next_action, blocker_trigger, due_at, recheck_at, state, next_action, identity))
    if not result.rowcount:
        raise ValueError('Work item not found')
    conn.commit()


def ack(conn, identity, fp):
    if not ID.fullmatch(identity) or not isinstance(fp, str):
        raise ValueError('Invalid identity or fingerprint')
    with conn:
        row = conn.execute('SELECT inflight_payload FROM work_items WHERE id=? AND inflight_fingerprint=?', (identity, fp)).fetchone()
        if row is None:
            raise ValueError('No matching unacknowledged work item')
        due_ack = bool(json.loads(row[0]).get('recheck_due'))
        result = conn.execute('''UPDATE work_items SET delivered_fingerprint=?, pending=0,
            inflight_fingerprint=NULL, inflight_payload=NULL, attempt=0, attempted_at=NULL,
            recheck_at=CASE WHEN ? THEN NULL ELSE recheck_at END
            WHERE id=? AND inflight_fingerprint=?''', (fp, due_ack, identity, fp))
        if not result.rowcount:
            raise ValueError('No matching unacknowledged work item')


def remove(conn, identity):
    if not ID.fullmatch(identity):
        raise ValueError('Invalid identity')
    with conn:
        result = conn.execute("DELETE FROM work_items WHERE id=? AND source='explicit'", (identity,))
        if not result.rowcount:
            raise ValueError('Explicit work item not found')


def github_get(endpoint):
    result = subprocess.run(['gh', 'api', endpoint], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def discover(fetch=github_get):
    """Fetch every configured repo and search page, rejecting incomplete results."""
    found = {}
    for repo in watched_repos():
        search = 'search/issues?q=' + quote(f'repo:{repo} assignee:al-munazzim state:open', safe='')
        page = 1
        count = None
        received = 0
        while True:
            data = fetch(f'{search}&per_page=100&page={page}')
            if not isinstance(data, dict) or data.get('incomplete_results') is not False:
                raise ValueError('Incomplete GitHub search')
            total = data.get('total_count')
            items = data.get('items')
            if not isinstance(total, int) or isinstance(total, bool) or total < 0 or total > 1000 or not isinstance(items, list):
                raise ValueError('Invalid GitHub search response or result cap')
            if count is None:
                count = total
            if total != count or received + len(items) > count or (received < count and not items):
                raise ValueError('Inconsistent GitHub search pages')
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError('Invalid search item')
                url = item.get('html_url')
                identity = canonical(url)
                if (not identity.startswith(repo + '#') or item.get('state') != 'open' or
                        not any(a.get('login', '').lower() == 'al-munazzim' for a in (item.get('assignees') or [item.get('assignee')]) if isinstance(a, dict)) or
                        not item.get('updated_at')):
                    raise ValueError('Unexpected search item')
                found[identity] = item
            received += len(items)
            if received == count:
                break
            page += 1
            if page > 10:
                raise ValueError('GitHub search result cap')
    return [found[key] for key in sorted(found)]


def fingerprint(item):
    if not isinstance(item, dict) or item.get('state') not in ('open', 'closed') or not isinstance(item.get('updated_at'), str) or not item['updated_at']:
        raise ValueError('Invalid GitHub issue observation')
    # Stable state/updated_at; unrelated metadata and polling time never affect wake.
    return json.dumps([item['state'], item['updated_at']], separators=(',', ':'))


def monitor(conn, fetch=github_get, now=None, retry_after=timedelta(hours=24)):
    """All remote reads precede any DB writes. One deterministic wake per invocation."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or retry_after <= timedelta(0):
        raise ValueError('Require timezone-aware now and positive retry interval')
    discovered = discover(fetch)
    assigned = {canonical(item['html_url']) for item in discovered}
    existing = [dict(row) for row in conn.execute('SELECT * FROM work_items ORDER BY id')]
    by_id = {row['id']: row for row in existing}
    for item in discovered:
        identity = canonical(item['html_url'])
        if identity not in by_id:
            by_id[identity] = dict(id=identity, url=item['html_url'], source='assignment', mode='act',
                                  state='active', observed_fingerprint=None, delivered_fingerprint=None, pending=1,
                                  inflight_fingerprint=None)
    observations = {}
    for identity, row in sorted(by_id.items()):
        if row['state'] == 'done' or (row['source'] == 'assignment' and identity not in assigned):
            continue
        match = URL.fullmatch(row['url'])
        endpoint = f'repos/{match[1]}/{match[2]}/issues/{match[5]}'
        item = fetch(endpoint)
        if canonical(item.get('html_url')) != identity:
            raise ValueError('GitHub observation identity mismatch')
        observations[identity] = fingerprint(item)
    with conn:
        for item in discovered:
            identity = canonical(item['html_url'])
            conn.execute('INSERT OR IGNORE INTO work_items (id,url,source,mode) VALUES (?,?,?,?)',
                         (identity, item['html_url'], 'assignment', 'act'))
        for identity, fp in observations.items():
            conn.execute('UPDATE work_items SET observed_fingerprint=?, last_check=? WHERE id=?', (fp, now.isoformat(), identity))
            row = by_id[identity]
            if row['observed_fingerprint'] is None and not row['inflight_fingerprint'] and (row['mode'] == 'watch' or row['state'] == 'blocked'):
                conn.execute('UPDATE work_items SET delivered_fingerprint=?, pending=0 WHERE id=?', (fp, identity))
        for identity, row in by_id.items():
            if row['source'] == 'assignment' and identity not in assigned and row['state'] != 'done':
                conn.execute("UPDATE work_items SET state='done', pending=0, inflight_fingerprint=NULL, inflight_payload=NULL WHERE id=?", (identity,))
        selected = None
        for identity, row in sorted(by_id.items(), key=lambda pair: (not bool(pair[1]['inflight_fingerprint']), pair[0])):
            fp = observations.get(identity)
            if fp is None:
                continue
            if row['inflight_fingerprint']:
                if now - datetime.fromisoformat(row['attempted_at']) < retry_after:
                    continue
                selected = (identity, row, row['inflight_fingerprint'])
                break
            changed = row['observed_fingerprint'] is not None and row['delivered_fingerprint'] != fp
            if row['state'] == 'blocked':
                eligible = changed or (row.get('recheck_at') is not None and
                    now >= datetime.fromisoformat(row['recheck_at'].replace('Z', '+00:00')))
            elif row['mode'] == 'watch':
                eligible = changed
            else:
                eligible = bool(row['pending']) or (changed and row['delivered_fingerprint'] != fp)
            if eligible:
                selected = (identity, row, fp)
                break
        if selected:
            identity, row, fp = selected
            if row['inflight_fingerprint']:
                payload = json.loads(row['inflight_payload'])
                attempt = row['attempt']
                if now - datetime.fromisoformat(row['attempted_at']) < retry_after:
                    return {'wake': False, 'item': None}
                attempt += 1
                conn.execute('UPDATE work_items SET attempt=?, attempted_at=? WHERE id=?', (attempt, now.isoformat(), identity))
            else:
                attempt = 1
                payload = {'id': identity, 'url': row['url'], 'mode': row['mode'],
                           'state': row['state'], 'next_action': row.get('next_action'),
                           'blocker_trigger': row.get('blocker_trigger'), 'fingerprint': fp,
                           'recheck_due': (row['state'] == 'blocked' and row.get('recheck_at') is not None and
                              now >= datetime.fromisoformat(row['recheck_at'].replace('Z', '+00:00')))}
                conn.execute('''UPDATE work_items SET inflight_fingerprint=?, inflight_payload=?,
                    attempt=1, attempted_at=? WHERE id=?''', (fp, json.dumps(payload, sort_keys=True), now.isoformat(), identity))
            return {'wake': True, 'item': {**payload, 'attempt': attempt}}
    return {'wake': False, 'item': None}
