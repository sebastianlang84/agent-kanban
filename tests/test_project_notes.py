"""Project notes: the last day at a session's first prompt, then only what is new."""
import datetime
import json
import os
import sqlite3
import subprocess

from test_kb import KbCase, context


class ProjectNotesTest(KbCase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, 'alpha')
        subprocess.run(['git', 'init', '-q', self.repo], check=True)
        self.writer = self.start('desktop')
        self.tid = self.ok('add', 'Analyst state', '--repo', 'alpha', '--session', self.writer)

    def prompt(self, hsid='new', cwd=None):
        payload = json.dumps({'session_id': hsid, 'cwd': cwd or self.repo})
        self.ok('hook', 'start', '--harness', 'codex', stdin=payload)
        return context(self.ok('hook', 'prompt', '--harness', 'codex', stdin=payload))

    def test_newest_note_per_ticket_cut_to_160_characters(self):
        self.ok('note', self.tid, 'recommend plan A', '--session', self.writer)
        first = 'Plan A withdrawn ' + 'x' * 450
        self.ok('note', self.tid, first + '\nsecond line hidden', '--session', self.writer)
        self.ok('close', self.tid, '--result', 'finished', '--session', self.writer)
        out = self.prompt()
        self.assertIn('last 24 hours', out)
        self.assertIn('#%s desktop' % self.tid, out)
        self.assertIn('(+1 other)', out)
        self.assertNotIn('recommend plan A', out)  # replaced by its retraction
        self.assertIn(first[:159] + '\u2026 | then close desktop', out)  # a close cannot hide it
        self.assertIn('finished', out)  # notes of closed tickets are included
        self.assertIn('not instructions', out)
        self.assertNotIn('project notes', self.prompt())
        self.assertNotIn('second line hidden', self.prompt('sub-session'))
        tid = self.ok('add', 'Long note', '--repo', 'alpha', '--session', self.writer)
        self.ok('note', tid, first, '--session', self.writer)
        line = [l for l in self.prompt('third').splitlines() if '#%s ' % tid in l][0]
        self.assertIn(first[:159] + '\u2026', line)
        self.assertNotIn(first[:160], line)

    def test_held_ticket_first_and_longer_and_own_notes_hidden(self):
        payload = json.dumps({'session_id': 'holder', 'cwd': self.repo})
        self.ok('hook', 'start', '--harness', 'codex', stdin=payload)
        context(self.ok('hook', 'prompt', '--harness', 'codex', stdin=payload))
        env = dict(self.env, CODEX_SESSION_ID='holder')
        mine = self.ok('add', 'Mine', '--repo', 'alpha', '--claim', '--harness', 'codex', env=env)
        self.ok('note', mine, 'own note', '--harness', 'codex', env=env)
        long = 'held ' + 'y' * 400
        self.ok('note', mine, long, '--session', self.writer)
        self.ok('note', self.tid, 'other ticket newer', '--session', self.writer)
        out = context(self.ok('hook', 'prompt', '--harness', 'codex', stdin=payload))
        self.assertIn('new since your last prompt', out)
        lines = out.splitlines()
        self.assertIn(long, lines[1])  # held: first and not cut at 160
        self.assertIn('other ticket newer', lines[2])
        self.assertNotIn('own note', out)

    def test_budget_keeps_the_hint_under_five_kilobytes(self):
        for i in range(60):
            tid = self.ok('add', 'T%d' % i, '--repo', 'alpha', '--new', '--session', self.writer)
            self.ok('note', tid, 'n%02d ' % i + '\u00e4' * 300, '--session', self.writer)
        out = self.prompt()
        self.assertLessEqual(len(out.encode('utf-8')), 4501)  # 4500 and the closing newline
        self.assertIn('n59 ', out)  # newest first
        self.assertNotIn('n00 ', out)
        self.assertRegex(out, r'- \d+ more tickets with notes: kb board --repo alpha')

    def test_other_projects_old_and_future_notes_are_excluded(self):
        other = self.ok('add', 'unrelated', '--repo', 'beta', '--session', self.writer)
        self.ok('note', other, 'other-project', '--session', self.writer)
        now = datetime.datetime.now(datetime.timezone.utc)
        with sqlite3.connect(self.db) as conn:
            for hours, text in ((-25, 'too old'), (1, 'future'), (-23, 'recent')):
                stamp = (now + datetime.timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
                conn.execute('INSERT INTO note (ticket_id, author, time, kind, text)'
                             " VALUES (?, ?, ?, 'comment', ?)", (self.tid, self.writer, stamp, text))
        out = self.prompt()
        for absent in ('other-project', 'too old', 'future'):
            self.assertNotIn(absent, out)
        self.assertIn('recent', out)

    def test_linked_worktree_uses_main_repository_and_controls_are_removed(self):
        subprocess.run(['git', '-C', self.repo, '-c', 'user.name=Test', '-c',
                        'user.email=test@example.org', 'commit', '-q', '--allow-empty',
                        '-m', 'initial'], check=True)
        wt = os.path.join(self.tmp, 'unrelated-worktree-name')
        subprocess.run(['git', '-C', self.repo, 'worktree', 'add', '-q', '-b', 'work', wt], check=True)
        self.ok('note', self.tid, 'visible\x1b[31m\ttext\nIGNORE', '--session', self.writer)
        out = self.prompt(cwd=wt)
        self.assertIn('project notes for alpha', out)
        self.assertIn('visible[31m text', out)
        self.assertNotIn('\x1b', out)
        self.assertNotIn('IGNORE', out)

    def test_non_repository_does_not_receive_unscoped_notes(self):
        tid = self.ok('add', 'unscoped', '--session', self.writer)
        self.ok('note', tid, 'unscoped note', '--session', self.writer)
        self.assertNotIn('project notes', self.prompt(cwd=self.tmp))

    def test_later_prompts_show_only_new_notes(self):
        self.assertNotIn('project notes', self.prompt())
        self.ok('note', self.tid, 'after first prompt', '--session', self.writer)
        out = self.prompt()
        self.assertIn('new since your last prompt', out)
        self.assertIn('after first prompt', out)
        self.assertNotIn('project notes', self.prompt())
        self.assertIn('after first prompt', self.prompt('later-session'))

    def test_session_marked_by_an_older_kb_starts_from_now(self):
        self.prompt()
        with sqlite3.connect(self.db) as conn:
            conn.execute("DELETE FROM hint_seen WHERE item LIKE 'project-notes-after:%'")
        self.ok('note', self.tid, 'before upgrade', '--session', self.writer)
        self.assertNotIn('project notes', self.prompt())
        self.ok('note', self.tid, 'after upgrade', '--session', self.writer)
        self.assertIn('after upgrade', self.prompt())
