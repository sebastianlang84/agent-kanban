"""The starter kb: which guard calls it lets pass itself, and the bytecode cache of kb_main."""
import importlib.machinery
import importlib.util
import json
import marshal
import os
import random
import subprocess
import time

from test_kb import KB, KB_MAIN, KbCase, context, write_kb


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, path)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


# Commands that run a guarded program, some only through a nested shell or a variable.
DOUBTFUL = ('git push', 'cd x && git commit -m y', '/usr/bin/git push', 'GIT.EXE push',
            'g\\it push', "g'i't push", 'g"i"t push', 'gi\\\nt push', 'g""it commit',
            'sh -c "git push"', "bash -lc 'gi\"\"t push'", "ssh host 'cd r && git push'",
            'eval "git push"', 'eval "$X"', 'G=gi; ${G}t commit', '$GIT merge x', 'g$(true)it push',
            '"g$(true)it" commit', 'g`true`it merge x', 'x=`cat cmd`; sh -c "$x"',
            'docker compose up', 'DOCKER-COMPOSE up', 'dock\\er compose up -d',
            'cat <<E | sh\ngit push\nE', 'my-push-script', 'echo a\n\ngit merge b')


class PrefilterTest(KbCase):
    def setUp(self):
        super().setUp()
        self.starter = load(KB, 'kb_starter')
        self.main = load(KB_MAIN, 'kb_main_under_test')
        # A program that only tells it was started.
        self.probe = write_kb(os.path.join(self.tmp, 'probe'), 'def main():\n    return 7\n')

    def call(self, payload, *extra, event='guard'):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        r = self.kb('hook', event, '--harness', 'claude', *extra, kb=self.probe, stdin=text)
        self.assertEqual((r.stdout, r.stderr), ('', ''))
        return r.returncode

    def payload(self, command, **changes):
        return dict({'session_id': 's', 'cwd': self.tmp, 'tool_name': 'Bash',
                     'tool_input': {'command': command}}, **changes)

    def test_only_surely_unguarded_commands_skip_the_check(self):
        for command in ('ls -la | head', "sed -n '1,5p' a.py", 'sh -c "make test"', ''):
            with self.subTest(command=command):
                self.assertEqual(self.call(self.payload(command)), 0)
        for command in DOUBTFUL:
            with self.subTest(command=command):
                self.assertFalse(self.starter.surely_unguarded(command))
        self.assertEqual(self.call(self.payload('git push')), 7)

    def test_unusual_calls_get_the_full_check(self):
        good = self.payload('ls')
        for bad in ('', 'no json', '[]', dict(good, session_id=''), dict(good, cwd=None),
                    dict(good, tool_input={'command': ['ls']}), dict(good, tool_input='ls'),
                    dict(good, tool_name=None)):
            with self.subTest(bad=bad):
                self.assertEqual(self.call(bad), 7)
        self.assertEqual(self.call(good, '--source', 'git push'), 7)
        self.assertEqual(self.call(good, event='prompt'), 7)

    def test_nothing_the_full_check_finds_is_skipped(self):
        """Guarded commands with pieces the shell parser treats specially put in at random."""
        programs = ('git commit', 'GIT push', 'git.exe -C x merge b', 'docker compose up',
                    'docker-compose -p x up')
        pieces = ('\\', '\\\n', '"', "'", '""', "''", '$(true)', '"$(true)"', '`true`', '$X',
                  '$(', ')', '`', '$', ' ', '\t', '\n', '\r', ';', '&&', '|', '<x ', '<<E\n', '#',
                  '/', 'x', 'x=1 ', '\u2028', 'sudo ')
        rng, found = random.Random(1871), 0
        for _ in range(20000):
            command = list(rng.choice(programs))
            for _ in range(rng.randint(1, 4)):
                command.insert(rng.randint(0, len(command)), rng.choice(pieces))
            command = ''.join(command)
            if self.main.guard_class({'tool_name': 'Bash', 'tool_input': {'command': command}}):
                found += 1
                self.assertFalse(self.starter.surely_unguarded(command), repr(command))
        self.assertGreater(found, 1000)

    def test_a_payload_that_arrives_in_parts_is_checked_whole(self):
        self.ok('hook', 'start', '--harness', 'claude',
                stdin=json.dumps({'session_id': 's', 'cwd': self.tmp}))
        text = json.dumps(self.payload('git commit -m \u00e4'), ensure_ascii=False).encode()
        cut = text.index('\u00e4'.encode()) + 1  # inside a character
        p = subprocess.Popen([KB, 'hook', 'guard', '--harness', 'claude'], env=self.env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        p.stdin.write(text[:cut])
        p.stdin.flush()
        time.sleep(1.5)
        out = p.communicate(text[cut:], timeout=60)[0].decode()
        self.assertIn('this git commit runs', context(out))


class CacheTest(KbCase):
    SOURCE = 'def main():\n    print(%d)\n'

    def setUp(self):
        super().setUp()
        self.env.pop('PYTHONDONTWRITEBYTECODE', None)
        self.env.pop('PYTHONPYCACHEPREFIX', None)
        self.dir = os.path.join(self.tmp, 'copy')
        self.copy = write_kb(self.dir, self.SOURCE % 1)
        self.program = os.path.join(self.dir, 'kb_main.py')
        self.pycache = os.path.join(self.dir, '__pycache__')

    def edit(self, n):
        """New content with the size and the time stamp of the old."""
        st = os.stat(self.program)
        with open(self.program, 'w') as f:
            f.write(self.SOURCE % n)
        os.utime(self.program, ns=(st.st_atime_ns, st.st_mtime_ns))

    def run_copy(self):
        return self.ok(kb=self.copy)

    def test_an_edit_counts_at_once_even_with_equal_size_and_time(self):
        self.assertEqual(self.run_copy(), '1')
        self.assertEqual(len(os.listdir(self.pycache)), 1)
        self.edit(2)
        self.assertEqual(self.run_copy(), '2')
        self.assertEqual(self.run_copy(), '2')

    def test_the_cache_is_used(self):
        self.run_copy()
        path = os.path.join(self.pycache, os.listdir(self.pycache)[0])
        with open(path, 'rb') as f:
            head = f.read(16)
        with open(path, 'wb') as f:  # other bytecode under the head of the present source
            f.write(head + marshal.dumps(compile(self.SOURCE % 5, self.program, 'exec')))
        self.assertEqual(self.run_copy(), '5')

    def test_a_call_during_a_merge_waits_for_the_program(self):
        for begun in (None, ''):  # git has removed the old file, or only opened the new one
            os.remove(self.program)
            if begun is not None:
                write_kb(self.dir, begun)
            p = subprocess.Popen([self.copy], env=self.env, stdout=subprocess.PIPE)
            time.sleep(0.3)
            write_kb(self.dir, self.SOURCE % 4)
            self.assertEqual(p.communicate(timeout=60)[0], b'4\n')

    def test_a_damaged_or_unwritable_cache_only_costs_time(self):
        self.run_copy()
        path = os.path.join(self.pycache, os.listdir(self.pycache)[0])
        with open(path, 'rb') as f:
            data = f.read()
        for bad in (b'', data[:10], data[:16], data[:40], bytes(len(data))):
            with open(path, 'wb') as f:
                f.write(bad)
            self.assertEqual(self.run_copy(), '1')
        os.chmod(self.pycache, 0o500)
        try:
            for n in (2, 3):
                self.edit(n)
                self.assertEqual(self.run_copy(), str(n))
        finally:  # tearDown removes the directory before any cleanup runs
            os.chmod(self.pycache, 0o700)
        self.assertEqual(len(os.listdir(self.pycache)), 1)  # no temporary file left
