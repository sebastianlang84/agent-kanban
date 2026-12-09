"""Guard approval tracking and read-only approval hints."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock
from test_setup import load_kb as load_kb_module


class GuardBoard(unittest.TestCase):
    """The real guard with an in-memory board, without CLI or host access."""

    def setUp(self):
        self.kb = load_kb_module()
        self.conn = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.execute('PRAGMA foreign_keys=ON')
        patches = contextlib.ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(unittest.mock.patch.object(
            self.kb, 'host_installation', return_value='aaaaaaaaaaaaaaaa'))
        patches.enter_context(unittest.mock.patch.object(self.kb, 'connect', return_value=self.conn))
        patches.enter_context(unittest.mock.patch.object(
            self.kb, 'now', return_value='2026-11-05T12:00:00Z'))
        patches.enter_context(unittest.mock.patch.dict(os.environ, PI_SUBAGENT_DEPTH='0'))
        self.errors = patches.enter_context(unittest.mock.patch.object(self.kb, 'log_hook_error'))
        self.kb.migrate(self.conn)
        self.me = self.kb.insert_harness_session(
            self.conn, 'aaaaaaaaaaaaaaaa', 'claude', 'cc-1', 'agent', '')[0]
        self.other = self.kb.insert_harness_session(
            self.conn, 'aaaaaaaaaaaaaaaa', 'claude', 'cc-2', 'agent', '')[0]

    def request(self, status='todo', opener=None, kind='request', to='curator',
                labels='approval', reply=True):
        t = self.kb.now()
        tid = self.conn.execute(
            'INSERT INTO ticket (type, title, status, addressee, opener, labels, created,'
            ' updated, last_activity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (kind, 'publish change', status, to, opener or self.me, labels, t, t, t)).lastrowid
        if reply:
            self.kb.add_note(self.conn, tid, self.other, 'reply', 'curator: approved')
        return tid

    def guard(self, command='git commit -m fix', hsid='cc-1', harness='claude'):
        data = json.dumps({'session_id': hsid, 'tool_name': 'Bash',
                           'tool_input': {'command': command}})
        out = io.StringIO()
        before = self.conn.total_changes
        with unittest.mock.patch.object(sys, 'stdin', io.StringIO(data)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(self.kb.hook_main(['guard', '--harness', harness]), 0)
        self.errors.assert_not_called()
        self.assertEqual(self.conn.total_changes, before)  # the guard remains read only
        return out.getvalue()


class GuardApprovalHookTest(GuardBoard):

    def test_own_answered_open_approval_counts_as_held_work(self):
        self.request()
        self.assertEqual(self.guard(), '')

    def test_just_closed_answered_approval_counts_as_held_work(self):
        tid = self.request(status='done')
        self.kb.add_note(self.conn, tid, self.me, 'close', 'done', t='2026-11-05T11:00:00Z')
        for command in ('git commit -m fix', 'git merge feature/x', 'git push',
                        'docker compose up -d'):
            with self.subTest(command=command):
                self.assertEqual(self.guard(command), '')

    def test_request_must_be_own_answered_approval_to_curator(self):
        cases = [
            ('unanswered', {'reply': False}, False),
            ('same-name sibling opener', {'opener': self.other}, False),
            ('task', {'kind': 'task'}, False),
            ('other addressee', {'to': 'agent'}, False),
            ('no label', {'labels': ''}, False),
            ('label substring', {'labels': 'approvals'}, False),
            ('multiple labels', {'labels': 'release,approval,review'}, True),
            ('doing request', {'status': 'doing'}, True),
            ('blocked request', {'status': 'blocked'}, True),
            ('abandoned request', {'status': 'abandoned'}, False),
            ('closed without close note', {'status': 'done'}, False),
        ]
        for index, (name, options, held) in enumerate(cases):
            with self.subTest(case=name):
                hsid = 'case-%d' % index
                self.me = self.kb.insert_harness_session(
                    self.conn, 'aaaaaaaaaaaaaaaa', 'claude', hsid, 'agent', '')[0]
                self.request(**options)
                out = self.guard(hsid=hsid)
                if held:
                    self.assertEqual(out, '')
                else:
                    self.assertIn('not blocking', out)
                    self.assertIn('own answered approval request', out)

    def test_old_close_is_not_extended_by_later_activity(self):
        tid = self.request(status='done')
        self.kb.add_note(self.conn, tid, self.me, 'close', 'done', t='2026-11-05T10:59:59Z')
        self.kb.add_note(self.conn, tid, self.me, 'comment', 'follow-up')
        self.conn.execute('UPDATE ticket SET updated=? WHERE id=?', (self.kb.now(), tid))
        self.assertIn('git commit', self.guard())

    def test_recent_close_without_reply_still_warns(self):
        tid = self.request(status='done', reply=False)
        self.kb.add_note(self.conn, tid, self.me, 'close', 'done')
        self.assertIn('git commit', self.guard())

    def test_abandoned_request_with_recent_close_still_warns(self):
        tid = self.request(status='abandoned')
        self.kb.add_note(self.conn, tid, self.me, 'close', 'done')
        self.assertIn('git commit', self.guard())

    def test_reopen_requires_a_fresh_reply_and_close(self):
        tid = self.request(status='done')
        self.kb.add_note(self.conn, tid, self.me, 'close', 'done')
        self.conn.execute('UPDATE ticket SET status=?, reopened=(SELECT max(id) FROM note)'
                          ' WHERE id=?', ('todo', tid))
        self.assertIn('git commit', self.guard())
        self.kb.add_note(self.conn, tid, self.other, 'reply', 'curator: approved again')
        self.assertEqual(self.guard(), '')
        self.conn.execute("UPDATE ticket SET status='done' WHERE id=?", (tid,))
        self.assertIn('git commit', self.guard())  # the earlier close is from the old lifecycle
        self.kb.add_note(self.conn, tid, self.me, 'close', 'done again')
        self.assertEqual(self.guard(), '')

    def test_assigned_doing_and_blocked_tasks_still_count(self):
        tid = self.request(kind='task', reply=False, labels='', to=None)
        for status in ('todo', 'doing', 'blocked', 'done', 'abandoned'):
            with self.subTest(status=status):
                self.conn.execute('UPDATE ticket SET status=?, assignee=? WHERE id=?',
                                  (status, self.me, tid))
                out = self.guard()
                if status in ('doing', 'blocked'):
                    self.assertEqual(out, '')
                else:
                    self.assertIn('not blocking', out)

    def test_harness_and_guest_installation_identity(self):
        codex = self.kb.insert_harness_session(
            self.conn, 'aaaaaaaaaaaaaaaa', 'codex', 'cc-1', 'agent', '')[0]
        self.request(opener=codex)
        self.assertEqual(self.guard(harness='codex'), '')
        self.assertIn('git commit', self.guard())
        guest = self.kb.insert_harness_session(
            self.conn, 'bbbbbbbbbbbbbbbb', 'claude', 'cc-1', 'agent', '')[0]
        with unittest.mock.patch.object(self.kb, 'GUEST', {'inst': 'bbbbbbbbbbbbbbbb'}):
            self.assertIn('git commit', self.guard())
            self.request(opener=guest)
            self.assertEqual(self.guard(), '')
        self.assertIn('git commit', self.guard())

    def test_unknown_session_and_unguarded_commands_stay_silent(self):
        self.assertEqual(self.guard(hsid='unknown'), '')
        self.kb.connect.reset_mock()
        for command in ('git status', 'echo "git push"', 'git merge-base main HEAD'):
            self.assertEqual(self.guard(command), '')
        self.kb.connect.assert_not_called()

    def test_database_error_stays_nonblocking(self):
        self.kb.connect.side_effect = sqlite3.OperationalError('busy')
        with unittest.mock.patch.object(sys, 'stdin', io.StringIO('')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.kb.hook_main([
                'guard', '--harness', 'claude', '--id', 'cc-1', '--source', 'git commit']), 0)
        self.assertEqual(out.getvalue(), '')
        self.errors.assert_called_once()



class GuardBlockTest(GuardBoard):
    """KB_GUARD_BLOCK in the host config turns git push into a denial without a bound approval."""

    def setUp(self):
        super().setUp()
        import shutil
        import subprocess
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix='kb-guard-block-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, 'blockedrepo')

        def git(*a, cwd=None):
            subprocess.run(['git', '-C', cwd or self.repo, '-c', 'user.name=t',
                            '-c', 'user.email=t@t'] + list(a),
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.git = git
        os.makedirs(self.repo)
        self.git('init', '-q', '-b', 'main')
        with open(os.path.join(self.repo, 'f'), 'w') as f:
            f.write('one\n')
        self.git('add', 'f')
        self.git('commit', '-q', '-m', 'one')
        self.config = os.path.join(self.tmp, 'xdg')
        os.makedirs(os.path.join(self.config, 'agent-kanban'))
        env = unittest.mock.patch.dict(os.environ, XDG_CONFIG_HOME=self.config)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('KB_GUARD_BLOCK', None)
        self.set_block('other, blockedrepo')

    def set_block(self, value):
        with open(os.path.join(self.config, 'agent-kanban', 'config'), 'w') as f:
            f.write('KB_GUARD_BLOCK=%s\n' % value)

    def bound(self, opener=None, approve=True, commit=None, where=None):
        """An approval request to curator bound to the code state of where (the repo)."""
        tid = self.request(opener=opener, reply=False)
        state = self.kb.code_state(where or self.repo) if commit is None else commit
        self.conn.execute('UPDATE ticket SET commit_sha=? WHERE id=?', (state, tid))
        if approve:
            rev = self.kb.ticket_rev(self.conn, tid)
            self.kb.add_note(self.conn, tid, self.other, 'reply', 'curator: approved')
            note = self.conn.execute('SELECT max(id) FROM note').fetchone()[0]
            self.conn.execute(
                'INSERT INTO decision (ticket_id, verdict, rev, note_id, author, time, scope)'
                " VALUES (?, 'approve', ?, ?, ?, ?, ?)",
                (tid, rev, note, self.other, self.kb.now(),
                 self.kb.restore_generation(self.conn)))
        return tid

    def push(self, command='git push origin HEAD:main', harness='claude', cwd=None,
             hsid='cc-1'):
        data = json.dumps({'session_id': hsid, 'tool_name': 'Bash', 'cwd': cwd or self.repo,
                           'tool_input': {'command': command}})
        out = io.StringIO()
        before = self.conn.total_changes
        with unittest.mock.patch.object(sys, 'stdin', io.StringIO(data)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(self.kb.hook_main(['guard', '--harness', harness]), 0)
        self.assertEqual(self.conn.total_changes, before)  # the guard remains read only
        return out.getvalue()

    def assert_denied(self, out, text='no open approval request'):
        self.assertEqual(json.loads(out), {'hookSpecificOutput': {
            'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
            'permissionDecisionReason': unittest.mock.ANY}})
        self.assertIn('git push blocked in blockedrepo', out)
        self.assertIn(text, out)

    def test_push_without_approval_is_denied_in_claude_and_codex(self):
        self.assert_denied(self.push())
        self.kb.insert_harness_session(self.conn, 'aaaaaaaaaaaaaaaa', 'codex', 'cc-1', 'agent', '')
        self.assert_denied(self.push(harness='codex'))
        self.errors.assert_not_called()

    def test_held_ticket_alone_does_not_unlock_a_push(self):
        self.request(kind='task', reply=False, labels='', to=None, status='doing')
        self.conn.execute('UPDATE ticket SET assignee=?', (self.me,))
        self.assert_denied(self.push())
        self.assertEqual(self.push('git commit -m x'), '')  # other classes keep the old rule

    def test_bound_current_approval_allows_plain_pushes_of_head(self):
        self.bound()
        for command in ('git push origin HEAD:main', 'git push', 'git push -u origin main',
                        'git push -uq origin +HEAD:refs/heads/main', 'git push origin @',
                        'git push --force-with-lease=main origin main:main',
                        'cd %s && git push origin HEAD:main' % self.repo,
                        'git -C %s push origin HEAD' % self.repo):
            with self.subTest(command=command):
                self.assertEqual(self.push(command), '')
        self.errors.assert_not_called()

    def test_push_that_may_send_other_commits_is_denied(self):
        self.bound()
        self.git('branch', 'other')
        for command in ('git push origin other', 'git push origin other:main',
                        'git push --all origin', 'git push --mirror origin',
                        'git push --tags origin', 'git push --follow-tags origin main',
                        'git push origin main other', 'git push origin $REF',
                        'git push origin :main', 'git -c remote.origin.push=x push',
                        'GIT_DIR=/x git push', 'git --git-dir=/x push origin HEAD'):
            with self.subTest(command=command):
                self.assert_denied(self.push(command), 'kb checks only a push of HEAD')

    def test_matching_push_config_makes_a_bare_push_uncheckable(self):
        self.bound()
        self.git('config', 'push.default', 'matching')
        self.assert_denied(self.push('git push'), 'kb checks only')
        self.assertEqual(self.push('git push origin HEAD:main'), '')

    def test_push_runs_where_cd_and_dash_c_point(self):
        wt = os.path.join(self.tmp, 'wt')
        self.git('worktree', 'add', '-q', '-b', 'feature', wt)
        with open(os.path.join(wt, 'f'), 'a') as f:
            f.write('feature\n')
        self.git('commit', '-q', '-am', 'feature', cwd=wt)
        self.bound(where=wt)  # approved in the linked worktree
        self.assertEqual(self.push('cd %s && git push origin HEAD:main' % wt), '')
        self.assertEqual(self.push('git -C ../wt push origin feature:main'), '')
        self.assert_denied(self.push('git push origin HEAD:main'))  # main checkout's HEAD
        self.assert_denied(self.push('cd .. && cd blockedrepo && git push'))
        self.assertEqual(self.push('git push origin HEAD:main', cwd=wt), '')

    def test_push_in_an_unknown_place_is_denied(self):
        self.bound()
        for command in ('cd "$DIR" && git push origin HEAD:main', 'cd - && git push',
                        'pushd x && git push', 'x=$(git push origin HEAD:main)',
                        'cat <<EOF\n$(git push)\nEOF', 'git -C "$D" push'):
            with self.subTest(command=command):
                self.assert_denied(self.push(command), 'cannot tell where')

    def test_listed_repo_reached_from_an_unlisted_cwd_is_checked(self):
        outside = os.path.join(self.tmp, 'outside')
        os.makedirs(outside)
        self.assert_denied(self.push('git -C %s push' % self.repo, cwd=outside))
        self.assert_denied(self.push('cd %s; git push' % self.repo, cwd=outside))
        self.assertIn('not blocking', self.push('git push', cwd=outside))
        self.assertIn('not blocking', self.push('git push', cwd=os.path.join(self.tmp, 'gone')))

    def test_changed_code_unbound_unapproved_closed_or_foreign_approval_is_denied(self):
        cases = {
            'unapproved': lambda: self.bound(approve=False),
            'unbound': lambda: self.bound(commit=''),
            'other name': lambda: self.bound(opener=self.kb.insert_harness_session(
                self.conn, 'aaaaaaaaaaaaaaaa', 'claude', 'cc-x', 'stranger', '')[0]),
            'closed': lambda: self.conn.execute(
                "UPDATE ticket SET status='done' WHERE id=?", (self.bound(),)),
        }
        for name, make in cases.items():
            with self.subTest(case=name):
                make()
                self.assert_denied(self.push())

    def test_restore_generation_change_voids_the_approval(self):
        self.bound()
        with unittest.mock.patch.object(self.kb, 'restore_generation', return_value='other'):
            self.assert_denied(self.push())

    def test_same_name_session_after_restart_may_push(self):
        self.bound(opener=self.other)  # self.other is named 'agent' as well
        self.assertEqual(self.push(), '')

    def test_new_commit_amend_rebase_or_uncommitted_change_voids_the_approval(self):
        for change in ('commit', 'amend', 'rebase', 'dirty'):
            with self.subTest(change=change):
                self.bound()
                self.assertEqual(self.push(), '')
                with open(os.path.join(self.repo, change), 'w') as f:
                    f.write(change + '\n')
                if change == 'rebase':
                    self.git('add', change)
                    self.git('commit', '-q', '-m', 'base')
                    self.git('checkout', '-q', '-b', 'side', 'HEAD~1')
                    self.git('rebase', '-q', 'main')
                    self.git('checkout', '-q', 'main')
                    self.git('reset', '-q', '--hard', 'side')
                elif change != 'dirty':
                    self.git('add', change)
                    self.git('commit', '-q', *(['--amend'] if change == 'amend' else []),
                             '-m', change)
                self.assert_denied(self.push())
                self.git('add', '-A')
                self.git('commit', '-q', '--allow-empty', '-m', 'clean ' + change)

    def test_note_after_approval_voids_it(self):
        tid = self.bound()
        self.kb.add_note(self.conn, tid, self.me, 'comment', 'later')
        self.assert_denied(self.push())

    def test_switch_off_or_from_environment_only_warns(self):
        for value, env in (('other', None), ('', 'blockedrepo')):
            with self.subTest(config=value, env=env):
                self.set_block(value)
                with unittest.mock.patch.dict(os.environ, KB_GUARD_BLOCK=env or ''):
                    out = self.push()
                self.assertIn('not blocking', out)
                self.assertNotIn('permissionDecision', out)

    def test_guest_keeps_the_warning(self):
        self.kb.insert_harness_session(self.conn, 'bbbbbbbbbbbbbbbb', 'claude', 'cc-1', 'agent', '')
        with unittest.mock.patch.object(self.kb, 'GUEST', {'inst': 'bbbbbbbbbbbbbbbb'}):
            out = self.push()
        self.assertIn('not blocking', out)

    def test_own_error_or_timeout_never_blocks_and_is_logged(self):
        self.bound()
        with unittest.mock.patch.object(self.kb, 'code_state', side_effect=OSError('git gone')):
            self.assertEqual(self.push(), '')
        self.assertEqual(self.errors.call_count, 1)
        with unittest.mock.patch.object(self.kb, 'GUARD_BLOCK_BUDGET', 0.0):
            self.assertEqual(self.push(), '')
        self.assertEqual(self.errors.call_count, 2)
        self.assertIsInstance(self.errors.call_args[0][1], TimeoutError)

    def test_push_after_another_command_in_the_same_call_is_denied(self):
        self.bound()
        for command in ('git add -A && git commit -m fix && git push origin HEAD:main',
                        'git commit -m fix\ngit push origin HEAD:main',
                        'git merge x && git push', 'git pull --rebase && git push',
                        'git checkout other && git push origin HEAD:main',
                        'make; git push', 'export GIT_DIR=/x; git push',
                        '(cd /tmp && make); git push origin HEAD:main',
                        'GIT_DIR=/x; git push'):
            with self.subTest(command=command):
                self.assert_denied(self.push(command), 'run as its own command')

    def test_cd_inside_a_subshell_does_not_move_the_push(self):
        self.bound()
        self.assertEqual(self.push('(cd /tmp); git push origin HEAD:main'), '')
        self.assertEqual(self.push('git push origin HEAD:main && git push origin HEAD:x'), '')
        self.assertEqual(self.push('git commit -m "push the fix"'), '')  # held approval

    def test_unknown_tree_state_never_matches(self):
        state = self.kb.code_state(self.repo)
        self.bound(commit=state + '+unknown')
        with unittest.mock.patch.object(self.kb, 'code_state', return_value=state + '+unknown'):
            self.assert_denied(self.push())

    def test_head_mismatch_denies_without_building_the_tree(self):
        self.bound(commit='a' * 40)
        with unittest.mock.patch.object(self.kb, 'code_state') as state:
            self.assert_denied(self.push())
        state.assert_not_called()

    def test_push_after_a_multi_line_commit_message_is_denied(self):
        self.bound()
        for command in ('git add -A && git commit -m "$(cat <<\'EOF\'\nFix: don\'t (re)push\n'
                        '\nBody\nEOF\n)" && git push origin HEAD:main',
                        'git commit -m "Title\n\nBody" && git push',
                        'x=$(git commit -m a && git push origin HEAD:main)'):
            with self.subTest(command=command):
                self.assert_denied(self.push(command), 'cannot tell')

    def test_multi_line_commit_without_push_keeps_the_old_rule(self):
        self.bound()
        command = 'git commit -m "$(cat <<\'EOF\'\nFix the guard\nEOF\n)"'
        self.assertEqual(self.push(command), '')  # held approval: no warning, no denial

    def test_push_after_any_multi_line_quote_is_denied(self):
        self.bound()
        for command in ('kb note 902 "done:\n- fixed x" && git push origin HEAD:main',
                        "printf 'a\nb' > f && git push"):
            with self.subTest(command=command):
                self.assert_denied(self.push(command), 'cannot tell')

    def test_commit_message_about_pushes_is_not_a_push(self):
        command = ('git commit -m "$(cat <<\'EOF\'\nguard: deny git push without approval\n'
                   'EOF\n)"')
        self.assertIn('not blocking', self.push(command))  # the old warning, no denial
        self.assertNotIn('permissionDecision', self.push('kb note 1 "a\ngit push is fine"'))

    def test_cd_into_a_missing_directory_checks_the_cwd(self):
        self.assert_denied(self.push('cd biuld; git push origin HEAD:main'), 'cannot tell')

    def test_timeout_without_approval_fails_open_and_is_logged(self):
        with unittest.mock.patch.object(self.kb, 'GUARD_BLOCK_BUDGET', 0.0):
            self.assertEqual(self.push(), '')
        self.assertIsInstance(self.errors.call_args[0][1], TimeoutError)

    def test_push_before_a_multi_line_quote_on_the_same_line_is_checked(self):
        pr = ('git push -u origin HEAD:main && gh pr create --title "x" --body "$(cat <<\'EOF\'\n'
              'Summary\nEOF\n)"')
        note = 'git push origin HEAD:main && kb note 902 "pushed:\n- done"'
        for command in (pr, note):
            with self.subTest(command=command):
                self.assert_denied(self.push(command))
        self.bound()
        for command in (pr, note):
            with self.subTest(command=command, approved=True):
                self.assertEqual(self.push(command), '')

    def test_push_inside_a_multi_line_substitution_is_denied(self):
        self.bound()
        for command in ('out=$(git push origin HEAD:main 2>&1\n)',
                        'result=$(\n  git push origin HEAD:main 2>&1\n); echo "$result"'):
            with self.subTest(command=command):
                self.assert_denied(self.push(command), 'cannot tell')
