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
echo "$2" > "$D/lock"
''',
    'caffeinate': r'''#!/bin/bash
echo "caffeinate $*" >> "$LFG_TEST_DIR/calls.log"
w=; while [ $# -gt 0 ]; do [ "$1" = -w ] && w=$2; shift; done
while kill -0 "$w" 2>/dev/null; do sleep 0.2; done
echo "caffeinate-ended" >> "$LFG_TEST_DIR/calls.log"
''',
    # osascript: a notification does nothing; the dialog types the next line of "dialog" (default: the right
    # password; "dialog-cancel" = Not now).
    'osascript': r'''#!/bin/bash
D="$LFG_TEST_DIR"
echo "osascript $*" >> "$D/calls.log"
case "$*" in
  *"display notification"*) exit 0;;
  *"hidden answer"*)
    [ -f "$D/dialog-hold" ] && sleep 30
    [ -f "$D/dialog-cancel" ] && exit 1
    if [ -s "$D/dialog" ]; then
      head -n 1 "$D/dialog"; sed '1d' "$D/dialog" > "$D/dialog.rest"; mv "$D/dialog.rest" "$D/dialog"
    else
      echo testpw
    fi;;
  *) exit 0;;
esac
''',
    # Seconds since the last key or click: the file "idle" (default 999).
    'ioreg': r'''#!/bin/bash
D="$LFG_TEST_DIR"
[ "$(cat "$D/idle" 2>/dev/null)" = none ] && exit 0
printf '    "HIDIdleTime" = %s\n' "$(( $(cat "$D/idle" 2>/dev/null || echo 999) * 1000000000 ))"
''',
    # Real ps, but only the sandbox's own processes.
    'ps': r'''#!/bin/bash
D="$LFG_TEST_DIR"
/bin/ps "$@" | grep -F "$D/state" | grep -v "grep -F"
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
            OSASCRIPT=b + 'osascript', IOREG=b + 'ioreg', IDLE_SECS=2, PS=b + 'ps', ID=b + 'id', ROOT=ME, TICK=1,
            STATE=state, DEADLINE=state + '/until', LOG=state + '/log', STARTED=state + '/started', LOCK_BEFORE=state + '/lock-before',
            CURL=b + 'curl',
            SHARE=self.d + '/share', HOME=self.d + '/home')]
        for p in self.patches:
            p.start()
        # Fail closed: nothing below may run if a real program would be used.
        for name in ('SUDO', 'PMSET', 'SYSADMINCTL', 'CAFFEINATE', 'OSASCRIPT', 'IOREG', 'PS', 'ID', 'CURL', 'STATE', 'DEADLINE',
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

    def osa_calls(self):
        return [c for c in self.calls() if c.startswith('osascript')]

    def pw_dialogs(self):
        return [c for c in self.osa_calls() if 'hidden answer' in c]

    def heads_up(self):
        return [c for c in self.osa_calls() if 'display notification' in c and 'lfg ends at' in c]

    def still_off_notes(self):
        return [c for c in self.osa_calls() if 'display notification' in c and 'still off' in c]

    def relock_running(self):
        table = subprocess.run(['/bin/ps', '-axww', '-o', 'command='], capture_output=True, text=True).stdout
        return any(' lfg-relock %s ' % lfg.DEADLINE in l for l in table.splitlines())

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
        self.lfg(str(lfg.MAX_HOURS - 2))
        end = lfg.read_end()
        self.assertEqual(self.lfg('+5'), 2)
        self.assertEqual(lfg.read_end(), end)
        self.assertIn('more than 2 years', self.out)
        self.assertEqual(self.lfg(str(lfg.MAX_HOURS + 1)), 2)
        self.assertEqual(lfg.read_end(), end)


class Long(Sandbox):
    """Up to 2 years ahead (his ask, 11 Dec 2026). Loops started by lfg 1.1.0 or older follow only 72 hours."""

    def test_past_72_hours_needs_no_password_and_the_loops_follow(self):
        self.lfg('0.003')  # ~11 s
        first = lfg.read_end()
        self.answers = [AssertionError('asked for a password')]
        self.assertEqual(self.lfg('+100'), 0, self.out)
        self.assertEqual(lfg.read_end(), first + 100 * 3600)
        self.assertEqual(lfg.status()['cap'], lfg.MAX_HOURS * 3600)
        self.assertIn('4d 4h left', self.out)
        self.wait(lambda: time.time() > first + 3, 20)
        self.assertEqual(self.loops(), (1, 1))  # the first end passed and nothing stopped
        self.assertFalse([c for c in self.calls() if c.startswith('pmset disablesleep 0')], self.calls())
        self.assertEqual(self.read('sleepdisabled').strip(), '1')

    def older_run(self, hours='2'):
        with mock.patch.object(lfg, 'MAX_HOURS', 72):  # loops as lfg 1.1.0 started them
            self.lfg(hours)
        s = lfg.status()
        self.assertEqual(s['cap'], 72 * 3600)
        return s

    def test_an_older_run_is_carried_past_72_hours_with_one_password(self):
        t = int(time.time())
        before = self.older_run()
        end = lfg.read_end()
        self.asked = []
        self.assertEqual(self.lfg('+100'), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        s = lfg.status()
        self.assertEqual(lfg.read_end(), end + 100 * 3600)
        self.assertEqual(s['kind'], 'on')
        self.assertEqual(s['cap'], lfg.MAX_HOURS * 3600)
        self.assertEqual(self.loops(), (1, 1))
        self.assertFalse({p['pid'] for p in before['admin'] + before['awake']} & {p['pid'] for p in s['admin'] + s['awake']})
        self.assertEqual(self.read('sleepdisabled').strip(), '1')
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertAlmostEqual(s['started'], t, delta=2)  # when the run began is kept
        self.assertIn('Extended', self.out)
        time.sleep(1.5)
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])  # the old loops opened no window
        self.assertEqual(lfg.read_end(), end + 100 * 3600)
        self.assertEqual(self.lfg('off'), 0, self.out)  # and it still turns off cleanly, lock back as it was
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 5))

    def test_an_older_run_about_to_end_is_carried_not_claimed(self):
        """Seconds left: grow takes the password path; the old loops must still be replaced, not trusted."""
        self.older_run('0.001')  # ~3.6 s
        first = lfg.read_end()
        self.assertEqual(self.lfg('+100'), 0, self.out)
        self.assertIn('Restarting it', self.out)
        self.assertEqual(lfg.status()['cap'], lfg.MAX_HOURS * 3600)
        self.wait(lambda: time.time() > first + 3, 15)
        self.assertEqual(self.loops(), (1, 1))  # still on past the old end
        self.assertEqual(self.read('sleepdisabled').strip(), '1')
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])
        self.assertEqual(lfg.status()['kind'], 'on')

    def test_menu_columns_with_a_year(self):
        now = 1_800_000_000
        s = dict(now=now, until=now + 400 * 86400, started=now - 20 * 86400, kind='on')
        f = '\n'.join(''.join(t for t, _ in l) for l in lfg.frame(s, lfg.choices(s), 0, 80))
        self.assertRegex(f, r'Ends +\d\d:\d\d \d+ \w+ \d{4} {2,}\d+d \d+h left')
        self.assertRegex(f, r'Started +\d\d:\d\d \d+ \w+ \d{4} {2,}20d 0h ago')  # last year: with the year

    def test_an_older_run_within_72_hours_still_extends_with_no_password(self):
        self.older_run()
        end = lfg.read_end()
        self.answers = [AssertionError('asked for a password')]
        self.assertEqual(self.lfg('+50'), 0, self.out)
        self.assertEqual(lfg.read_end(), end + 50 * 3600)

    def test_no_password_leaves_an_older_run_as_it_was(self):
        before = self.older_run()
        end = lfg.read_end()
        self.answers = [KeyboardInterrupt]
        self.assertEqual(self.lfg('+100'), 130)
        s = lfg.status()
        self.assertEqual(lfg.read_end(), end)
        self.assertEqual({p['pid'] for p in s['admin'] + s['awake']}, {p['pid'] for p in before['admin'] + before['awake']})
        self.assertEqual(self.read('sleepdisabled').strip(), '1')

    def test_old_loops_that_will_not_stop_leave_the_run_as_it_was(self):
        before = self.older_run()
        end = lfg.read_end()
        with mock.patch.object(lfg, 'wait_for', side_effect=lambda test, secs=5: lfg.status()):
            self.assertEqual(self.lfg('+100'), 1, self.out)
        self.assertIn('Could not extend', self.out)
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
        self.assertTrue(self.wait(lambda: self.pw_dialogs(), 10))  # the relock dialog
        time.sleep(1)
        self.assertEqual(len(self.pw_dialogs()), 1)
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertTrue(self.wait(lambda: not self.awake_running(), 3))  # keep-awake ends with it
        self.assertEqual(lfg.status()['kind'], 'off')

    def test_off_puts_everything_back_with_no_window(self):
        self.lfg('2')
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 5))
        self.assertTrue(self.wait(lambda: not self.awake_running(), 3))
        time.sleep(1)
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])
        self.assertEqual(len([c for c in self.calls() if c.startswith('pmset disablesleep 0')]), 2)  # now + the loop
        self.assertIn('lfg is off', self.out)

    def test_zero_means_off(self):
        self.lfg('2')
        self.assertEqual(self.lfg('0'), 0, self.out)
        self.assertEqual(self.read('sleepdisabled').strip(), '0')

    def test_bad_end_file_keeps_the_last_good_time(self):
        self.lfg('0.003')  # ~11 s: room for the 5 s of junk below on a busy Mac
        end = lfg.read_end()
        for junk in ('abc\n', '', '99999999999\n', '%d\n' % (time.time() + (lfg.MAX_HOURS + 100) * 3600)):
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

    def run_to_its_end(self, setting='immediate'):
        self.write('lock', setting)
        self.assertEqual(self.lfg('0.0015'), 0, self.out)  # ~5 s
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        self.assertTrue(self.wait(lambda: not self.awake_running(), 10))
        self.assertTrue(self.wait(lambda: not self.relock_running(), 60))  # the ending is its own process
        time.sleep(1)

    def test_the_end_is_one_dialog_that_says_what_it_is(self):
        self.run_to_its_end('300')
        self.assertEqual(len(self.osa_calls()), 1)  # one dialog: no second screen, no Terminal window
        d = self.read('calls.log')  # the text has a line break, so one call spans two log lines
        self.assertIn('LockedIcon.icns', d)
        self.assertIn('lfg has ended, but your screen lock is still off.', d)
        self.assertIn('Enter your Mac password to turn it back on.', d)
        self.assertIn('buttons {"Cancel", "Turn On"}', d)
        self.assertNotIn('Terminal', ' '.join(self.calls()))
        self.assertTrue([c for c in self.calls() if c.startswith('sysadminctl -screenLock 300 -password')])
        self.assertEqual(self.read('lock').strip(), '300')

    def test_the_password_is_never_on_a_command_line(self):
        self.run_to_its_end()
        self.assertNotIn(PW, ' '.join(self.calls()))

    def test_it_waits_until_you_stop_typing(self):
        self.write('idle', '0')  # at the keyboard
        self.write('lock', 'immediate')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        time.sleep(9)  # well past the end
        self.assertEqual(self.osa_calls(), [])
        self.write('idle', '99')
        self.assertTrue(self.wait(lambda: self.pw_dialogs(), 10))
        self.assertTrue(self.wait(lambda: self.read('lock').strip() == 'immediate', 10))

    def test_a_run_started_while_it_waits_cancels_the_dialog(self):
        self.write('idle', '0')
        self.write('lock', 'immediate')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        time.sleep(8)
        self.assertEqual(self.lfg('2'), 0, self.out)  # a new run: the old loop's waiting dialog must not show
        self.assertEqual(self.loops(), (1, 1))  # started at once, not held up by the waiting dialog
        self.write('idle', '99')
        time.sleep(4)
        self.assertEqual(self.pw_dialogs(), [])

    def test_a_long_run_gets_a_heads_up_notification(self):
        self.write('lock', 'immediate')
        with mock.patch.object(lfg, 'WARN_SECS', 5):
            self.assertEqual(self.lfg('0.003'), 0, self.out)  # ~11 s
            self.assertTrue(self.wait(lambda: self.heads_up(), 15))
        self.assertEqual(len(self.heads_up()), 1)
        self.assertIn('lfg ends at', self.heads_up()[0])
        self.assertIn('lfg +3 in Terminal to add 3 hours', self.heads_up()[0])
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 20))
        time.sleep(1)
        self.assertEqual(len(self.heads_up()), 1)  # once

    def test_a_short_run_gets_no_heads_up(self):
        self.run_to_its_end()
        self.assertEqual(self.heads_up(), [])

    def test_loops_that_end_together_ask_once(self):
        self.write('lock', 'immediate')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        end = lfg.read_end()
        extra = subprocess.Popen([lfg.SH, '-c', lfg.USER_LOOP, 'lfg-user', lfg.DEADLINE, str(lfg.TICK), str(end),
                                  lfg.CAFFEINATE, str(lfg.MAX_HOURS * 3600), lfg.OSASCRIPT, lfg.SYSADMINCTL, 'immediate',
                                  lfg.IOREG, str(lfg.IDLE_SECS), lfg.LOCKED_ICON, str(lfg.WARN_SECS),
                                  lfg.END_LOOP, lfg.ASK_TEXT],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0) and extra.poll() is not None, 30))
        time.sleep(1)
        self.assertEqual(len(self.pw_dialogs()), 1, self.calls())
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_not_now_on_the_password_leaves_the_lock_off_and_asks_nothing_more(self):
        self.write('dialog-cancel', '')
        self.run_to_its_end()
        self.assertEqual(len(self.pw_dialogs()), 1)
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertEqual(len(self.still_off_notes()), 1)

    def test_a_wrong_password_asks_again_then_puts_it_back(self):
        self.write('dialog', 'wrong\ntestpw\n')
        self.run_to_its_end()
        self.assertEqual(len(self.pw_dialogs()), 2)
        self.assertIn("didn't work", self.pw_dialogs()[1])
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_it_gives_up_after_three_wrong_passwords(self):
        self.write('dialog', 'a\nb\nc\ntestpw\n')
        self.run_to_its_end()
        self.assertEqual(len(self.pw_dialogs()), 3)
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertEqual(len(self.still_off_notes()), 1)  # it says so, not silence

    def test_the_right_password_on_the_third_try_says_nothing_is_wrong(self):
        self.write('dialog', 'a\nb\ntestpw\n')
        self.run_to_its_end()
        self.assertEqual(len(self.pw_dialogs()), 3)
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.assertEqual(self.still_off_notes(), [])

    def test_no_dialog_when_the_lock_is_already_back(self):
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.write('lock', 'immediate')  # put back by hand before the end
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), 30))
        time.sleep(1)
        self.assertEqual(self.osa_calls(), [])

    def test_an_open_dialog_is_closed_when_a_new_run_starts(self):
        self.write('dialog-hold', '')
        self.write('lock', 'immediate')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.assertTrue(self.wait(lambda: self.pw_dialogs(), 20))
        self.assertTrue(self.relock_running())
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertTrue(self.wait(lambda: not self.relock_running(), 5))
        self.assertEqual(self.read('lock').strip(), 'off')  # the new run keeps it off; the old dialog cannot put it back
        self.assertFalse([c for c in self.calls() if c.startswith('sysadminctl -screenLock immediate')])

    def test_lfg_off_closes_an_open_dialog(self):
        self.write('dialog-hold', '')
        self.write('lock', 'immediate')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.assertTrue(self.wait(lambda: self.pw_dialogs(), 20))
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertTrue(self.wait(lambda: not self.relock_running(), 5))
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_no_idle_reading_does_not_wait_forever(self):
        self.write('idle', 'none')
        self.run_to_its_end()
        self.assertEqual(len(self.pw_dialogs()), 1)
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_the_heads_up_comes_again_after_an_extension(self):
        self.write('lock', 'immediate')
        with mock.patch.object(lfg, 'WARN_SECS', 4):
            self.assertEqual(self.lfg('0.002'), 0, self.out)  # ~7 s
            self.assertTrue(self.wait(lambda: len(self.heads_up()) == 1, 15))
            self.assertEqual(self.lfg('+0.002'), 0, self.out)  # ~7 s more: out of the window again
            self.assertTrue(self.wait(lambda: len(self.heads_up()) == 2, 15))

    def test_a_new_run_clears_the_one_asker_guard(self):
        self.run_to_its_end()
        self.assertTrue(os.path.isdir(lfg.DEADLINE + '.relock'))
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertFalse(os.path.exists(lfg.DEADLINE + '.relock'))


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
        self.assertEqual(P(['73']), ('start', 73.0))
        self.assertEqual(P(['17520']), ('start', 17520.0))
        for bad in (['-1'], ['17521'], ['x'], ['nan'], ['inf'], ['+0']):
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
        self.assertEqual(lfg.custom_hours(s, '80'), (80.0, ''))
        self.assertIn('at most 17519 more (lfg runs up to 2 years ahead)', lfg.custom_hours(s, '17520')[1])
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
        self.assertEqual(lfg.clock(now + 10 * 86400, now), '21:00 2 Dec')  # a week or more: the date
        self.assertEqual(lfg.clock(now + 400 * 86400, now), '21:00 27 Dec 2027')  # another year: with it
        self.assertEqual(lfg.since(now - 86400, now), '21:00 yesterday')
        self.assertEqual(lfg.since(now - 10 * 86400, now), '21:00 12 Nov')
        self.assertEqual(lfg.span(45 * 60), '45m')
        self.assertEqual(lfg.span(69 * 3600 + 16 * 60), '69h 16m')
        self.assertEqual(lfg.span(100 * 3600), '4d 4h')
        self.assertEqual(lfg.span(lfg.MAX_HOURS * 3600), '730d 0h')


if __name__ == '__main__':
    unittest.main(verbosity=2)
