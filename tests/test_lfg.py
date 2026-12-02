#!/usr/bin/env python3 -I
"""lfg tests. Everything that would touch the Mac (sudo, pmset, sysadminctl, caffeinate, osascript, ps, kill)
(and id) is a stand-in script in a throwaway folder that only writes to a log. The tests refuse to run if any of them
resolves to the real program. Run: python3 -I tests/test_lfg.py"""
import io, os, pwd, re, select, shutil, signal, subprocess, sys, tempfile, termios, time, unittest, warnings
warnings.simplefilter('ignore', ResourceWarning)  # the background loops are meant to outlive lfg
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from unittest import mock

lfg = SourceFileLoader('lfg', os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'lfg')).load_module()
ME = pwd.getpwuid(os.getuid()).pw_name
PW = 'testpw'

STUBS = {
    'sudo': r'''#!/bin/bash
D="$LFG_TEST_DIR"
IFS= read -r pw || pw=""
if [ "$1" != "-S" ] || [ "$2" != "-p" ]; then echo "BADARGS $*" >> "$D/calls.log"; exit 2; fi
shift 3
if [ "$pw" != "testpw" ]; then echo "sudo-refused $*" >> "$D/calls.log"; exit 1; fi
echo "sudo $*" >> "$D/calls.log"
case "$1" in
  -k) exit 0;;
  -b) shift; [ -f "$D/fail_background" ] && exit 1; "$@" </dev/null >/dev/null 2>&1 & exit 0;;
esac
exec "$@"
''',
    'pmset': r'''#!/bin/bash
D="$LFG_TEST_DIR"
case "$1" in
  -g) printf ' SleepDisabled\t\t%s\n sleep 1\n' "$(cat "$D/sleepdisabled" 2>/dev/null || echo 0)";;
  -a) echo "$3" > "$D/sleepdisabled"; echo "pmset disablesleep $3 $(date +%s)" >> "$D/calls.log";;
esac
''',
    'sysadminctl': r'''#!/bin/bash
D="$LFG_TEST_DIR"
if [ "$2" = status ]; then
  v="$(cat "$D/lock" 2>/dev/null)"
  case "$v" in
    off) echo "x sysadminctl[1:2] screenLock is off" >&2;;
    [0-9]*) echo "x sysadminctl[1:2] screenLock delay is $v seconds" >&2;;
    *) echo "x sysadminctl[1:2] screenLock delay is immediate" >&2;;
  esac
  exit 0
fi
IFS= read -r pw
echo "sysadminctl $*" >> "$D/calls.log"
[ "$pw" = testpw ] || exit 253
[ -f "$D/pw_changed" ] && exit 253
echo "$2" > "$D/lock"
''',
    'caffeinate': r'''#!/bin/bash
echo "caffeinate $*" >> "$LFG_TEST_DIR/calls.log"
w=; while [ $# -gt 0 ]; do [ "$1" = -w ] && w=$2; shift; done
while kill -0 "$w" 2>/dev/null; do sleep 0.2; done
echo "caffeinate-ended" >> "$LFG_TEST_DIR/calls.log"
''',
    'osascript': r'''#!/bin/bash
echo "osascript $*" >> "$LFG_TEST_DIR/calls.log"
''',
    # Real ps, but only the sandbox's own processes.
    'ps': r'''#!/bin/bash
D="$LFG_TEST_DIR"
/bin/ps "$@" | grep -F "$D/state" | grep -v grep
exit 0
''',
    # Never reaches the internet.
    'curl': r'''#!/bin/bash
echo "curl $*" >> "$LFG_TEST_DIR/calls.log"
cat "$LFG_TEST_DIR/download" 2>/dev/null || { echo "curl: (6) Could not resolve host" >&2; exit 6; }
''',
    # The groups this user is in: an admin unless the test says otherwise.
    'id': r'''#!/bin/bash
cat "$LFG_TEST_DIR/groups" 2>/dev/null || echo "staff everyone admin"
''',
}


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix='lfgtest-'))
        os.makedirs(self.d + '/bin')
        for name, body in STUBS.items():
            with open('%s/bin/%s' % (self.d, name), 'w') as f:
                f.write(body)
            os.chmod('%s/bin/%s' % (self.d, name), 0o755)
        self.env = mock.patch.dict(os.environ, {'LFG_TEST_DIR': self.d, 'NO_COLOR': '1'})
        self.env.start()
        b = self.d + '/bin/'
        state = self.d + '/state'
        self.patches = [mock.patch.multiple(
            lfg, SUDO=b + 'sudo', PMSET=b + 'pmset', SYSADMINCTL=b + 'sysadminctl', CAFFEINATE=b + 'caffeinate',
            OSASCRIPT=b + 'osascript', PS=b + 'ps', ID=b + 'id', ROOT=ME, TICK=1,
            STATE=state, DEADLINE=state + '/until', LOG=state + '/log', STARTED=state + '/started', LOCK_BEFORE=state + '/lock-before',
            CURL=b + 'curl',
            SHARE=self.d + '/share', HOME=self.d + '/home')]
        for p in self.patches:
            p.start()
        # Fail closed: nothing below may run if a real program would be used.
        for name in ('SUDO', 'PMSET', 'SYSADMINCTL', 'CAFFEINATE', 'OSASCRIPT', 'PS', 'ID', 'CURL', 'STATE', 'DEADLINE',
                     'LOG', 'STARTED', 'LOCK_BEFORE', 'SHARE', 'HOME'):
            if not getattr(lfg, name).startswith(self.d + '/'):
                raise SystemExit('refusing to run: %s is not the sandbox stand-in' % name)
        self.write('sleepdisabled', '0')
        self.write('lock', 'immediate')
        self.asked = []
        self.answers = []
        self.ask = mock.patch.object(lfg, 'ask', side_effect=self.fake_ask)
        self.ask.start()
        self.menu = mock.patch.object(lfg, 'Menu', side_effect=OSError('no terminal in tests'))
        self.menu.start()

    def tearDown(self):
        # Only this sandbox's own processes: every one has the sandbox folder in its command line.
        table = subprocess.run(['/bin/ps', '-axww', '-o', 'pid=,command='], capture_output=True, text=True).stdout
        for line in table.splitlines():
            pid, _, cmd = line.strip().partition(' ')
            if self.d + '/' in cmd and int(pid) != os.getpid():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                except OSError:
                    pass
        for p in self.patches + [self.env, self.ask, self.menu]:
            p.stop()
        shutil.rmtree(self.d, ignore_errors=True)

    def fake_ask(self, prompt):
        self.asked.append(prompt)
        a = self.answers.pop(0) if self.answers else PW
        if isinstance(a, BaseException) or (isinstance(a, type) and issubclass(a, BaseException)):
            raise a
        return a

    def write(self, name, text):
        with open('%s/%s' % (self.d, name), 'w') as f:
            f.write(text)

    def read(self, name):
        try:
            with open('%s/%s' % (self.d, name)) as f:
                return f.read()
        except OSError:
            return ''

    def calls(self):
        return self.read('calls.log').splitlines()

    def lfg(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = lfg.main(list(args))
        self.out = out.getvalue()
        return rc

    def loops(self):
        s = lfg.status()
        return len(s['admin']), len(s['awake'])

    def awake_running(self):
        table = subprocess.run(['/bin/ps', '-axww', '-o', 'command='], capture_output=True, text=True).stdout
        return self.d + '/bin/caffeinate' in table

    def wait(self, test, secs):
        stop = time.time() + secs
        while time.time() < stop:
            if test():
                return True
            time.sleep(0.2)
        return test()


class Start(Sandbox):
    def test_fresh_start_asks_once_and_runs(self):
        t = time.time()
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        self.assertAlmostEqual(lfg.read_end(), t + 7200, delta=3)
        self.assertEqual(self.read('sleepdisabled').strip(), '1')
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertEqual(self.loops(), (1, 1))
        self.assertTrue(self.wait(lambda: any(c.startswith('caffeinate -dimsu') for c in self.calls()), 3))
        self.assertIn('On until', self.out)

    def test_default_is_three_hours(self):
        t = time.time()
        self.assertEqual(self.lfg(), 0, self.out)
        self.assertAlmostEqual(lfg.read_end(), t + 3 * 3600, delta=3)

    def test_extend_needs_no_password_and_keeps_one_loop_each(self):
        self.lfg('2')
        end = lfg.read_end()
        self.answers = [AssertionError('asked for a password')]
        self.assertEqual(self.lfg('+1'), 0, self.out)
        self.assertEqual(lfg.read_end(), end + 3600)
        self.assertEqual(self.loops(), (1, 1))
        self.assertIn('Extended', self.out)

    def test_number_while_on_never_shortens(self):
        self.lfg('2')
        end = lfg.read_end()
        self.assertEqual(self.lfg('1'), 0)
        self.assertEqual(lfg.read_end(), end)
        self.assertIn('nothing changed', self.out)
        t = time.time()
        self.assertEqual(self.lfg('3'), 0)
        self.assertAlmostEqual(lfg.read_end(), t + 3 * 3600, delta=3)

    def test_picker_add_three_hours(self):
        self.lfg('2')
        end = lfg.read_end()
        with mock.patch.object(lfg, 'pick', side_effect=lambda s: lfg.choices(s)[0]):
            self.assertEqual(self.lfg(), 0, self.out)
        self.assertEqual(lfg.read_end(), end + 3 * 3600)
        self.assertEqual(len(self.asked), 1)  # only the start asked

    def test_picker_leave_changes_nothing(self):
        self.lfg('2')
        end = lfg.read_end()
        with mock.patch.object(lfg, 'pick', side_effect=lambda s: lfg.choices(s)[4]):
            self.assertEqual(self.lfg(), 0)
        self.assertEqual(lfg.read_end(), end)
        self.assertIn('lfg is on', self.out)

    def test_custom_hours_from_the_list(self):
        self.lfg('2')
        end = lfg.read_end()
        with mock.patch.object(lfg, 'pick', side_effect=lambda s: ('add', 1.5, 'Add 1.5 hours', '')):
            self.assertEqual(self.lfg(), 0, self.out)
        self.assertEqual(lfg.read_end(), end + 5400)

    def test_start_time_is_kept_when_extended(self):
        t = int(time.time())
        self.lfg('2')
        s = lfg.status()
        self.assertAlmostEqual(s['started'], t, delta=2)
        time.sleep(1.1)
        self.lfg('+1')
        self.assertAlmostEqual(lfg.status()['started'], t, delta=2)
        self.lfg('status')
        self.assertIn('Started ', self.out)
        self.assertIn(' ago', self.out)

    def test_over_the_cap_is_refused(self):
        self.lfg('70')
        end = lfg.read_end()
        self.assertEqual(self.lfg('+5'), 2)
        self.assertEqual(lfg.read_end(), end)


class Ending(Sandbox):
    def test_extended_run_ends_at_the_new_time_not_the_old(self):
        """The bug in the old lfg: an earlier timer put sleep back early. Here the first end passes quietly."""
        self.lfg('0.003')  # ~11 s
        first = lfg.read_end()
        self.assertEqual(self.lfg('+0.003'), 0, self.out)
        second = lfg.read_end()
        self.wait(lambda: time.time() > first + 3, 20)
        self.assertFalse([c for c in self.calls() if c.startswith('pmset disablesleep 0')], self.calls())
        self.assertEqual(self.read('sleepdisabled').strip(), '1')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), second - time.time() + 6))
        self.assertEqual(len([c for c in self.calls() if c.startswith('pmset disablesleep 0')]), 1)
        self.assertTrue(self.wait(lambda: self.read('lock').strip() == 'immediate', 3))  # put back by itself
        self.assertIn('sysadminctl -screenLock immediate -password -', self.calls())
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])  # no window, no second password
        self.assertTrue(self.wait(lambda: not self.awake_running(), 3))  # keep-awake ends with it
        self.assertEqual(lfg.status()['kind'], 'off')

    def test_off_needs_no_password_and_puts_everything_back_with_no_window(self):
        self.lfg('2')
        self.answers = [AssertionError('asked for a password')]
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(len(self.asked), 1)  # the start's, only
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertEqual(self.loops(), (0, 0))
        self.assertTrue(self.wait(lambda: not self.awake_running(), 3))
        time.sleep(1)
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])
        self.assertEqual(len([c for c in self.calls() if c.startswith('pmset disablesleep 0')]), 1)  # the loop's
        self.assertFalse([c for c in self.calls() if re.match(r'sudo \S+/pmset -a disablesleep 0$', c)])
        self.assertIn('Turning lfg off', self.out)
        self.assertIn('lfg is off', self.out)

    def test_zero_means_off(self):
        self.lfg('2')
        self.assertEqual(self.lfg('0'), 0, self.out)
        self.assertEqual(self.read('sleepdisabled').strip(), '0')

    def test_bad_end_file_keeps_the_last_good_time(self):
        self.lfg('0.003')  # ~11 s: room for the 5 s of junk below on a busy Mac
        end = lfg.read_end()
        for junk in ('abc\n', '', '99999999999\n', '%d\n' % (time.time() + 100 * 3600)):
            with open(lfg.DEADLINE, 'w') as f:
                f.write(junk)
            time.sleep(1.2)
        self.assertEqual(self.loops(), (1, 1))  # nothing ended early
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), end - time.time() + 6))  # nor ran on
        self.assertEqual(self.read('sleepdisabled').strip(), '0')

    def test_loops_survive_their_starter(self):
        self.lfg('2')
        pids = [p['pid'] for p in lfg.status()['admin'] + lfg.status()['awake']]
        for pid in pids:
            self.assertNotEqual(os.getpgid(pid), os.getpgid(0))  # own session: closing the window won't end them


class Plain(Sandbox):
    def test_plain_lfg_with_no_terminal_only_says(self):
        self.assertEqual(self.lfg('2'), 0, self.out)
        mac = lambda: [c for c in self.calls() if not c.startswith('caffeinate')]  # the loop's own, any time
        before = mac()
        self.assertEqual(self.lfg(), 0)
        self.assertIn('lfg is on', self.out)
        self.assertEqual(mac(), before)
        self.assertNotIn('\x1b', self.out)


class Shared(Sandbox):
    """What the shared copy adds: the admin check, version, uninstall."""

    def test_a_standard_account_is_told_after_one_try(self):
        self.write('groups', 'staff everyone localaccounts')
        self.answers = ['whatever']
        self.assertEqual(self.lfg('2'), 1)
        self.assertEqual(len(self.asked), 1)
        self.assertFalse([c for c in self.calls() if not c.startswith('sudo-refused')])
        self.assertIn('needs an admin account', self.out)

    def test_a_standard_account_with_sudo_rights_can_use_it(self):
        self.write('groups', 'staff everyone localaccounts')
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(lfg.status()['kind'], 'on')

    def test_version(self):
        self.assertEqual(self.lfg('--version'), 0)
        self.assertEqual(self.out.strip(), 'lfg ' + lfg.VERSION)

    def make_install(self):
        os.makedirs(lfg.SHARE)
        open(lfg.SHARE + '/lfg', 'w').close()
        os.makedirs(self.d + '/onpath')
        os.symlink(lfg.SHARE + '/lfg', self.d + '/onpath/lfg')
        open(self.d + '/onpath/other', 'w').close()
        os.makedirs(lfg.STATE, exist_ok=True)
        os.environ['PATH'] = self.d + '/onpath:' + os.environ.get('PATH', '')

    def test_uninstall_is_refused_while_on(self):
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.make_install()
        self.assertEqual(self.lfg('uninstall'), 1)
        self.assertIn('lfg off', self.out)
        self.assertTrue(os.path.exists(lfg.SHARE + '/lfg'))
        self.assertTrue(os.path.islink(self.d + '/onpath/lfg'))
        self.assertEqual(lfg.status()['kind'], 'on')

    def test_uninstall_removes_only_lfg(self):
        self.make_install()
        self.assertEqual(self.lfg('uninstall'), 0, self.out)
        self.assertFalse(os.path.exists(lfg.SHARE))
        self.assertFalse(os.path.lexists(self.d + '/onpath/lfg'))
        self.assertTrue(os.path.exists(self.d + '/onpath/other'))
        self.assertFalse(os.path.exists(lfg.STATE))
        self.assertIn('lfg is removed', self.out)
        self.assertEqual(self.calls(), [])

    def test_uninstall_leaves_someone_elses_lfg(self):
        self.make_install()
        os.unlink(self.d + '/onpath/lfg')
        open(self.d + '/onpath/lfg', 'w').close()
        self.assertEqual(self.lfg('uninstall'), 0, self.out)
        self.assertTrue(os.path.exists(self.d + '/onpath/lfg'))

    def test_update_refuses_what_is_not_lfg_and_never_runs_it(self):
        self.write('download', '<html>404</html>')
        with mock.patch.object(lfg.subprocess, 'run', wraps=lfg.subprocess.run) as ran:
            self.assertEqual(lfg.update([]), 1)
        self.assertEqual([c.args[0][0] for c in ran.call_args_list], [lfg.CURL])
        self.write('download', "#!/usr/bin/env bash\nLFG_PROGRAM_END\nVERSION = '%s'\n" % lfg.VERSION)
        with mock.patch.object(lfg.subprocess, 'run', wraps=lfg.subprocess.run) as ran, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(lfg.update([]), 0)
        self.assertEqual([c.args[0][0] for c in ran.call_args_list], [lfg.CURL])
        self.assertIn('newest', out.getvalue())

    def test_update_with_no_internet_says_so(self):
        self.assertEqual(lfg.update([]), 1)
        self.assertEqual(len([c for c in self.calls() if c.startswith('curl')]), 1)

    def test_uninstall_is_refused_while_lid_sleep_is_left_off(self):
        self.make_install()
        self.write('sleepdisabled', '1')
        self.assertEqual(self.lfg('uninstall'), 1)
        self.assertIn('lfg off', self.out)
        self.assertTrue(os.path.exists(lfg.SHARE + '/lfg'))

    def test_uninstall_is_refused_while_a_runs_lock_is_left_off(self):
        self.make_install()
        self.write('lock', 'off')
        self.write('state/lock-before', 'immediate')
        self.assertEqual(self.lfg('uninstall'), 1)
        self.assertTrue(os.path.exists(lfg.SHARE + '/lfg'))


class ScreenLock(Sandbox):
    """The screen lock goes back to how each person had it."""

    def test_kept_off_by_choice_stays_off_with_no_window_and_no_warning(self):
        self.write('lock', 'off')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)  # ~5 s
        self.assertEqual(self.read('state/lock-before').strip(), 'off')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        self.assertTrue(self.wait(lambda: not self.awake_running(), 10))
        time.sleep(1)
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])
        self.assertEqual(self.read('lock').strip(), 'off')
        self.lfg('status')
        self.assertNotIn('screen lock', self.out)

    def test_off_by_choice_then_lfg_off_leaves_it_off(self):
        self.write('lock', 'off')
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertFalse([c for c in self.calls() if c.startswith('sysadminctl')])

    def test_a_delay_comes_back_as_the_same_delay(self):
        self.write('lock', '300')
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), '300')

    def test_the_end_puts_back_the_delay_by_itself(self):
        self.write('lock', '300')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        self.assertTrue(self.wait(lambda: self.read('lock').strip() == '300', 3))
        self.assertIn('sysadminctl -screenLock 300 -password -', self.calls())
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])

    def test_an_ignored_window_does_not_make_off_the_new_normal(self):
        self.write('lock', '300')
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.write('pw_changed', '')  # the held password no longer works, so the lock stays off at the end
        self.write('state/until', '0')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 15))
        os.remove(self.d + '/pw_changed')
        self.write('sleepdisabled', '0')
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertEqual(self.lfg('2'), 0, self.out)  # a new run
        self.assertEqual(self.read('state/lock-before').strip(), '300')
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), '300')


class HeldPassword(Sandbox):
    """The password is typed once, at the start (his pick, 2 Dec 2026: "Once per start"). The keep-awake loop
    holds it in memory and puts the screen lock back by itself, at the end or on lfg off."""

    def test_a_natural_end_asks_nothing_and_opens_no_window(self):
        self.assertEqual(self.lfg('0.0015'), 0, self.out)  # ~5 s
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        self.assertTrue(self.wait(lambda: self.read('lock').strip() == 'immediate', 3))
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.assertEqual(len(self.asked), 1)
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])
        self.lfg('status')
        self.assertNotIn('screen lock', self.out)

    def test_the_loop_says_it_holds_the_password_and_the_list_says_off_needs_none(self):
        self.lfg('2')
        s = lfg.status()
        self.assertTrue(s['holds'])
        off = [c for c in lfg.choices(s) if c[0] == 'off'][0]
        self.assertIn('no password', off[3])

    def test_with_no_terminal_an_agent_can_turn_it_off(self):
        self.lfg('2')
        self.answers = [lfg.NoTerminal]
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(lfg.status()['kind'], 'off')
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_a_held_password_that_stopped_working_opens_the_window_at_a_natural_end(self):
        self.write('lock', '300')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.write('pw_changed', '')  # he changed his Mac password during the run
        self.assertTrue(self.wait(lambda: [c for c in self.calls() if c.startswith('osascript')], 30))
        osa = [c for c in self.calls() if c.startswith('osascript')][0]
        self.assertIn('screenLock 300 -password', osa)
        self.assertEqual(self.read('lock').strip(), 'off')

    def test_off_asks_for_the_password_when_the_lock_did_not_come_back(self):
        self.lfg('2')
        self.write('pw_changed', '')

        def types_his_new_password(prompt):
            if os.path.exists(self.d + '/pw_changed'):
                os.remove(self.d + '/pw_changed')
            return self.fake_ask(prompt)
        lfg.ask.side_effect = types_his_new_password
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(len(self.asked), 2)
        self.assertIn("didn't all come back by themselves", self.out)
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])  # lfg off never opens the window

    def test_a_loop_that_never_got_the_password_falls_back_to_the_window(self):
        real = subprocess.Popen

        def no_password_handed(*a, **kw):
            p = real(*a, **kw)
            if 'lfg-user' in a[0]:
                p.stdin.close()  # lfg could not hand it over
                p.stdin = io.StringIO()
            return p
        with mock.patch.object(lfg.subprocess, 'Popen', side_effect=no_password_handed):
            self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.assertTrue(self.wait(lambda: [c for c in self.calls() if c.startswith('osascript')], 30))
        self.assertFalse([c for c in self.calls() if c.startswith('sysadminctl -screenLock immediate')])

    def test_at_a_natural_end_the_lock_is_back_before_lid_sleep(self):
        """A Mac whose lid is shut sleeps the moment lid sleep returns: the lock must already be on (review, 2 Dec)."""
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        calls = self.calls()
        lock = calls.index('sysadminctl -screenLock immediate -password -')
        sleep = [i for i, c in enumerate(calls) if c.startswith('pmset disablesleep 0')][0]
        self.assertLess(lock, sleep, calls)

    def test_the_loop_logs_how_the_lock_went_and_never_the_password(self):
        self.lfg('0.0015')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        self.assertIn('screen lock back to immediate with the held password: 0', self.read('state/log'))
        self.write('lock', 'immediate')
        self.lfg('0.0015')
        self.write('pw_changed', '')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        log = self.read('state/log')
        self.assertIn('with the held password: 253', log)
        self.assertIn('screen lock still off', log)
        self.assertNotIn(PW, log)

    def test_off_in_the_seconds_after_a_natural_end_needs_no_password(self):
        self.lfg('0.0015')
        end = lfg.read_end()
        self.wait(lambda: time.time() > end + 0.3, 20)
        s = lfg.status()
        self.assertTrue(s['admin'] or s['awake'], 'the loops should still be finishing')
        self.lfg('status')
        self.assertIn('finishing', self.out)
        self.answers = [lfg.NoTerminal]
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(lfg.status()['kind'], 'off')
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_the_held_password_only_ever_meets_shell_builtins(self):
        """printf and read must be the shell's own (an outside printf would put the password on a command line for
        a moment) and no here-doc (bash 3.2 writes those to a temp file). Checked on the Mac's real /bin/sh."""
        self.assertNotIn('<<', lfg.USER_LOOP)
        self.assertEqual(re.findall(r'(\S*)printf ', lfg.USER_LOOP), [''])
        for word in ('printf', 'read', 'echo'):
            said = subprocess.run(['/bin/sh', '-c', 'type ' + word], capture_output=True, text=True).stdout
            self.assertIn('builtin', said, word)
        self.assertNotIn('$pw', lfg.USER_LOOP.split('printf "%s\\n" "$pw"')[1].split('pw=;')[0])

    def test_a_run_started_by_an_older_lfg_still_asks_to_turn_off(self):
        """Updated mid-run: the loops that are running came from 1.1.0, which hold no password."""
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
        old = subprocess.run(['git', '-C', repo, 'show', '3929d68:lfg'], capture_output=True, text=True)
        if old.returncode or "VERSION = '1.1.0'" not in old.stdout:
            self.skipTest('no git history here')
        with open(self.d + '/lfg_110.py', 'w') as f:
            f.write(old.stdout)
        v110 = SourceFileLoader('lfg_110', self.d + '/lfg_110.py').load_module()
        names = ('SUDO', 'PMSET', 'SYSADMINCTL', 'CAFFEINATE', 'OSASCRIPT', 'PS', 'ID', 'CURL', 'ROOT', 'TICK', 'STATE',
                 'DEADLINE', 'LOG', 'STARTED', 'LOCK_BEFORE', 'SHARE', 'HOME')
        with mock.patch.multiple(v110, **{n: getattr(lfg, n) for n in names}), \
                mock.patch.object(v110, 'ask', side_effect=self.fake_ask), \
                mock.patch.object(v110, 'Menu', side_effect=OSError('no terminal in tests')), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(v110.main(['2']), 0)
        s = lfg.status()
        self.assertEqual((s['kind'], s['holds']), ('on', False))
        self.assertIn('asks your password', [c for c in lfg.choices(s) if c[0] == 'off'][0][3])
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(len(self.asked), 2)
        self.assertNotIn('Turning lfg off', self.out)
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertEqual(self.read('sleepdisabled').strip(), '0')


class Review(Sandbox):
    """What the first review found (22 Nov 2026)."""

    def test_run_ends_while_the_list_is_open_then_add_restarts_it(self):
        self.lfg('0.002')  # ~7 s
        def slow_choice(s):
            self.wait(lambda: self.loops() == (0, 0), 20)  # he looks at the list until the run is over
            return lfg.choices(s)[0]
        with mock.patch.object(lfg, 'pick', side_effect=slow_choice):
            self.assertEqual(self.lfg(), 0, self.out)
        s = lfg.status()
        self.assertEqual((s['kind'], s['sleep_off'], len(s['admin']), len(s['awake'])), ('on', True, 1, 1))
        self.assertAlmostEqual(lfg.read_end(), time.time() + 3 * 3600, delta=5)
        self.assertIn('ended while you were choosing', ' '.join(self.asked) + self.out)

    def test_start_whose_admin_loop_fails_changes_nothing_and_says_so(self):
        self.write('fail_background', '1')
        self.assertEqual(self.lfg('2'), 1)
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertEqual(self.loops(), (0, 0))
        self.assertIn('Could not start lfg', self.out)
        self.assertIn('lfg is off', self.out)

    def test_extend_does_not_claim_success_when_lid_sleep_is_back_on(self):
        self.lfg('2')
        self.write('sleepdisabled', '0')  # something else switched it back
        self.assertEqual(self.lfg('+1'), 1)
        self.assertNotIn('Lid shut is fine', self.out)
        self.assertIn('lid sleep is back ON', self.out)

    def test_off_turns_a_left_off_screen_lock_back_on(self):
        self.write('lock', 'off')  # a run ended and the lock window was ignored
        os.makedirs(self.d + '/state', exist_ok=True)
        self.write('state/lock-before', 'immediate')
        self.lfg('status')
        self.assertIn('screen lock is still off', self.out)
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_a_pipe_or_link_at_the_end_file_neither_stalls_nor_stops_the_loops(self):
        self.lfg('0.003')  # ~11 s
        end = lfg.read_end()
        os.remove(lfg.DEADLINE)
        os.mkfifo(lfg.DEADLINE)
        time.sleep(2.5)
        self.assertEqual(self.loops(), (1, 1))
        os.remove(lfg.DEADLINE)
        os.symlink('/dev/zero', lfg.DEADLINE)
        time.sleep(2.5)
        self.assertEqual(self.loops(), (1, 1))
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), end - time.time() + 6))  # ends on the last good time
        self.assertEqual(self.read('sleepdisabled').strip(), '0')

    def test_a_second_window_at_the_same_moment_is_told_to_wait(self):
        import fcntl
        os.makedirs(lfg.STATE, exist_ok=True)
        with open(os.path.join(lfg.STATE, 'lock'), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(self.lfg('2'), 1)
        self.assertIn('busy in another window', self.out)
        self.assertEqual(self.calls(), [])


class Password(Sandbox):
    def nothing_changed(self):
        changed = [c for c in self.calls() if not c.startswith(('sudo -k', 'sudo-refused'))]
        self.assertEqual(changed, [])
        self.assertIsNone(lfg.read_end())
        self.assertEqual(self.read('sleepdisabled').strip(), '0')

    def test_three_wrong_passwords_change_nothing(self):
        self.answers = ['nope', 'nope', 'nope']
        self.assertEqual(self.lfg('2'), 1)
        self.assertEqual(len(self.asked), 3)
        self.nothing_changed()

    def test_wrong_then_right(self):
        self.answers = ['nope', PW]
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertIn("didn't work", self.out)

    def test_ctrl_c_at_the_password_changes_nothing(self):
        self.answers = [KeyboardInterrupt]
        self.assertEqual(self.lfg('2'), 130)
        self.assertIn('nothing changed', self.out)
        self.nothing_changed()

    def test_no_terminal_says_so_and_changes_nothing(self):
        self.answers = [lfg.NoTerminal]
        self.assertEqual(self.lfg('2'), 1)
        self.assertIn('run lfg in Terminal', self.out)
        self.nothing_changed()

    def test_password_is_never_on_a_command_line_or_in_a_file(self):
        self.answers = ['nope', PW, PW]
        self.lfg('2')
        argv = subprocess.run(['/bin/ps', '-axww', '-o', 'command='], capture_output=True, text=True).stdout
        self.lfg('off')
        found = [p for p, _, fs in os.walk(self.d) for f in fs if PW in open(os.path.join(p, f), errors='ignore').read()
                 and not f in STUBS]
        self.assertEqual(found, [])
        self.assertNotIn(PW, argv)
        self.assertNotIn('nope', self.read('calls.log'))


class Stuck(Sandbox):
    def test_sleep_left_off_with_no_timer_is_shown_and_fixed_by_start(self):
        self.write('sleepdisabled', '1')
        self.assertEqual(lfg.status()['kind'], 'stuck')
        self.lfg('status')
        self.assertIn('nothing will turn it back on', self.out)
        self.assertEqual(self.lfg('1'), 0, self.out)
        self.assertEqual(lfg.status()['kind'], 'on')


class TTY(io.StringIO):
    """Output that says it is a terminal (what the installer's welcome is shown on)."""

    def isatty(self):
        return True


class SelfUpdate(Sandbox):
    """lfg updates itself like Claude Code (and ccd): once a day, in the background, the program only, a note on
    the next use."""

    def setUp(self):
        super().setUp()
        stub = self.d + '/bin/python-stub'  # stands in for Python when lfg starts its background check
        with open(stub, 'w') as f:
            f.write('#!/bin/bash\necho "spawned $*" >> "$LFG_TEST_DIR/calls.log"\n')
        os.chmod(stub, 0o755)
        self.py = mock.patch.object(lfg.sys, 'executable', stub)
        self.py.start()

    def tearDown(self):
        self.py.stop()
        super().tearDown()

    def installed(self):
        """This very file as the installed program (the only copy that updates itself)."""
        os.makedirs(lfg.SHARE, exist_ok=True)
        os.symlink(os.path.realpath(lfg.__file__), lfg.SHARE + '/lfg')

    def spawned(self, wait=True):
        stop = time.time() + (5 if wait else 0.5)
        while time.time() < stop:
            got = [c for c in self.calls() if c.startswith('spawned')]
            if got and wait:
                return got
            time.sleep(0.05)
        return [c for c in self.calls() if c.startswith('spawned')]

    def use(self, *args):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = self.lfg(*args)
        self.err = err.getvalue()
        return rc

    def fake_sh(self, version, code=0):
        """What GitHub would send: an installer that only notes how it was run."""
        self.write('download', "#!/usr/bin/env bash\n: <<'LFG_PROGRAM_END'\nVERSION = '%s'\nLFG_PROGRAM_END\n"
                               'echo "installer program-only=${LFG_PROGRAM_ONLY:-} quiet=${LFG_QUIET:-}" '
                               '>> "$LFG_TEST_DIR/calls.log"\nexit %d\n' % (version, code))

    def installer_runs(self):
        return [c for c in self.calls() if c.startswith('installer')]

    def test_a_copy_that_is_not_installed_never_checks(self):
        self.assertEqual(self.use('status'), 0)
        self.assertEqual(self.spawned(wait=False), [])
        self.assertFalse(os.path.exists(lfg.STATE + '/update-checked'))

    def test_checks_once_a_day_in_the_background(self):
        self.installed()
        self.assertEqual(self.use('status'), 0)
        got = self.spawned()
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].endswith('-I %s update --auto' % os.path.realpath(lfg.__file__)), got)
        self.assertTrue(os.path.exists(lfg.STATE + '/update-checked'))
        self.use('status')
        self.use('+1')  # not on: asks the password and starts; still no second check today
        self.assertEqual(len(self.spawned(wait=False)), 1)
        day_ago = time.time() - 25 * 3600
        os.utime(lfg.STATE + '/update-checked', (day_ago, day_ago))
        self.use('status')
        stop = time.time() + 5
        while len(self.spawned(wait=False)) < 2 and time.time() < stop:
            time.sleep(0.05)
        self.assertEqual(len(self.spawned(wait=False)), 2)

    def test_help_version_update_and_uninstall_never_check(self):
        self.installed()
        for args in (['help'], ['--version'], ['update', 'on'], ['bad-word']):
            self.use(*args)
        self.assertEqual(self.spawned(wait=False), [])

    def test_off_switch(self):
        self.installed()
        self.assertEqual(self.use('update', 'off'), 0)
        self.assertIn('no longer updates itself', self.out)
        self.assertTrue(all(len(l) < 80 for l in self.out.splitlines()), self.out)
        self.use('status')
        self.assertEqual(self.spawned(wait=False), [])
        self.assertEqual(self.use('update', 'on'), 0)
        with mock.patch.dict(os.environ, {'LFG_SELF_UPDATE': '0'}):
            self.use('status')
        self.assertEqual(self.spawned(wait=False), [])
        self.use('status')
        self.assertEqual(len(self.spawned()), 1)

    def test_the_note_is_said_once_and_only_for_the_version_running(self):
        self.installed()
        os.makedirs(lfg.STATE, exist_ok=True)
        open(lfg.STATE + '/update-checked', 'w').close()
        self.write('state/updated', '1.0.0 %s\n' % lfg.VERSION)
        self.use('status')
        self.assertIn('lfg updated itself', self.err)
        self.assertIn('1.0.0 → %s' % lfg.VERSION, self.err)
        self.assertNotIn('updated itself', self.out)  # never mixed into what an agent reads from status
        self.use('status')
        self.assertNotIn('updated itself', self.err)
        self.write('state/updated', '1.0.0 1.0.5\n')  # older than what runs: dropped quietly
        self.use('status')
        self.assertNotIn('updated itself', self.err)
        self.assertFalse(os.path.exists(lfg.STATE + '/updated'))

    def test_background_update_installs_the_program_only_and_leaves_a_note(self):
        self.installed()
        self.fake_sh('9.9.9')
        self.assertEqual(self.lfg('update', '--auto'), 0)
        self.assertEqual(self.installer_runs(), ['installer program-only=1 quiet=1'])
        self.assertEqual(self.read('state/updated').strip(), '%s 9.9.9' % lfg.VERSION)
        self.assertIn('updated %s → 9.9.9' % lfg.VERSION, self.out)
        self.assertFalse(os.path.exists(lfg.STATE + '/update-lock'))

    def test_typed_update_runs_the_whole_installer_and_drops_an_old_note(self):
        self.installed()
        self.fake_sh('9.9.9')
        os.makedirs(lfg.STATE, exist_ok=True)
        self.write('state/updated', '1.0.0 %s\n' % lfg.VERSION)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.lfg('update'), 0)
        self.assertEqual(self.installer_runs(), ['installer program-only= quiet=1'])
        self.assertFalse(os.path.exists(lfg.STATE + '/updated'))
        self.assertIn('updated %s → 9.9.9' % lfg.VERSION, self.out)

    def test_background_update_never_puts_back_a_removed_lfg(self):
        self.fake_sh('9.9.9')  # nothing installed
        self.assertEqual(self.lfg('update', '--auto'), 0)
        self.assertEqual(self.installer_runs(), [])
        self.assertIn('no longer installed', self.out)

    def test_one_update_at_a_time(self):
        self.installed()
        self.fake_sh('9.9.9')
        os.makedirs(lfg.STATE + '/update-lock')
        self.assertEqual(self.lfg('update', '--auto'), 0)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.lfg('update'), 1)
        self.assertIn('another lfg update', err.getvalue())
        self.assertEqual(self.installer_runs(), [])
        old = time.time() - 2 * 3600  # left by an update that was killed: taken over
        os.utime(lfg.STATE + '/update-lock', (old, old))
        self.assertEqual(self.lfg('update', '--auto'), 0)
        self.assertEqual(len(self.installer_runs()), 1)

    def test_a_background_update_that_fails_never_errors_or_leaves_a_note(self):
        self.installed()
        self.fake_sh('9.9.9', code=1)
        self.assertEqual(self.lfg('update', '--auto'), 0)
        self.assertIn('did not finish', self.out)
        self.assertFalse(os.path.exists(lfg.STATE + '/updated'))
        os.unlink(self.d + '/download')  # no internet
        self.assertEqual(self.lfg('update', '--auto'), 0)
        self.assertIn("couldn't reach GitHub", self.out)

    def test_nothing_newer_does_nothing(self):
        self.installed()
        self.fake_sh(lfg.VERSION)
        self.assertEqual(self.lfg('update', '--auto'), 0)
        self.assertEqual(self.installer_runs(), [])
        self.assertFalse(os.path.exists(lfg.STATE + '/updated'))

    def test_uninstall_waits_for_an_update_that_is_running(self):
        os.makedirs(lfg.SHARE)
        open(lfg.SHARE + '/lfg', 'w').close()  # a plain file: nothing outside the sandbox can point at it
        os.makedirs(lfg.STATE + '/update-lock')
        slept = []

        def update_finishes(secs):
            slept.append(secs)
            os.rmdir(lfg.STATE + '/update-lock')
        with mock.patch.object(lfg.time, 'sleep', side_effect=update_finishes):
            self.assertEqual(self.use('uninstall'), 0, self.out)
        self.assertEqual(len(slept), 1)
        self.assertIn('waiting for an lfg update', self.err)
        self.assertFalse(os.path.exists(lfg.SHARE))
        self.assertFalse(os.path.exists(lfg.STATE))

    def test_the_version_line_is_what_older_lfgs_look_for(self):
        """1.0.0's updater reads VERSION with exactly this pattern; anything after it on the line and 1.0.0
        users could never update again."""
        with open(lfg.__file__, 'rb') as f:
            found = re.search(rb"^VERSION = '([0-9.]+)'$", f.read(), re.M)
        self.assertEqual(found.group(1).decode(), lfg.VERSION)


class FirstRun(Sandbox):
    """The installer's welcome, like ccd's: what lfg is, whether the Mac is ready, an offer to switch it on."""

    def asking(self, pick):
        test = self

        class FakeAsk:
            def __init__(self):
                test.said, test.questions = [], []

            def cols(self):
                return 80

            def say(self, lines):
                test.said += [''.join(t for t, _ in l) for l in lines]

            def choose(self, question, options, at=0):
                test.questions.append((question, options))
                return pick

            def close(self):
                pass
        return mock.patch.object(lfg, 'Ask', FakeAsk)

    def watched(self, pick):
        out = TTY()
        with self.asking(pick), redirect_stdout(out):
            rc = lfg.main(['setup'])
        self.out = out.getvalue()
        return rc

    def test_nobody_watching_gets_plain_lines_and_no_question(self):
        self.assertEqual(self.lfg('setup'), 0)
        self.assertIn('lfg %s is installed' % lfg.VERSION, self.out)
        self.assertIn('lfg status', self.out)
        self.assertIn('updates itself', self.out)
        self.assertNotIn('\x1b', self.out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.lfg('installed'), 0)  # the old name, still answered
        self.assertIn('is installed', self.out)

    def test_welcome_then_not_now_changes_nothing(self):
        self.assertEqual(self.watched(1), 0)
        self.assertTrue(any('✦ lfg  v' + lfg.VERSION in l for l in self.said), self.said)
        self.assertTrue(any('An admin account' in l for l in self.said), self.said)
        self.assertEqual(self.questions[0][0], 'Keep this Mac awake now?')
        self.assertIn('until ', self.questions[0][1][0][1])
        self.assertIn('is ready', self.out)
        self.assertIn('lfg status', self.out)
        self.assertEqual([c for c in self.calls() if c.startswith('sudo')], [])
        self.assertEqual(lfg.status()['kind'], 'off')

    def test_esc_changes_nothing(self):
        self.assertEqual(self.watched(None), 0)
        self.assertEqual([c for c in self.calls() if c.startswith('sudo')], [])
        self.assertIn('is ready', self.out)

    def test_switch_it_on_starts_a_three_hour_run(self):
        self.assertEqual(self.watched(0), 0)
        s = lfg.status()
        self.assertEqual(s['kind'], 'on')
        self.assertAlmostEqual(s['until'] - time.time(), 3 * 3600, delta=60)
        self.assertEqual(len(self.asked), 1)  # the password, once
        self.assertIn('On until', self.out)
        self.assertIn('is ready', self.out)

    def test_already_on_shows_it_and_asks_nothing(self):
        self.assertEqual(self.lfg('2'), 0)
        self.assertEqual(self.watched(0), 0)
        self.assertEqual(self.questions, [])
        self.assertTrue(any('lfg is on until' in l for l in self.said), self.said)

    def test_a_standard_account_is_told_up_front(self):
        self.write('groups', 'staff everyone')
        self.assertEqual(self.watched(1), 0)
        self.assertTrue(any('A standard account' in l for l in self.said), self.said)

    def test_every_line_fits_80_columns(self):
        self.assertEqual(self.watched(1), 0)
        for l in self.said + self.out.splitlines() + [''.join(t for t, _ in r) for r in lfg.welcome(80)]:
            self.assertLess(len(l), 80, l)

    def test_the_offer_fits_80_columns_late_at_night(self):
        import datetime
        night = datetime.datetime(2026, 12, 1, 22, 30).timestamp()  # ends 'tomorrow'
        question, options = lfg.offer(night)
        self.assertIn('tomorrow', options[0][1])
        for label, sub in options:
            self.assertLess(len('  ❯ 1. ' + label + '  · ' + sub), 80, label + sub)

    def test_an_lfg_that_typing_wont_reach_is_never_offered(self):
        with mock.patch.dict(os.environ, {'LFG_UNREACHABLE': '1'}):
            self.assertEqual(self.watched(0), 0)
        self.assertEqual(self.questions, [])
        self.assertTrue(any('reaches something else' in l for l in self.said), self.said)
        self.assertEqual(lfg.status()['kind'], 'off')
        self.assertEqual([c for c in self.calls() if c.startswith('sudo')], [])

    def test_ctrl_c_while_the_mac_is_read_stops_quietly(self):
        with mock.patch.object(lfg, 'status', side_effect=KeyboardInterrupt):
            self.assertEqual(self.watched(0), 0)
        self.assertIn('nothing changed', self.out)
        self.assertEqual(self.calls(), [])

    def test_nobody_answering_skips_the_question(self):
        """A script driving a terminal (tmux, expect) must not hang the install at the question."""
        import pty
        main, sub = pty.openpty()  # no size set: as a script's terminal often is
        # The terminal's side is another program, as a real terminal is (restoring the terminal waits until what
        # was drawn has been read, and Python doesn't let a thread of this process read meanwhile).
        screen = subprocess.Popen(['/bin/cat'], stdin=main, stdout=subprocess.PIPE)
        os.close(main)
        try:
            q = lfg.Ask.__new__(lfg.Ask)
            q.fd, q.old = sub, termios.tcgetattr(sub)
            with mock.patch.object(lfg, 'IDLE', 0.3):
                started = time.time()
                got = q.choose(*lfg.offer(time.time()))
            self.assertIsNone(got)
            self.assertLess(time.time() - started, 5)
            pending = getattr(termios, 'PENDIN', 0)  # set by the terminal driver itself, not by lfg
            self.assertEqual(termios.tcgetattr(sub)[3] & ~pending, q.old[3] & ~pending)  # put back as it was
        finally:
            os.close(sub)
        shown = screen.communicate(timeout=10)[0]
        self.assertIn(b'skipped', shown)


class Pieces(unittest.TestCase):
    def test_parse(self):
        P = lfg.parse
        self.assertEqual(P([]), ('start', None))
        self.assertEqual(P(['6']), ('start', 6.0))
        self.assertEqual(P(['+2']), ('add', 2.0))
        self.assertEqual(P(['0']), ('off', None))
        self.assertEqual(P(['off']), ('off', None))
        self.assertEqual(P(['status']), ('status', None))
        self.assertEqual(P(['--version']), ('version', None))
        self.assertEqual(P(['update']), ('update', None))
        self.assertEqual(P(['uninstall']), ('uninstall', None))
        for bad in (['-1'], ['73'], ['x'], ['nan'], ['inf'], ['+0']):
            self.assertEqual(P(bad)[0], 'bad', bad)

    def test_ps_time(self):
        self.assertEqual(lfg.seconds('09:34'), 574)
        self.assertEqual(lfg.seconds('02:00:01'), 7201)
        self.assertEqual(lfg.seconds('1-02:00:01'), 93601)

    def test_keys(self):
        self.assertEqual(lfg.press(4, 0, 'down'), (1, None))
        self.assertEqual(lfg.press(4, 0, 'up'), (3, None))
        self.assertEqual(lfg.press(4, 2, 'enter'), (2, 'go'))
        self.assertEqual(lfg.press(4, 0, '3'), (2, 'go'))
        self.assertEqual(lfg.press(4, 0, '9'), (0, None))
        self.assertEqual(lfg.press(4, 1, 'esc'), (1, 'quit'))

    def test_custom_typing(self):
        T = lfg.type_key
        self.assertEqual(T('', '2'), ('2', None))
        self.assertEqual(T('2', '.'), ('2.', None))
        self.assertEqual(T('2.', '5'), ('2.5', None))
        self.assertEqual(T('2.5', '\x7f'), ('2.', None))
        self.assertEqual(T('2', 'x'), ('2', None))
        self.assertEqual(T('2', 'q'), ('2', None))  # q types nothing here; it does not leave
        self.assertEqual(T('12345', '6'), ('12345', None))
        self.assertEqual(T('2', 'enter'), ('2', 'go'))
        self.assertEqual(T('2', 'esc'), ('2', 'back'))
        now = 1_800_000_000
        s = dict(now=now, until=now + 3600)
        self.assertEqual(lfg.custom_hours(s, '4'), (4.0, ''))
        self.assertEqual(lfg.custom_hours(s, ''), (None, ''))
        self.assertIn('more than 0', lfg.custom_hours(s, '0')[1])
        self.assertIn('at most 71', lfg.custom_hours(s, '80')[1])
        self.assertIn('number', lfg.custom_hours(s, '1.2.3')[1])

    def test_list_shows_where_the_run_stands(self):
        now = 1_800_000_000
        s = dict(now=now, until=now + 13 * 3600 + 18 * 60, started=now - 6000, kind='on')
        text = lambda lines: '\n'.join(''.join(t for t, _ in l) for l in lines)
        f = text(lfg.frame(s, lfg.choices(s), 0, 80))
        self.assertIn('Started', f)
        self.assertIn('1h 40m ago', f)
        self.assertIn('13h 18m left', f)
        self.assertIn('Custom…', f)
        self.assertEqual([r[0] for r in lfg.choices(s)], ['add', 'add', 'custom', 'off', 'leave'])
        f = text(lfg.frame(s, lfg.choices(s), 2, 80, typing='4'))
        self.assertIn('Add 4▏ hours', f)
        self.assertIn('% done', f)
        self.assertIn('until ' + lfg.clock(s['until'] + 4 * 3600, now), f)
        self.assertTrue(all(len(l) < 80 for l in f.splitlines()))

    def test_clock(self):
        import datetime
        now = datetime.datetime(2026, 11, 22, 21, 0).timestamp()
        self.assertEqual(lfg.clock(now + 3600, now), '22:00')
        self.assertEqual(lfg.clock(now + 15 * 3600, now), '12:00 tomorrow')
        self.assertEqual(lfg.clock(now + 40 * 3600, now), '13:00 Tue')


if __name__ == '__main__':
    unittest.main(verbosity=2)
