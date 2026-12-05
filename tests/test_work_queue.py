"""Proactive queue contract; no GitHub writes and no production DB."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import work_queue as work


class WorkQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_file = patch.object(work, 'REPOS_FILE', Path(self.tmp.name) / 'work-repos.json')
        self.repo_file.start()
        work.REPOS_FILE.write_text(json.dumps({'repos': ['cryptoadvance/specter-desktop']}))
        work.REPOS_FILE.chmod(0o600)
        self.db = Path(self.tmp.name) / 'argus.db'
        self.conn = sqlite3.connect(self.db)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('CREATE TABLE notifications (id TEXT PRIMARY KEY, title TEXT)')
        self.conn.execute("INSERT INTO notifications VALUES ('n1', 'keep')")
        self.conn.commit()
        work.migrate(self.conn)

    def tearDown(self):
        self.conn.close()
        self.repo_file.stop()
        self.tmp.cleanup()

    def item(self, number, kind='issues', updated='2026-01-01T00:00:00Z'):
        return {'html_url': f'https://github.com/cryptoadvance/specter-desktop/{kind}/{number}',
                'updated_at': updated, 'state': 'open', 'assignee': {'login': 'al-munazzim'}}

    def test_existing_database_migration_is_idempotent_and_isolated(self):
        work.migrate(self.conn)
        self.assertEqual(self.conn.execute('SELECT title FROM notifications WHERE id="n1"').fetchone()[0], 'keep')
        self.assertIn('work_items', {r[0] for r in self.conn.execute('SELECT name FROM sqlite_master')})

    def test_fresh_schema_contains_independent_work_table(self):
        fresh = sqlite3.connect(':memory:')
        fresh.executescript((ROOT / 'lib/schema.sql').read_text())
        self.assertIn('work_items', {r[0] for r in fresh.execute('SELECT name FROM sqlite_master')})
        fresh.close()

    def test_url_validation_and_canonical_identity(self):
        valid = 'https://github.com/cryptoadvance/specter-desktop/pull/42'
        self.assertEqual(work.canonical(valid), 'cryptoadvance/specter-desktop#42')
        for bad in (valid + '/', valid + '?x=1', valid.replace('github.com', 'github.com.evil'),
                    valid.replace('https:', 'http:'), valid.replace('/42', '/042'),
                    valid.replace('/pull/', '/issues/') + '#comment'):
            with self.assertRaises(ValueError):
                work.canonical(bad)

    def test_explicit_add_is_deduplicated_and_mode_is_preserved(self):
        url = self.item(3)['html_url']
        self.assertTrue(work.add(self.conn, url, 'watch'))
        self.assertFalse(work.add(self.conn, url, 'act'))
        self.assertEqual(self.conn.execute('SELECT mode FROM work_items').fetchone()[0], 'watch')

    def test_assignment_discovery_pages_and_deduplicates(self):
        calls = []
        def fetch(endpoint):
            calls.append(endpoint)
            if '&page=1' in endpoint:
                return {'total_count': 3, 'incomplete_results': False, 'items': [self.item(2), self.item(1)]}
            return {'total_count': 3, 'incomplete_results': False, 'items': [self.item(2)]}
        self.assertEqual(work.discover(fetch), [self.item(1), self.item(2)])
        self.assertEqual(len(calls), 2)
        self.assertTrue(all('assignee%3Aal-munazzim' in c for c in calls))

    def test_work_repo_cli_helpers_add_remove_and_preserve_config(self):
        repo = 'al-munazzim/specterext-realized-price'
        self.assertTrue(work.add_work_repo(repo, fetch=lambda ep: {'full_name': repo}))
        self.assertEqual(work.watched_repos(), ('cryptoadvance/specter-desktop', repo))
        self.assertFalse(work.add_work_repo(repo, fetch=lambda ep: (_ for _ in ()).throw(AssertionError())))
        self.assertTrue(work.remove_work_repo(repo))
        self.assertEqual(work.watched_repos(), ('cryptoadvance/specter-desktop',))
        with self.assertRaises(ValueError):
            work.remove_work_repo('cryptoadvance/specter-desktop')
        self.assertEqual(work.watched_repos(), ('cryptoadvance/specter-desktop',))

    def test_work_repo_add_rejects_malformed_provider_identity(self):
        repo = 'al-munazzim/specterext-realized-price'
        before = work.REPOS_FILE.read_text()
        with self.assertRaises(ValueError):
            work.add_work_repo(repo, fetch=lambda ep: {'full_name': 42})
        self.assertEqual(work.REPOS_FILE.read_text(), before)

    def test_work_repo_cli_bootstraps_config_atomically(self):
        home = Path(self.tmp.name) / 'home'
        fake_bin = Path(self.tmp.name) / 'bin'
        fake_bin.mkdir()
        gh = fake_bin / 'gh'
        gh.write_text('#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps({"full_name":sys.argv[-1].removeprefix("repos/")}))\n')
        gh.chmod(0o700)
        env = dict(os.environ, HOME=str(home), ARGUS_DB=str(self.db), PATH=str(fake_bin) + ':' + os.environ['PATH'])
        def cli(*args):
            return subprocess.run([sys.executable, str(ROOT / 'bin/argus'), 'work', 'repo', *args],
                                  env=env, text=True, capture_output=True)
        self.assertNotEqual(cli('list').returncode, 0)
        repo = 'al-munazzim/specterext-realized-price'
        result = cli('add', repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)['created'])
        config = home / '.argus' / 'work-repos.json'
        self.assertEqual(json.loads(config.read_text())['repos'], [repo])
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertFalse(json.loads(cli('add', repo).stdout)['created'])
        self.assertNotEqual(cli('remove', repo).returncode, 0)
        self.assertNotEqual(cli('add', 'Bad/Repo').returncode, 0)
        self.assertEqual(json.loads(cli('list').stdout)['repos'], [repo])

    def test_work_repo_cli_list_and_remove_use_profile_config(self):
        home = Path(self.tmp.name) / 'home'
        config = home / '.argus' / 'work-repos.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'repos': ['cryptoadvance/specter-desktop',
                                                'al-munazzim/specterext-realized-price']}))
        config.chmod(0o600)
        env = dict(os.environ, HOME=str(home), ARGUS_DB=str(self.db))
        def cli(*args):
            return subprocess.run([sys.executable, str(ROOT / 'bin/argus'), 'work', 'repo', *args],
                                  env=env, text=True, capture_output=True)
        listed = cli('list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout)['repos'], json.loads(config.read_text())['repos'])
        removed = cli('remove', 'al-munazzim/specterext-realized-price')
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(config.read_text())['repos'], ['cryptoadvance/specter-desktop'])
        self.assertNotEqual(cli('remove', 'cryptoadvance/specter-desktop').returncode, 0)
        self.assertEqual(json.loads(config.read_text())['repos'], ['cryptoadvance/specter-desktop'])

    def test_group_writable_repo_config_is_rejected(self):
        work.REPOS_FILE.chmod(0o664)
        with self.assertRaises(ValueError):
            work.watched_repos()

    def test_missing_repo_config_fails_closed(self):
        work.REPOS_FILE.unlink(missing_ok=True)
        with self.assertRaisesRegex(ValueError, 'work-repos.json'):
            work.watched_repos()

    def test_configured_repo_discovery_pages_and_isolated_counts(self):
        work.REPOS_FILE.write_text(json.dumps({'repos': [
            'cryptoadvance/specter-desktop', 'al-munazzim/specterext-realized-price']}))
        other = dict(self.item(1, kind='pull'),
                     html_url='https://github.com/al-munazzim/specterext-realized-price/pull/1')
        calls = []
        def fetch(ep):
            calls.append(ep)
            if 'repo%3Acryptoadvance' in ep:
                return {'total_count': 2, 'incomplete_results': False,
                        'items': [self.item(2)] if '&page=1' in ep else [self.item(1)]}
            return {'total_count': 1, 'incomplete_results': False, 'items': [other]}
        self.assertEqual(work.discover(fetch), [other, self.item(1), self.item(2)])
        self.assertEqual(len(calls), 3)
        self.assertIn('repo%3Aal-munazzim%2Fspecterext-realized-price', calls[-1])

    def test_second_repo_failure_does_not_mutate_existing_work(self):
        work.REPOS_FILE.write_text(json.dumps({'repos': [
            'cryptoadvance/specter-desktop', 'al-munazzim/specterext-realized-price']}))
        work.add(self.conn, self.item(7)['html_url'])
        before = list(map(tuple, self.conn.execute('SELECT * FROM work_items')))
        def fetch(ep):
            if 'repo%3Aal-munazzim' in ep:
                return {'total_count': 1, 'incomplete_results': True, 'items': []}
            return {'total_count': 1, 'incomplete_results': False, 'items': [self.item(3)]}
        with self.assertRaises(ValueError):
            work.monitor(self.conn, fetch)
        self.assertEqual(list(map(tuple, self.conn.execute('SELECT * FROM work_items'))), before)

    def test_new_repo_assignment_wakes_once_and_survives_idle(self):
        work.REPOS_FILE.write_text(json.dumps({'repos': [
            'cryptoadvance/specter-desktop', 'al-munazzim/specterext-realized-price']}))
        other = dict(self.item(1),
                     html_url='https://github.com/al-munazzim/specterext-realized-price/issues/1')
        def fetch(ep):
            if ep.startswith('search/'):
                items = [other] if 'repo%3Aal-munazzim' in ep else []
                return {'total_count': len(items), 'incomplete_results': False, 'items': items}
            return other
        first = work.monitor(self.conn, fetch)
        self.assertEqual(first['item']['id'], 'al-munazzim/specterext-realized-price#1')
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        self.assertEqual(self.conn.execute('SELECT source FROM work_items').fetchone()[0], 'assignment')

    def test_repo_config_rejects_malformed_and_duplicate_entries(self):
        for repos in ([], ['cryptoadvance/specter-desktop'] * 2,
                      ['cryptoadvance/specter-desktop', 'evil/repo assignee:someone'],
                      ['Bad/Repo'], [42]):
            work.REPOS_FILE.write_text(json.dumps({'repos': repos}))
            with self.assertRaises(ValueError):
                work.watched_repos()

    def test_monitor_budget_and_unchanged_act(self):
        work.add(self.conn, self.item(1)['html_url'], 'act')
        work.add(self.conn, self.item(2)['html_url'], 'act')
        fetch = lambda endpoint: {'total_count': 0, 'incomplete_results': False, 'items': []} if endpoint.startswith('search/') else self.item(int(endpoint.rsplit('/', 1)[1]))
        first = work.monitor(self.conn, fetch)
        self.assertEqual(first['item']['id'], 'cryptoadvance/specter-desktop#1')
        second = work.monitor(self.conn, fetch)
        self.assertEqual(second['item']['id'], 'cryptoadvance/specter-desktop#2')
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        work.ack(self.conn, second['item']['id'], second['item']['fingerprint'])
        self.assertEqual(work.monitor(self.conn, fetch), {'wake': False, 'item': None})

    def test_existing_unacked_item_does_not_block_lower_id(self):
        work.add(self.conn, self.item(9)['html_url'])
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(int(ep.rsplit('/', 1)[1]))
        first = work.monitor(self.conn, fetch)
        work.add(self.conn, self.item(1)['html_url'])
        self.assertEqual(work.monitor(self.conn, fetch)['item']['id'], 'cryptoadvance/specter-desktop#1')
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])

    def test_multiple_changes_remain_queued_across_one_item_wakes(self):
        for n in (1, 2):
            work.add(self.conn, self.item(n)['html_url'], 'watch')
        current = ['2026-01-01T00:00:00Z']
        def fetch(ep):
            if ep.startswith('search/'):
                return {'total_count': 0, 'incomplete_results': False, 'items': []}
            return self.item(int(ep.rsplit('/', 1)[1]), updated=current[0])
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        current[0] = '2026-01-02T00:00:00Z'
        self.assertEqual(work.monitor(self.conn, fetch)['item']['id'], 'cryptoadvance/specter-desktop#1')
        work.ack(self.conn, 'cryptoadvance/specter-desktop#1', work.fingerprint(self.item(1, updated=current[0])))
        self.assertEqual(work.monitor(self.conn, fetch)['item']['id'], 'cryptoadvance/specter-desktop#2')
        work.ack(self.conn, 'cryptoadvance/specter-desktop#2', work.fingerprint(self.item(2, updated=current[0])))
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])

    def test_watch_waits_for_change_and_blocked_does_not_wake_when_stale(self):
        url = self.item(8)['html_url']
        work.add(self.conn, url, 'watch')
        current = [self.item(8)]
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else current[0]
        self.assertEqual(work.monitor(self.conn, fetch), {'wake': False, 'item': None})
        current[0] = self.item(8, updated='2026-01-02T00:00:00Z')
        wake = work.monitor(self.conn, fetch)
        self.assertTrue(wake['wake'])
        work.set_state(self.conn, 'cryptoadvance/specter-desktop#8', 'blocked', blocker_trigger='review arrives', recheck_at='2999-01-01T00:00:00Z')
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        work.ack(self.conn, wake['item']['id'], wake['item']['fingerprint'])
        self.assertEqual(work.monitor(self.conn, fetch), {'wake': False, 'item': None})
        current[0] = self.item(8, updated='2026-01-03T00:00:00Z')
        wake = work.monitor(self.conn, fetch)
        self.assertTrue(wake['wake'])
        work.ack(self.conn, wake['item']['id'], wake['item']['fingerprint'])
        self.assertEqual(work.monitor(self.conn, fetch), {'wake': False, 'item': None})

    def test_fetch_error_or_incomplete_search_fails_closed(self):
        work.add(self.conn, self.item(7)['html_url'], 'act')
        before = list(map(tuple, self.conn.execute('SELECT * FROM work_items')))
        for fetch in (lambda ep: (_ for _ in ()).throw(RuntimeError('offline')),
                      lambda ep: {'total_count': 1, 'incomplete_results': True, 'items': []}):
            with self.assertRaises((RuntimeError, ValueError)):
                work.monitor(self.conn, fetch)
            self.assertEqual(list(map(tuple, self.conn.execute('SELECT * FROM work_items'))), before)

    def test_explicit_reactivation_from_blocked_wakes_once(self):
        work.add(self.conn, self.item(9)['html_url'], 'act')
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(9)
        first = work.monitor(self.conn, fetch)
        self.assertTrue(first['wake'])
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        work.set_state(self.conn, 'cryptoadvance/specter-desktop#9', 'blocked', blocker_trigger='maintainer response')
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        work.set_state(self.conn, 'cryptoadvance/specter-desktop#9', 'active', next_action='review')
        second = work.monitor(self.conn, fetch)
        self.assertTrue(second['wake'])
        work.ack(self.conn, second['item']['id'], second['item']['fingerprint'])
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])

    def test_done_state_can_be_acknowledged_after_recording_completion(self):
        work.add(self.conn, self.item(9)['html_url'])
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(9)
        item = work.monitor(self.conn, fetch)['item']
        work.set_state(self.conn, item['id'], 'done', next_action='completed')
        work.ack(self.conn, item['id'], item['fingerprint'])
        self.assertEqual(work.monitor(self.conn, fetch), {'wake': False, 'item': None})

    def test_unacked_retry_is_stable_until_interval_and_ack_is_exact(self):
        work.add(self.conn, self.item(4)['html_url'])
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(4)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        first = work.monitor(self.conn, fetch, now=start, retry_after=timedelta(hours=24))
        self.assertEqual(first['item']['attempt'], 1)
        self.assertEqual(work.monitor(self.conn, fetch, now=start + timedelta(hours=23)), {'wake': False, 'item': None})
        with self.assertRaises(ValueError):
            work.ack(self.conn, first['item']['id'], 'wrong')
        retry = work.monitor(self.conn, fetch, now=start + timedelta(hours=24))
        self.assertEqual(retry['item']['attempt'], 2)
        self.assertEqual(work.monitor(self.conn, fetch, now=start + timedelta(hours=25)), {'wake': False, 'item': None})
        work.ack(self.conn, retry['item']['id'], retry['item']['fingerprint'])
        self.assertEqual(work.monitor(self.conn, fetch, now=start + timedelta(hours=25)), {'wake': False, 'item': None})
        with self.assertRaises(ValueError):
            work.ack(self.conn, retry['item']['id'], retry['item']['fingerprint'])

    def test_change_during_inflight_is_delivered_after_ack(self):
        work.add(self.conn, self.item(4)['html_url'], 'watch')
        current = [self.item(4)]
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else current[0]
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        current[0] = self.item(4, updated='2026-01-02T00:00:00Z')
        first = work.monitor(self.conn, fetch)
        current[0] = self.item(4, updated='2026-01-03T00:00:00Z')
        self.assertEqual(work.monitor(self.conn, fetch), {'wake': False, 'item': None})
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        second = work.monitor(self.conn, fetch)
        self.assertNotEqual(second['item']['fingerprint'], first['item']['fingerprint'])

    def test_migrate_old_work_table_adds_delivery_columns(self):
        legacy = sqlite3.connect(':memory:')
        legacy.execute('CREATE TABLE work_items (id TEXT PRIMARY KEY, pending INTEGER)')
        work.migrate(legacy)
        work.migrate(legacy)
        columns = {row[1] for row in legacy.execute('PRAGMA table_info(work_items)')}
        self.assertTrue({'inflight_fingerprint', 'inflight_payload', 'attempt', 'attempted_at'} <= columns)
        legacy.close()

    def test_explicit_remove_and_assignment_disappearance(self):
        work.add(self.conn, self.item(3)['html_url'])
        work.remove(self.conn, 'cryptoadvance/specter-desktop#3')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM work_items').fetchone()[0], 0)
        with self.assertRaises(ValueError):
            work.remove(self.conn, 'cryptoadvance/specter-desktop#3')
        assigned = [self.item(5)]
        def fetch(ep):
            return {'total_count': len(assigned), 'incomplete_results': False, 'items': assigned} if ep.startswith('search/') else self.item(5)
        self.assertTrue(work.monitor(self.conn, fetch)['wake'])
        assigned.clear()
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])
        self.assertEqual(self.conn.execute("SELECT state FROM work_items WHERE id='cryptoadvance/specter-desktop#5'").fetchone()[0], 'done')
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])

    def test_ack_then_new_active_step_wakes_again_once(self):
        work.add(self.conn, self.item(10)['html_url'], 'act')
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(10)
        first = work.monitor(self.conn, fetch)
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        work.set_state(self.conn, first['item']['id'], 'active', next_action='Compare two Windows builds')
        second = work.monitor(self.conn, fetch)
        self.assertTrue(second['wake'])
        self.assertEqual(second['item']['next_action'], 'Compare two Windows builds')
        work.ack(self.conn, second['item']['id'], second['item']['fingerprint'])
        self.assertFalse(work.monitor(self.conn, fetch)['wake'])

    def test_unacked_inflight_is_silent_before_retry(self):
        work.add(self.conn, self.item(11)['html_url'], 'act')
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(11)
        self.assertTrue(work.monitor(self.conn, fetch, now=start)['wake'])
        self.assertEqual(work.monitor(self.conn, fetch, now=start + timedelta(hours=1)), {'wake': False, 'item': None})
        retry = work.monitor(self.conn, fetch, now=start + timedelta(hours=24))
        self.assertTrue(retry['wake'])
        self.assertEqual(retry['item']['attempt'], 2)

    def test_unacked_item_does_not_starve_other_ready_item(self):
        work.add(self.conn, self.item(12)['html_url'], 'act')
        work.add(self.conn, self.item(13)['html_url'], 'act')
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(int(ep.rsplit('/', 1)[1]))
        self.assertEqual(work.monitor(self.conn, fetch, now=start)['item']['id'], 'cryptoadvance/specter-desktop#12')
        self.assertEqual(work.monitor(self.conn, fetch, now=start + timedelta(hours=1))['item']['id'], 'cryptoadvance/specter-desktop#13')

    def test_blocked_item_wakes_once_on_due_recheck(self):
        work.add(self.conn, self.item(14)['html_url'], 'act')
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(14)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        first = work.monitor(self.conn, fetch, now=start)
        work.set_state(self.conn, first['item']['id'], 'blocked', blocker_trigger='review arrives', recheck_at='2026-01-08T00:00:00Z')
        work.ack(self.conn, first['item']['id'], first['item']['fingerprint'])
        self.assertFalse(work.monitor(self.conn, fetch, now=start + timedelta(days=6))['wake'])
        due = work.monitor(self.conn, fetch, now=start + timedelta(days=7))
        self.assertTrue(due['wake'])
        self.assertEqual(due['item']['state'], 'blocked')
        work.ack(self.conn, due['item']['id'], due['item']['fingerprint'])
        self.assertFalse(work.monitor(self.conn, fetch, now=start + timedelta(days=8))['wake'])
        self.assertIsNone(self.conn.execute('SELECT recheck_at FROM work_items').fetchone()[0])

    def test_failed_later_observation_does_not_partially_update_first(self):
        work.add(self.conn, self.item(1)['html_url'])
        work.add(self.conn, self.item(2)['html_url'])
        def fetch(ep):
            if ep.startswith('search/'):
                return {'total_count': 0, 'incomplete_results': False, 'items': []}
            if ep.endswith('/2'):
                raise RuntimeError('second read failed')
            return self.item(1)
        with self.assertRaises(RuntimeError):
            work.monitor(self.conn, fetch)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM work_items WHERE last_check IS NOT NULL').fetchone()[0], 0)

    def test_cli_migrates_existing_db_and_reports_json(self):
        env = dict(os.environ, ARGUS_DB=str(self.db))
        result = subprocess.run([sys.executable, str(ROOT / 'bin/argus'), 'work', 'add',
                                 self.item(4)['html_url'], '--mode', 'watch'], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([sys.executable, str(ROOT / 'bin/argus'), 'work', 'list'], env=env, text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout)[0]['mode'], 'watch')

    def test_cli_ack_and_remove(self):
        url = self.item(6)['html_url']
        work.add(self.conn, url)
        fetch = lambda ep: {'total_count': 0, 'incomplete_results': False, 'items': []} if ep.startswith('search/') else self.item(6)
        emitted = work.monitor(self.conn, fetch)['item']
        env = dict(os.environ, ARGUS_DB=str(self.db))
        def cli(*args):
            return subprocess.run([sys.executable, str(ROOT / 'bin/argus'), 'work', *args], env=env, text=True, capture_output=True)
        bad = cli('ack', emitted['id'], 'wrong')
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(self.conn.execute('SELECT pending FROM work_items WHERE id=?', (emitted['id'],)).fetchone()[0], 1)
        ok = cli('ack', emitted['id'], emitted['fingerprint'])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self.conn.execute('SELECT delivered_fingerprint FROM work_items WHERE id=?', (emitted['id'],)).fetchone()[0], emitted['fingerprint'])
        gone = cli('remove', emitted['id'])
        self.assertEqual(gone.returncode, 0, gone.stderr)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM work_items').fetchone()[0], 0)
