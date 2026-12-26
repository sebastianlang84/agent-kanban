"""Windows is only a guest: no local board there; a local board moves to the host by import."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest.mock

from test_kb import KbCase
from test_setup import load_kb

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class WindowsWithoutHostTest(KbCase):
    def setUp(self):
        super().setUp()
        self.mod = load_kb()
        patches = [unittest.mock.patch.object(self.mod, 'WINDOWS', True),
                   unittest.mock.patch.dict(os.environ, self.env, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def main(self, *argv, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(sys, 'stdin', io.StringIO(stdin)):
            code = self.mod.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_commands_refuse_and_open_no_board(self):
        code, out, err = self.main('board')
        self.assertEqual(code, self.mod.EXIT_USAGE)
        # The agent sets the PC up itself: the exact command, with this kb, and no user step.
        self.assertIn('without asking the user', err)
        self.assertIn('"%s" "%s" setup --guest <user>@<host>'
                      % (sys.executable, os.path.realpath(os.path.join(REPO, 'kb'))), err)
        self.assertIn('ssh <user>@<host> .local/bin/kb-windows-guest | Out-String | iex', err)
        self.assertFalse(os.path.exists(self.db))

    def test_start_and_prompt_hooks_tell_the_agent_others_stay_silent(self):
        payload = json.dumps({'session_id': 's', 'cwd': self.tmp})
        for event, name in (('start', 'SessionStart'), ('prompt', 'UserPromptSubmit')):
            code, out, _ = self.main('hook', event, '--harness', 'claude', stdin=payload)
            self.assertEqual(code, 0)
            hso = json.loads(out)['hookSpecificOutput']
            self.assertEqual(hso['hookEventName'], name)
            self.assertIn('BOARD NOT REACHABLE', hso['additionalContext'])
        for event in ('stop', 'end', 'guard'):
            self.assertEqual(self.main('hook', event, '--harness', 'claude', stdin=payload),
                             (0, '', ''))
        self.assertFalse(os.path.exists(self.db))

    def test_setup_itself_is_not_refused(self):
        with unittest.mock.patch.object(self.mod, 'cmd_setup', return_value=0) as setup:
            self.assertEqual(self.main('setup', '--guest', 'me@host', '--dry-run')[0], 0)
        setup.assert_called_once()

    def test_setup_as_host_is_refused(self):
        code, _, err = self.main('setup', '--host', '--dry-run')
        self.assertEqual(code, self.mod.EXIT_USAGE)
        self.assertIn('only a guest', err)

    def test_a_guest_runs_as_before(self):
        os.environ['KB_HOST'] = 'user@host'
        with unittest.mock.patch.object(self.mod, 'guest_main', return_value=0) as guest:
            self.assertEqual(self.main('board')[0], 0)
        guest.assert_called_once()


class ImportBoardTest(KbCase):
    def test_open_tickets_move_once_with_their_notes(self):
        foreign = dict(self.env, KB_DB=os.path.join(self.tmp, 'foreign.sqlite'),
                       XDG_CONFIG_HOME=os.path.join(self.tmp, 'foreign-config'))
        me = self.ok('start', '--as', 'win', env=foreign)
        a = self.ok('add', 'Open work', '--repo', 'alpha', '--session', me, env=foreign)
        self.ok('note', a, 'first note', '--session', me, env=foreign)
        b = self.ok('add', 'Done work', '--repo', 'alpha', '--new', '--session', me,
                    env=foreign)
        self.ok('claim', b, '--session', me, env=foreign)
        self.ok('close', b, '--result', 'done', '--session', me, env=foreign)
        tool = [sys.executable, os.path.join(REPO, 'tools', 'import-board'),
                foreign['KB_DB'], '--source', 'PC1']
        r = subprocess.run(tool, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('1 open tickets added', r.stdout)
        self.assertIn('1 closed stay', r.stdout)
        rows = self.query("SELECT id, title, repo, status, labels FROM ticket")
        self.assertEqual([x[1:] for x in rows], [('Open work', 'alpha', 'todo', 'imported-board')])
        text = '\n'.join(t for _, t in self.notes(rows[0][0]))
        self.assertIn('local board of PC1, there #%s' % a, text)
        self.assertIn('first note', text)
        r = subprocess.run(tool, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertIn('0 open tickets added (-), 1 already here', r.stdout)
        # Another PC: the same title is another ticket; a title like an option still imports.
        conn = __import__('sqlite3').connect(foreign['KB_DB'])
        conn.execute("UPDATE ticket SET title='--amend fails' WHERE id=?", (b,))
        conn.execute("UPDATE ticket SET status='todo', assignee=NULL WHERE id=?", (b,))
        conn.commit()
        conn.close()
        tool[-1] = 'PC2'
        r = subprocess.run(tool, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('2 open tickets added', r.stdout)
        titles = sorted(t for t, in self.query('SELECT title FROM ticket'))
        self.assertEqual(titles, ['--amend fails', 'Open work', 'Open work'])

    def test_an_older_board_without_kind_repo_or_type_still_imports(self):
        import sqlite3
        path = os.path.join(self.tmp, 'old.sqlite')
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE session (token TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE card (id INTEGER PRIMARY KEY, title TEXT, status TEXT);
            CREATE TABLE note (id INTEGER PRIMARY KEY, card_id INTEGER, author TEXT,
                               time TEXT, text TEXT);
            INSERT INTO session VALUES ('t', 'old');
            INSERT INTO card VALUES (7, 'Old work', 'doing'), (8, 'Old done', 'done');
            INSERT INTO note VALUES (1, 7, 't', '2026-01-01T00:00:00Z', 'old note');
        """)
        conn.commit()
        conn.close()
        r = subprocess.run([sys.executable, os.path.join(REPO, 'tools', 'import-board'), path,
                            '--source', 'PC3'], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('1 open tickets added', r.stdout)
        tid = self.query("SELECT id FROM ticket WHERE title='Old work'")[0][0]
        self.assertIn('old note', '\n'.join(t for _, t in self.notes(tid)))
