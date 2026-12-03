"""Independent, read-only-on-GitHub proactive work queue."""
import json
import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from urllib.parse import quote

URL = re.compile(r'https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+)/(?:(issues)|(pull))/([1-9][0-9]*)\Z', re.ASCII)
SEARCH = 'search/issues?q=' + quote('repo:cryptoadvance/specter-desktop assignee:al-munazzim state:open', safe='')
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+#[1-9][0-9]*\Z', re.ASCII)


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
        pending INTEGER NOT NULL DEFAULT 1 CHECK(pending IN (0,1))
    )''')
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
            datetime.fromisoformat(value.replace('Z', '+00:00'))
    result = conn.execute('''UPDATE work_items SET state=?, next_action=?, blocker_trigger=?, due_at=?, recheck_at=?,
                             pending=CASE WHEN ?='active' AND state!='active' THEN 1 ELSE pending END WHERE id=?''',
                          (state, next_action, blocker_trigger, due_at, recheck_at, state, identity))
    if not result.rowcount:
        raise ValueError('Work item not found')
    conn.commit()


def github_get(endpoint):
    result = subprocess.run(['gh', 'api', endpoint], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def discover(fetch=github_get):
    """Fetch every search page, rejecting incomplete or inconsistent results."""
    found = {}
    page = 1
    count = None
    received = 0
    while True:
        data = fetch(f'{SEARCH}&per_page=100&page={page}')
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
            if not identity.startswith('cryptoadvance/specter-desktop#') or item.get('state') != 'open' or item.get('assignee', {}).get('login', '').lower() != 'al-munazzim' or not item.get('updated_at'):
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


def monitor(conn, fetch=github_get):
    """All remote reads precede any DB writes. One deterministic wake per invocation."""
    discovered = discover(fetch)
    existing = [dict(row) for row in conn.execute('SELECT * FROM work_items ORDER BY id')]
    by_id = {row['id']: row for row in existing}
    for item in discovered:
        identity = canonical(item['html_url'])
        if identity not in by_id:
            by_id[identity] = dict(id=identity, url=item['html_url'], source='assignment', mode='act',
                                  state='active', observed_fingerprint=None, delivered_fingerprint=None, pending=1)
    observations = {}
    for identity, row in sorted(by_id.items()):
        if row['state'] == 'done':
            continue
        match = URL.fullmatch(row['url'])
        endpoint = f'repos/{match[1]}/{match[2]}/issues/{match[5]}'
        item = fetch(endpoint)
        if canonical(item.get('html_url')) != identity:
            raise ValueError('GitHub observation identity mismatch')
        observations[identity] = fingerprint(item)
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        for item in discovered:
            identity = canonical(item['html_url'])
            conn.execute('INSERT OR IGNORE INTO work_items (id,url,source,mode) VALUES (?,?,?,?)',
                         (identity, item['html_url'], 'assignment', 'act'))
        for identity, fp in observations.items():
            conn.execute('UPDATE work_items SET observed_fingerprint=?, last_check=? WHERE id=?', (fp, now, identity))
            row = by_id[identity]
            if row['observed_fingerprint'] is None and (row['mode'] == 'watch' or row['state'] == 'blocked'):
                conn.execute('UPDATE work_items SET delivered_fingerprint=?, pending=0 WHERE id=?', (fp, identity))
        selected = None
        for identity, row in sorted(by_id.items()):
            fp = observations.get(identity)
            if fp is None:
                continue
            changed = row['observed_fingerprint'] is not None and row['delivered_fingerprint'] != fp
            if row['state'] == 'blocked':
                eligible = changed
            elif row['mode'] == 'watch':
                eligible = changed
            else:
                eligible = bool(row['pending']) or (changed and row['delivered_fingerprint'] != fp)
            if eligible and selected is None:
                selected = (identity, row, fp)
        if selected:
            identity, row, fp = selected
            conn.execute('UPDATE work_items SET delivered_fingerprint=?, pending=0 WHERE id=?', (fp, identity))
    if not selected:
        return {'wake': False, 'item': None}
    identity, row, fp = selected
    return {'wake': True, 'item': {'id': identity, 'url': row['url'], 'mode': row['mode'],
                                  'state': row['state'], 'next_action': row.get('next_action'),
                                  'blocker_trigger': row.get('blocker_trigger'), 'fingerprint': fp}}
