"""Notification lease lifecycle across independent CLI invocations/connections."""
import importlib.util
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'bin' / 'argus'
SCHEMA = ROOT / 'lib' / 'schema.sql'


class NotificationLeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'argus.db'
        self.conn = sqlite3.connect(self.db)
        self.conn.executescript(SCHEMA.read_text())
        self.conn.execute("INSERT INTO notifications (id,title,repo_id,reason,seen_at) VALUES ('n12345678','review','owner/repo','subscribed','2000-01-01T00:00:00')")
        self.conn.commit()
        self.addCleanup(self.conn.close)

    def run_cli(self, *args, ok=True):
        p = subprocess.run([sys.executable, str(CLI), *args], env={**os.environ, 'ARGUS_DB': str(self.db)}, capture_output=True, text=True)
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        else:
            self.assertNotEqual(p.returncode, 0, p.stderr + p.stdout)
        return p.stdout + p.stderr

    def row(self):
        return self.conn.execute('SELECT processing, lease_token, lease_expires_at, acted_at, dismissed, reason FROM notifications').fetchone()

    def test_claim_contention_and_owned_finalize_releases_atomically(self):
        token = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        self.assertTrue(token)
        self.run_cli('notif', 'lock', 'n123', ok=False)
        self.run_cli('notif', 'act', 'n123', 'reviewed', '--token', 'wrong', ok=False)
        self.assertEqual(self.row()[3], None)
        self.run_cli('notif', 'act', 'n123', 'reviewed', '--token', token)
        self.assertEqual(self.row()[0], 0)
        self.assertEqual(self.row()[1], None)
        self.assertIsNotNone(self.row()[3])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM activity_log').fetchone()[0], 1)

    def test_expired_claim_reclaimed_and_stale_worker_fenced(self):
        old = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        self.conn.execute("UPDATE notifications SET lease_expires_at='2000-01-01T00:00:00+00:00'")
        self.conn.commit()
        self.assertIn('n1234567', self.run_cli('notif', 'list', '--pending'))
        new = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        self.assertNotEqual(old, new)
        self.run_cli('notif', 'dismiss', 'n123', 'done', '--token', old, ok=False)
        self.run_cli('notif', 'unlock', 'n123', '--token', old, ok=False)
        self.run_cli('notif', 'act', 'n123', 'reviewed', ok=False)
        self.assertEqual(self.row()[0], 1)
        self.run_cli('notif', 'dismiss', 'n123', 'done', '--token', new)
        self.assertEqual(self.row()[0], 0)
        self.assertEqual(self.row()[4], 1)

    def test_unfinished_unlock_and_legacy_lock_require_explicit_recovery(self):
        token = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        self.run_cli('notif', 'unlock', 'n123', '--token', token)
        self.assertIn('n1234567', self.run_cli('notif', 'list', '--pending'))
        self.conn.execute('UPDATE notifications SET processing=1, lease_token=NULL, lease_expires_at=NULL')
        self.conn.commit()
        self.assertIn('legacy', self.run_cli('notif', 'list', '--pending').lower())
        self.run_cli('notif', 'lock', 'n123', ok=False)
        self.run_cli('notif', 'act', 'n123', 'reviewed', ok=False)
        self.run_cli('notif', 'unlock', 'n123', ok=False)
        self.run_cli('notif', 'unlock', 'n123', '--recover-legacy')
        self.assertIn('n1234567', self.run_cli('notif', 'list', '--pending'))

    def test_new_reason_during_claim_preserves_event_and_fences_old_action(self):
        token = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        self.conn.execute("UPDATE notifications SET reason='mention', dismissed=0, acted_at=NULL")
        self.conn.commit()
        self.run_cli('notif', 'act', 'n123', 'reviewed', '--token', token, ok=False)
        self.assertEqual(self.row()[3], None)
        self.run_cli('notif', 'unlock', 'n123', '--token', token)
        self.assertIn('n1234567', self.run_cli('notif', 'list', '--pending'))

    def test_legacy_schema_migrates_without_releasing_existing_processing(self):
        self.conn.execute('DROP TABLE notifications')
        self.conn.execute('CREATE TABLE notifications (id TEXT PRIMARY KEY, title TEXT, reason TEXT, dismissed INTEGER DEFAULT 0, acted_at TEXT, processing INTEGER DEFAULT 0, seen_at TEXT, repo_id TEXT, url TEXT, filter_reason TEXT, is_own_pr INTEGER, ci_status TEXT, tags TEXT)')
        self.conn.execute("INSERT INTO notifications (id,title,reason,dismissed,acted_at,processing,seen_at) VALUES ('n12345678','review','mention',0,NULL,1,'2000-01-01')")
        self.conn.commit()
        output = self.run_cli('notif', 'list', '--pending')
        self.assertIn('legacy', output.lower())
        self.assertEqual(self.row()[0], 1)

    def test_two_processes_contend_for_one_claim(self):
        env = {**os.environ, 'ARGUS_DB': str(self.db)}
        processes = [subprocess.Popen([sys.executable, str(CLI), 'notif', 'lock', 'n123'],
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        results = []
        for p in processes:
            out, err = p.communicate()
            results.append((p.returncode, out, err))
        self.assertEqual(sorted(r[0] == 0 for r in results), [False, True], results)
        self.assertEqual(self.row()[0], 1)

    def test_pull_new_mention_preserves_live_claim_but_requires_fresh_review(self):
        loader = SourceFileLoader('argus_lease_pull', str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        token = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        notif = dict(id='n12345678', repo_id='owner/repo', reason='mention',
                     title='review', url='https://example.test/1', type='pullrequest')
        with patch.object(cli, 'get_db_path', return_value=self.db), \
             patch.object(cli, 'fetch_notifications', return_value=[notif]), \
             patch('builtins.print'):
            cli.cmd_notif_pull(SimpleNamespace(backend='tea', no_filter=False, dry_run=False))
        self.assertEqual(self.row()[0], 1)
        self.assertEqual(self.row()[5], 'mention')
        self.run_cli('notif', 'dismiss', 'n123', 'done', '--token', token, ok=False)
        self.run_cli('notif', 'unlock', 'n123', '--token', token)
        self.assertIn('n1234567', self.run_cli('notif', 'list', '--pending'))

    def test_reason_aba_cannot_restore_old_claim(self):
        loader = SourceFileLoader('argus_lease_aba', str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        token = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        event = dict(id='n12345678', repo_id='owner/repo', reason='mention',
                     title='review', url='https://example.test/1', type='pullrequest')
        with patch.object(cli, 'get_db_path', return_value=self.db), \
             patch.object(cli, 'fetch_notifications', return_value=[event]), \
             patch('builtins.print'):
            cli.cmd_notif_pull(SimpleNamespace(backend='tea', no_filter=False, dry_run=False))
            event['reason'] = 'subscribed'
            cli.cmd_notif_pull(SimpleNamespace(backend='tea', no_filter=False, dry_run=False))
        self.run_cli('notif', 'act', 'n123', 'reviewed', '--token', token, ok=False)
        self.assertIsNone(self.row()[3])

    def test_old_schema_without_processing_migrates_on_list_and_status(self):
        self.conn.execute('DROP TABLE notifications')
        self.conn.execute('CREATE TABLE notifications (id TEXT PRIMARY KEY, title TEXT, reason TEXT, dismissed INTEGER DEFAULT 0, acted_at TEXT, seen_at TEXT, repo_id TEXT, url TEXT, filter_reason TEXT, is_own_pr INTEGER, ci_status TEXT, tags TEXT)')
        self.conn.execute("INSERT INTO notifications (id,title,reason,dismissed,acted_at,seen_at) VALUES ('n12345678','review','mention',0,NULL,'2000-01-01')")
        self.conn.commit()
        self.assertIn('n1234567', self.run_cli('notif', 'list', '--pending'))
        self.assertIn('Pending notifications:', self.run_cli('status'))

    def test_audit_does_not_escalate_active_claim_as_stale(self):
        self.run_cli('notif', 'lock', 'n123')
        output = self.run_cli('notif', 'audit', '--stale-hours', '1')
        self.assertIn('No stale notifications', output)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM escalations').fetchone()[0], 0)

    def test_expired_unreclaimed_token_cannot_finalize_and_is_diagnosed(self):
        token = self.run_cli('notif', 'lock', 'n123').strip().split('token=')[-1]
        self.conn.execute("UPDATE notifications SET lease_expires_at='2000-01-01T00:00:00+00:00'")
        self.conn.commit()
        self.run_cli('notif', 'act', 'n123', 'reviewed', '--token', token, ok=False)
        self.run_cli('notif', 'dismiss', 'n123', 'done', ok=False)
        self.assertIn('Expired lease', self.run_cli('notif', 'audit', '--stale-hours', '1'))
        self.assertIn('Expired leases:         1', self.run_cli('status'))
        self.assertEqual(self.row()[3], None)


if __name__ == '__main__':
    unittest.main()
