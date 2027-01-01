"""KB_CURATOR_FIELDS: phrases a new request to the curator must contain."""
import os

from test_guest import GuestCase

FIELDS = 'Empfehlung, Für dich ändert sich,'
GOOD = 'empfehlung: ja, weil X\nFÜR DICH ÄNDERT SICH: nichts\n---\ngit push'


class CuratorFieldsTest(GuestCase):
    def setUp(self):
        super().setUp()
        self.me = self.start('alice')

    def configure(self, value, name='KB_CURATOR_FIELDS'):
        path = os.path.join(self.home, '.config', 'agent-kanban', 'config')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'a', encoding='utf-8') as f:
            f.write('%s=%s\n' % (name, value))

    def add(self, *args, to='curator', env=None, session=None, stdin=''):
        return self.kb('add', 'Soll ich das tun?', '--new', '--type', 'request', '--to', to, *args,
                       '--session', session or self.me, env=env, stdin=stdin)

    def count(self):
        return self.query('SELECT count(*) FROM ticket')[0][0]

    def assert_filed(self, result, text):
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = self.query('SELECT t.type, t.addressee, n.text FROM ticket t JOIN note n'
                          ' ON n.ticket_id = t.id ORDER BY t.id DESC, n.id DESC LIMIT 1')
        self.assertEqual(tuple(rows[0]), ('request', 'curator', text))

    def test_without_the_host_setting_nothing_is_required(self):
        self.assertEqual(self.add().returncode, 0)
        self.configure(' , ')
        self.assertEqual(self.add(env=dict(self.env, KB_CURATOR_FIELDS='X')).returncode, 0)

    def test_a_request_without_the_phrases_files_nothing(self):
        self.configure(FIELDS)
        for args, missing in (((), 'Empfehlung, Für dich ändert sich'),
                              (('--note', 'Empfehlung: ja'), 'Für dich ändert sich'),
                              (('--label', 'approval', '--note', 'Für dich ändert sich: x'),
                               'Empfehlung')):
            with self.subTest(args=args):
                r = self.add(*args, env=dict(self.env, KB_CURATOR_FIELDS=''))
                self.assertEqual((r.returncode, r.stdout), (1, ''))
                self.assertIn('missing: %s. Nothing was filed.' % missing, r.stderr)
                self.assertIn('\nEmpfehlung: ...\nFür dich ändert sich: ...\n', r.stderr)
        self.assertEqual(self.count(), 0)

    def test_the_phrases_count_in_any_case_from_note_and_stdin(self):
        self.configure(FIELDS)
        prose = 'Meine Empfehlung ist ja. Und für dich ändert sich nichts.'
        self.assert_filed(self.add('--note', GOOD), GOOD)
        self.assert_filed(self.add('--stdin', stdin=prose), prose)

    def test_phrases_count_only_above_the_internal_line(self):
        self.configure(FIELDS)
        self.configure('Intern:', 'KB_CURATOR_INTERNAL')
        r = self.add('--note', 'Empfehlung: ja\n intern: git push\nFür dich ändert sich: x')
        self.assertEqual(r.returncode, 1)
        self.assertIn('missing: Für dich ändert sich.', r.stderr)
        self.assertIn('\nFür dich ändert sich: ...\nIntern: <technical details>', r.stderr)
        self.assertEqual(self.count(), 0)
        text = GOOD.replace('---', 'Nur intern: bleibt Text\nIntern:')
        self.assert_filed(self.add('--note', text), text)

    def test_other_tickets_are_not_checked(self):
        self.configure(FIELDS)
        self.assertEqual(self.add(to='bob').returncode, 0)
        self.ok('add', 'a task', '--session', self.me)

    def test_the_host_setting_binds_guests(self):
        self.configure(FIELDS)
        g = self.make_guest('laptop')
        tok = self.ok('start', '--as', 'gw', env=g)
        r = self.add(env=g, session=tok)
        self.assertEqual(r.returncode, 1)
        self.assertIn('missing: Empfehlung, Für dich ändert sich', r.stderr)
        self.assertEqual(self.count(), 0)
        self.assert_filed(self.add('--stdin', env=g, session=tok, stdin=GOOD), GOOD)
