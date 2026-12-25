#!/usr/bin/env python3 -I
"""lfg tests. Everything that would touch the Mac (sudo, pmset, sysadminctl, caffeinate, osascript, ps, kill)
(and id) is a stand-in script in a throwaway folder that only writes to a log. The tests refuse to run if any of them
resolves to the real program. Run: python3 -I tests/test_lfg.py"""
import io, json, os, plistlib, pwd, re, select, shutil, signal, stat, subprocess, sys, tempfile, termios, time
import unittest, warnings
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
if [ "$1" = "-u" ]; then echo "sudo-u $2 $3 $4 $5" >> "$D/calls.log"; shift 2; exec "$@"; fi  # root -> him: no password
# Like a Mac with Touch ID on for sudo: every -S shows a Touch ID window, -A asks the askpass program instead.
case "$1 $2" in
  "-S -p") echo "touch-id-window $*" >> "$D/calls.log"; IFS= read -r pw || pw="";;
  "-A -p") pw="$("$SUDO_ASKPASS" "$3")"
    # In lfg's own session the real one writes on the terminal, past lfg.
    [ "$(/bin/ps -o pgid= -p $$ | tr -d ' ')" = "$$" ] || echo "sudo-on-the-terminal $*" >> "$D/calls.log";;
  *) echo "BADARGS $*" >> "$D/calls.log"; exit 2;;
esac
shift 3
if [ "$pw" != "$(cat "$D/macpw" 2>/dev/null || echo testpw)" ]; then echo "sudo-refused $*" >> "$D/calls.log"; exit 1; fi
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
  -a) [ "$3" = 1 ] && [ -f "$D/fail_pmset" ] && exit 1
      echo "$3" > "$D/sleepdisabled"; echo "pmset disablesleep $3 $(date +%s)" >> "$D/calls.log";;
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
[ "$pw" = "$(cat "$D/macpw" 2>/dev/null || echo testpw)" ] || exit "$(cat "$D/wrong-exit" 2>/dev/null || echo 253)"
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
[ -f "$D/ps-fails" ] && exit 1
/bin/ps "$@" | grep -F "$D/state" | grep -v "grep -F"
exit 0
''',
    # Never reaches the internet.
    'curl': r'''#!/bin/bash
echo "curl $*" >> "$LFG_TEST_DIR/calls.log"
cat "$LFG_TEST_DIR/download" 2>/dev/null || { echo "curl: (6) Could not resolve host" >&2; exit 6; }
''',
    # launchd: asuser runs the rest (as this user here); bootstrap starts the plist's program, bootout stops it.
    'launchctl': r'''#!/bin/bash
D="$LFG_TEST_DIR"
echo "launchctl $1 $2 $3" >> "$D/calls.log"
case "$1" in
  asuser) shift 2; exec "$@";;
  bootstrap)
    [ -f "$D/daemon.pid" ] && kill -0 "$(cat "$D/daemon.pid")" 2>/dev/null && exit 37
    /usr/bin/plutil -extract ProgramArguments json -o "$D/args.json" "$3" || exit 5
    "$LFG_TEST_PY" -I -c 'import json, os, subprocess, sys; a = json.load(open(sys.argv[1])); p = subprocess.Popen(a, stdin=subprocess.DEVNULL, stdout=open(sys.argv[2], "a"), stderr=subprocess.STDOUT, start_new_session=True); open(sys.argv[3], "w").write(str(p.pid))' "$D/args.json" "$D/daemon.out" "$D/daemon.pid"
    ;;
  bootout) [ -f "$D/daemon.pid" ] || exit 3; p="$(cat "$D/daemon.pid")"; rm -f "$D/daemon.pid"; kill "$p" 2>/dev/null; exit 0;;
esac
exit 0
''',
    'tmutil': r'''#!/bin/bash
echo "tmutil $*" >> "$LFG_TEST_DIR/calls.log"
''',
    # The groups this user is in: an admin unless the test says otherwise.
    'id': r'''#!/bin/bash
cat "$LFG_TEST_DIR/groups" 2>/dev/null || echo "staff everyone admin"
''',
}


SANDBOXED = ('SUDO', 'PMSET', 'SYSADMINCTL', 'CAFFEINATE', 'OSASCRIPT', 'IOREG', 'PS', 'ID', 'CURL', 'STATE', 'DEADLINE', 'LOG',
             'STARTED', 'LOCK_BEFORE', 'SHARE', 'HOME', 'LAUNCHCTL', 'TMUTIL', 'KEPT', 'HELPER_TOOLS', 'DAEMONS',
             'HELPER_SOURCE', 'HELPER_DEADLINE', 'CONSOLE')


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix='lfgtest-'))
        os.makedirs(self.d + '/bin')
        for name, body in STUBS.items():
            with open('%s/bin/%s' % (self.d, name), 'w') as f:
                f.write(body)
            os.chmod('%s/bin/%s' % (self.d, name), 0o755)
        self.env = mock.patch.dict(os.environ, {'LFG_TEST_DIR': self.d, 'NO_COLOR': '1',
                                                'LFG_TEST_PY': os.path.realpath(sys.executable)})
        self.env.start()
        b = self.d + '/bin/'
        state = self.d + '/state'
        self.patches = [mock.patch.multiple(
            lfg, SUDO=b + 'sudo', PMSET=b + 'pmset', SYSADMINCTL=b + 'sysadminctl', CAFFEINATE=b + 'caffeinate',
            OSASCRIPT=b + 'osascript', IOREG=b + 'ioreg', IDLE_SECS=2, PS=b + 'ps', ID=b + 'id', ROOT=ME, TICK=1,
            STATE=state, DEADLINE=state + '/until', LOG=state + '/log', STARTED=state + '/started', LOCK_BEFORE=state + '/lock-before',
            CURL=b + 'curl',
            SHARE=self.d + '/share', HOME=self.d + '/home',
            # The helper's places and programs (lfg 1.2.0): all in the sandbox; "root" is this user here.
            LAUNCHCTL=b + 'launchctl', TMUTIL=b + 'tmutil', KEPT=self.d + '/kept', HELPER_TOOLS=self.d + '/tools',
            DAEMONS=self.d + '/daemons', HELPER_SOURCE=self.d + '/driver.py', HELPER_DEADLINE=state + '/until',
            PYTHONS=(), ROOT_UID=os.getuid(), CONSOLE=self.d + '/console'),
            # No helper unless a test puts one in: the old way (a password each time) is what most tests check.
            mock.patch.object(lfg, 'trusted_python', return_value=None)]
        for p in self.patches:
            p.start()
        # Fail closed: nothing below may run if a real program would be used.
        for name in SANDBOXED:
            if not getattr(lfg, name).startswith(self.d + '/'):
                raise SystemExit('refusing to run: %s is not the sandbox stand-in' % name)
        self.write('sleepdisabled', '0')
        self.write('lock', 'immediate')
        self.write('console', '')  # he is logged in at the Mac (its owner is this user)
        self.asked = []
        self.answers = []
        self.ask = mock.patch.object(lfg, 'ask', side_effect=self.fake_ask)
        self.ask.start()
        self.tty = mock.patch.object(lfg, 'terminal', side_effect=lambda: not (self.answers and (
            self.answers[0] is lfg.NoTerminal or isinstance(self.answers[0], lfg.NoTerminal))))
        self.tty.start()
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
        for p in self.patches + [self.env, self.ask, self.menu, self.tty]:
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
    def test_one_password_and_no_touch_id_window(self):
        """Udayan, 26 Dec 2026: "I want one passcode and enter and that's it." (a start showed three windows)"""
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(len(self.asked), 2)
        self.assertTrue([c for c in self.calls() if c.startswith('sudo ')])
        self.assertEqual([c for c in self.calls() if c.startswith(('touch-id-window', 'sudo-on-the'))], [])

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


DRIVER = r"""import json, os, sys
from importlib.machinery import SourceFileLoader
HERE = %r
conf = json.load(open(HERE + '/conf.json'))
lfg = SourceFileLoader('lfg', conf.pop('__lfg__')).load_module()
for k, v in conf.items():
    setattr(lfg, k, tuple(v) if k == 'PYTHONS' else v)
for k in %r:  # fail closed, as the tests do: never a real program or place
    if not str(getattr(lfg, k)).startswith(HERE + '/'):
        raise SystemExit('driver: refusing, %%s is not in the sandbox' %% k)
real = os.path.realpath(sys.executable)
lfg.trusted_python = lambda: real
sys.exit(lfg.main(sys.argv[1:]))
"""


class Helped(Sandbox):
    """lfg 1.2.0: the Mac password once in lfg's lifetime. The helper runs here as this user (a stand-in for
    root), started by the launchctl stand-in from the plist lfg wrote; every program it runs is a stand-in."""

    def setUp(self):
        super().setUp()
        for d in ('tools', 'daemons'):
            os.makedirs('%s/%s' % (self.d, d))
        conf = {k: getattr(lfg, k) for k in SANDBOXED + ('ROOT', 'TICK', 'ROOT_UID')}
        conf['HELPER_LOOK'] = 1  # the helper looks for left-over runs every second here
        conf['PYTHONS'], conf['__lfg__'] = [], lfg.__file__
        with open(self.d + '/conf.json', 'w') as f:
            json.dump(conf, f)
        self.write('driver.py', DRIVER % (self.d, SANDBOXED))
        self.trusted = mock.patch.object(lfg, 'trusted_python', return_value=os.path.realpath(sys.executable))
        self.trusted.start()
        self.uid = os.getuid()
        self.f = lfg.helper_files(self.uid)

    def tearDown(self):
        self.trusted.stop()
        super().tearDown()

    def install(self):
        """The first start: one password, the helper goes in."""
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("won't ask for your Mac password again", self.out)
        self.assertTrue(lfg.helped())
        self.assertEqual([c for c in self.calls() if c.startswith(('touch-id-window', 'sudo-on-the'))], [])
        self.asked = []

    def no_more_asking(self):
        self.answers = [AssertionError('asked for a password')] * 5

    def no_terminal(self):
        self.answers = [lfg.NoTerminal] * 5

    def back_as_before(self, lock='immediate'):
        self.assertTrue(self.wait(lambda: self.loops() == (0, 0), lfg.TICK + 8))
        self.wait(lambda: self.read('sleepdisabled').strip() == '0', 3)  # the end step runs just after its loop
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.assertEqual(self.read('lock').strip(), lock)

    def test_askpass_takes_one_line_and_leaves_the_rest(self):
        """sudo and the helper's install read the same pipe: the second password must still be there."""
        r = subprocess.run([lfg.SH, '-c', 'a=$("$0" askpass); b=$(cat); echo "$a/$b"', os.path.realpath(lfg.__file__)],
                           input='first\nsecond\n', capture_output=True, text=True)
        self.assertEqual(r.stdout, 'first/second\n', r.stderr)

    def test_first_start_puts_the_helper_in_then_nothing_asks_again(self):
        self.install()
        s = lfg.status()
        self.assertEqual((s['kind'], s['sleep_off'], s['lock_off']), ('on', True, True))
        self.assertEqual(self.loops(), (1, 1))
        self.assertIn('helper-end', s['admin'][0]['cmd'])  # the helper's own admin loop, seen by status()
        self.assertEqual(s['cap'], lfg.MAX_HOURS * 3600)
        self.no_more_asking()
        end = lfg.read_end()
        self.assertEqual(self.lfg('+1'), 0, self.out)
        self.assertEqual(lfg.read_end(), end + 3600)
        self.assertEqual(self.lfg('status'), 0)
        self.assertIn('lfg is on', self.out)
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertIn('lfg is off', self.out)
        self.assertEqual(self.loops(), (0, 0))  # at once: `lfg off; lfg uninstall` works as the README says
        self.back_as_before()
        self.assertEqual(self.lfg('1'), 0, self.out)  # a new run, no password
        self.assertEqual(lfg.status()['kind'], 'on')
        self.assertEqual(self.asked, [])

    def test_every_command_works_with_no_terminal(self):
        """Alfred, from a chat: no terminal at all."""
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        self.no_terminal()
        self.assertEqual(self.lfg(), 0, self.out)  # plain lfg: on for 3 hours
        self.assertAlmostEqual(lfg.read_end(), time.time() + 3 * 3600, delta=5)
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertEqual(self.lfg('6'), 0, self.out)
        self.assertEqual(self.lfg('+2'), 0, self.out)
        self.assertAlmostEqual(lfg.read_end(), time.time() + 8 * 3600, delta=5)
        self.assertEqual(self.lfg(), 0, self.out)  # plain lfg while on, no terminal: says how it stands
        self.assertIn('lfg is on', self.out)
        self.assertEqual(self.lfg('status'), 0)
        self.assertEqual(self.lfg('0'), 0, self.out)
        self.back_as_before()
        self.assertEqual(self.asked, [])

    def test_the_list_says_off_needs_no_password(self):
        self.install()
        seen = []
        with mock.patch.object(lfg, 'pick', side_effect=lambda s: seen.append(lfg.choices(s)) or lfg.choices(s)[3]):
            self.assertEqual(self.lfg(), 0, self.out)
        self.assertIn('no password', seen[0][3][3])
        self.back_as_before()
        self.assertEqual(self.asked, [])

    def test_natural_end_puts_the_lock_back_before_lid_sleep_and_opens_no_window(self):
        self.write('lock', '300')
        self.assertEqual(self.lfg('0.0015'), 0, self.out)  # ~5 s
        self.assertEqual(len(self.asked), 1)
        self.back_as_before('300')
        calls = self.calls()
        relock = max(i for i, c in enumerate(calls) if c.startswith('sysadminctl -screenLock 300'))
        sleep_on = max(i for i, c in enumerate(calls) if c.startswith('pmset disablesleep 0'))
        self.assertLess(relock, sleep_on)  # a shut Mac sleeps the moment lid sleep returns: the lock first
        time.sleep(lfg.TICK + 17)  # the keep-awake loop's look for a lock still off
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])

    def test_a_changed_mac_password_is_asked_once_then_never_again(self):
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        self.write('macpw', 'newpw')  # he changed his Mac password
        self.no_terminal()
        self.assertEqual(self.lfg('2'), 1, self.out)
        self.assertIn('Your Mac password changed', self.out)
        self.assertIn('Terminal', self.out)
        self.back_as_before()  # nothing was left changed
        self.asked, self.answers = [], ['newpw']
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        self.assertIn('lfg keeps the new password', self.out)
        self.no_terminal()
        self.asked = []
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        self.assertEqual(self.lfg('1'), 0, self.out)
        self.assertEqual(self.asked, [])

    def test_password_changed_during_a_run(self):
        self.install()
        self.write('macpw', 'newpw')
        self.no_terminal()
        self.assertEqual(self.lfg('off'), 1, self.out)  # lid sleep back; the lock needs the new password
        self.assertIn('Your Mac password changed', self.out)
        self.assertIn('the screen lock is still off', self.out)
        self.assertEqual(self.read('sleepdisabled').strip(), '0')
        self.lfg('status')
        self.assertIn('screen lock is still off', self.out)
        self.answers = ['newpw']
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_a_changed_password_is_asked_even_when_macos_does_not_say_wrong(self):
        """Another macOS may refuse it with another exit code, or with none: lfg off must still have a way out."""
        self.write('wrong-exit', '0')
        self.assertEqual(self.lfg('2'), 0, self.out)
        self.write('macpw', 'newpw')
        self.answers = ['newpw']
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertEqual(self.read('lock').strip(), 'immediate')
        self.no_more_asking()
        self.assertEqual(self.lfg('1'), 0, self.out)

    def test_turning_off_a_run_from_before_the_helper_puts_his_own_lock_setting_back(self):
        for lock in ('300', 'off'):
            self.write('lock', lock)
            with mock.patch.object(lfg, 'trusted_python', return_value=None):  # as lfg 1.1 started it
                self.assertEqual(self.lfg('2'), 0, self.out)
            self.assertEqual(self.read('lock').strip(), 'off')
            self.assertEqual(self.lfg('off'), 0, self.out)  # now by the helper
            self.assertEqual(self.read('lock').strip(), lock)
            self.assertEqual(self.lfg('uninstall'), 0, self.out)

    def test_a_failing_ps_never_ends_a_run(self):
        self.install()
        self.write('ps-fails', '')
        time.sleep(3.5)  # the helper looks every second here
        self.assertEqual((self.read('sleepdisabled').strip(), self.read('lock').strip()), ('1', 'off'))
        os.unlink(self.d + '/ps-fails')
        time.sleep(1.5)
        self.assertEqual(lfg.status()['kind'], 'on')
        self.assertEqual((self.read('sleepdisabled').strip(), self.read('lock').strip()), ('1', 'off'))

    def test_a_natural_end_after_a_password_change_asks_in_one_dialog(self):
        self.assertEqual(self.lfg('0.0015'), 0, self.out)
        self.write('macpw', 'newpw')
        self.write('dialog', 'newpw\n')
        self.assertTrue(self.wait(lambda: self.pw_dialogs(), lfg.TICK + 30))
        self.assertTrue(self.wait(lambda: self.read('lock').strip() == 'immediate', 10))
        self.assertEqual(len(self.pw_dialogs()), 1)
        self.assertEqual(self.read('sleepdisabled').strip(), '0')  # lid sleep came back regardless

    def test_the_password_is_kept_only_in_the_root_only_file(self):
        self.install()
        argv = subprocess.run(['/bin/ps', '-axww', '-o', 'command='], capture_output=True, text=True).stdout
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.assertNotIn(PW, argv)
        found = sorted(os.path.join(p, f) for p, _, fs in os.walk(self.d) for f in fs
                       if f not in STUBS and os.path.isfile(os.path.join(p, f))
                       and PW in open(os.path.join(p, f), errors='ignore').read())
        self.assertEqual(found, [self.f['dir'] + '/password'])
        mode = lambda p: stat.S_IMODE(os.lstat(p).st_mode)
        self.assertEqual((mode(self.f['dir'] + '/password'), mode(self.f['dir']), mode(lfg.KEPT), mode(self.f['sock'])),
                         (0o600, 0o700, 0o711, 0o600))
        self.assertIn('tmutil addexclusion %s' % lfg.KEPT, self.calls())  # never in a Time Machine backup
        plist = plistlib.load(open(self.f['plist'], 'rb'))
        self.assertEqual(plist['ProgramArguments'][1:], ['-I', '-S', '-B', self.f['prog'], 'helper', str(self.uid)])
        self.assertNotIn(PW, open(self.f['plist']).read())

    def test_the_helper_answers_only_its_owner_and_only_its_asks(self):
        self.install()
        before = self.calls()
        for ask in ('on 99999999999 immediate', 'on %d $(touch %s/pwned)' % (time.time() + 60, self.d),
                    'on %d /bin/sh' % (time.time() + 60), 'on 1 immediate', 'run /bin/sh', 'keep', '', 'off now'):
            r = lfg.ask_helper(ask)
            self.assertFalse(r.get('ok'), ask)
        self.assertFalse(os.path.exists(self.d + '/pwned'))
        self.assertEqual(self.calls(), before + [c for c in self.calls()[len(before):] if 'status' in c or 'sudo-u' in c
                                                 or c.startswith(('launchctl asuser', 'caffeinate'))])
        conn = mock.Mock()
        with mock.patch.object(lfg, 'peer', return_value=self.uid + 1):  # someone else's account
            self.assertEqual(lfg.helper_answer(conn, self.uid, [], []), dict(ok=False, why='not yours'))
        conn.recv.assert_not_called()
        self.assertTrue(lfg.helped())

    def test_wrong_passwords_are_checked_a_few_times_only(self):
        self.install()
        for _ in range(lfg.KEEP_TRIES):
            self.assertEqual(lfg.ask_helper('keep', secret='guess').get('why'), 'wrong')
        self.assertEqual(lfg.ask_helper('keep', secret=PW).get('why'), 'wait')

    def test_a_helper_somewhere_not_roots_is_never_asked(self):
        self.install()
        os.chmod(lfg.KEPT, 0o777)  # anyone could have put a socket there
        try:
            self.assertIsNone(lfg.ask_helper('hello'))
            self.assertFalse(lfg.helped())
        finally:
            os.chmod(lfg.KEPT, 0o711)

    def test_the_helper_comes_back_after_a_restart(self):
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        os.kill(int(self.read('daemon.pid')), signal.SIGKILL)  # the Mac restarts...
        os.unlink(self.d + '/daemon.pid')
        self.assertTrue(self.wait(lambda: not lfg.helped(), 5))
        subprocess.run([lfg.LAUNCHCTL, 'bootstrap', 'system', self.f['plist']], check=True)  # ...launchd at boot
        self.assertTrue(self.wait(lfg.helped, 10))
        self.no_terminal()
        self.assertEqual(self.lfg('1'), 0, self.out)
        self.assertEqual(self.asked, [])

    def test_just_after_a_restart_lfg_waits_for_the_helper_instead_of_asking(self):
        """Seen in the test Mac: lfg typed 7 s after boot reached the helper before it was up (~25 s)."""
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        os.kill(int(self.read('daemon.pid')), signal.SIGKILL)
        os.unlink(self.d + '/daemon.pid')
        self.assertTrue(self.wait(lambda: not lfg.helped(), 5))
        later = subprocess.Popen(['/bin/sh', '-c', 'sleep 4; exec "$0" bootstrap system "$1"', lfg.LAUNCHCTL,
                                  self.f['plist']])
        self.no_terminal()
        t = time.time()
        self.assertEqual(self.lfg('1'), 0, self.out)
        self.assertGreater(time.time() - t, 3)
        self.assertEqual(self.asked, [])
        later.wait()

    def test_a_run_from_before_the_helper_is_turned_off_by_it(self):
        with mock.patch.object(lfg, 'trusted_python', return_value=None):  # lfg 1.1: a run with the old loops
            self.assertEqual(self.lfg('2'), 0, self.out)
        self.assertNotIn('helper-end', lfg.status()['admin'][0]['cmd'])
        self.asked = []
        self.assertEqual(self.lfg('off'), 0, self.out)  # the password, once: the helper goes in and turns it off
        self.assertEqual(len(self.asked), 1)
        self.back_as_before()
        time.sleep(1.5)
        self.assertFalse([c for c in self.calls() if c.startswith('osascript')])
        self.no_more_asking()
        self.assertEqual(self.lfg('1'), 0, self.out)

    def test_a_made_up_root_loop_is_not_believed(self):
        """Review: any account can start a setuid program under a made-up name that ps shows as root. Its real
        uid stays the caller's, so neither status nor the helper takes it for a run."""
        fake = dict(pid=99999, ppid=1, user=lfg.ROOT, ruid=self.uid + 7, age=5,
                    cmd='%s -c : lfg-root %s 20 1 x %d x' % (lfg.SH, lfg.DEADLINE, lfg.MAX_HOURS * 3600))
        with mock.patch.object(lfg, 'processes', return_value=[fake]):
            self.assertEqual(lfg.helper_loops(self.uid), [])
            self.assertEqual(lfg.status()['admin'], [])

    def test_a_run_no_loop_looks_after_is_put_back_by_the_helper(self):
        """Review: a restart (or killed loops) left the lock and lid sleep off. The helper puts them back."""
        self.install()
        for p in lfg.status()['admin']:
            os.kill(p['pid'], signal.SIGKILL)  # the loops die, as in a restart
        self.assertTrue(self.wait(lambda: self.read('sleepdisabled').strip() == '0'
                                  and self.read('lock').strip() == 'immediate', 10))
        self.no_more_asking()
        self.assertEqual(self.lfg('1'), 0, self.out)  # a new run; then the Mac "restarts": helper and loops die
        os.kill(int(self.read('daemon.pid')), signal.SIGKILL)
        os.unlink(self.d + '/daemon.pid')
        for p in lfg.status()['admin']:
            os.kill(p['pid'], signal.SIGKILL)
        self.assertEqual((self.read('sleepdisabled').strip(), self.read('lock').strip()), ('1', 'off'))
        subprocess.run([lfg.LAUNCHCTL, 'bootstrap', 'system', self.f['plist']], check=True)  # launchd at boot
        self.assertTrue(self.wait(lambda: self.read('sleepdisabled').strip() == '0'
                                  and self.read('lock').strip() == 'immediate', 15))

    def test_nobody_logged_in_lid_sleep_now_the_lock_once_he_is(self):
        """Test Mac: before anyone logs in, macOS says 'immediate' whatever the lock is. The helper must not
        believe it: lid sleep back at once, the lock only once he is logged in."""
        self.install()
        os.chmod(self.d + '/console', 0o644)
        with mock.patch.object(lfg, 'CONSOLE', '/dev/null'):  # root's: "nobody logged in"
            self.assertIsNone(lfg.his_lock(self.uid))
        conf = json.load(open(self.d + '/conf.json'))
        conf['CONSOLE'] = self.d + '/no-console'  # the helper too: nobody logged in
        json.dump(conf, open(self.d + '/conf.json', 'w'))
        os.kill(int(self.read('daemon.pid')), signal.SIGKILL)  # a restart: helper and loops gone
        os.unlink(self.d + '/daemon.pid')
        for p in lfg.status()['admin']:
            os.kill(p['pid'], signal.SIGKILL)
        subprocess.run([lfg.LAUNCHCTL, 'bootstrap', 'system', self.f['plist']], check=True)
        self.assertTrue(self.wait(lambda: self.read('sleepdisabled').strip() == '0', 10))
        time.sleep(2.5)
        self.assertEqual(self.read('lock').strip(), 'off')  # not touched while nobody is logged in
        self.write('no-console', '')  # he logs in
        self.assertTrue(self.wait(lambda: self.read('lock').strip() == 'immediate', 10))

    def test_the_lock_to_put_back_is_read_by_the_helper_not_told_by_the_asker(self):
        """Review: an asker saying 'it was off' must not leave the lock off after the run."""
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        lfg.write_end(int(time.time()) + 3600)
        self.assertTrue(lfg.ask_helper('on %d off' % (time.time() + 3600)).get('ok'))
        self.assertEqual(self.read('lock').strip(), 'off')
        self.assertTrue(lfg.ask_helper('off off').get('ok'))  # and says so again: the helper's own record wins
        self.assertEqual(self.read('lock').strip(), 'immediate')

    def test_a_failed_pmset_leaves_nothing_half_on(self):
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        self.write('fail_pmset', '1')
        self.no_more_asking()
        self.assertEqual(self.lfg('1'), 1, self.out)
        self.back_as_before()

    def test_the_helper_log_is_his_alone(self):
        self.install()
        st = os.lstat(self.f['log'])
        self.assertEqual((stat.S_IMODE(st.st_mode), st.st_uid), (0o600, self.uid))

    def test_uninstall_takes_the_helper_and_the_password_away(self):
        self.install()
        self.assertEqual(self.lfg('uninstall'), 1, self.out)  # refused while on, as before
        self.assertTrue(lfg.helped())
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        self.no_terminal()
        self.assertEqual(self.lfg('uninstall'), 0, self.out)
        for k in ('plist', 'prog', 'sock', 'log', 'dir'):
            self.assertFalse(os.path.lexists(self.f[k]), k)
        self.assertFalse(os.path.exists(lfg.KEPT))
        self.assertTrue(self.wait(lambda: not os.path.exists(self.d + '/daemon.pid'), 5))  # it took itself out
        self.assertEqual(self.asked, [])

    def test_uninstall_with_a_helper_that_does_not_answer_asks_once(self):
        self.install()
        self.assertEqual(self.lfg('off'), 0, self.out)
        self.back_as_before()
        os.kill(int(self.read('daemon.pid')), signal.SIGKILL)
        self.assertTrue(self.wait(lambda: not lfg.helped(), 5))
        self.assertEqual(self.lfg('uninstall'), 0, self.out)
        self.assertEqual(len(self.asked), 1)
        self.assertFalse(lfg.helper_present())

    def test_no_python_only_root_can_change_keeps_the_old_way(self):
        with mock.patch.object(lfg, 'trusted_python', return_value=None):
            self.assertEqual(self.lfg('2'), 0, self.out)
            self.assertNotIn('keeps it', self.out)
            self.assertFalse(lfg.helper_present())
            self.assertEqual(self.lfg('off'), 0, self.out)
            self.assertEqual(len(self.asked), 2)

    def test_new_lines_fit_80_columns(self):
        texts = [' ' * 5 + lfg.KEEP_NOTE] + [' ' * 5 + w for w in lfg.WHY.values()]
        texts += ["  ✓  lfg won't ask for your Mac password again  ·  lfg uninstall takes it away",
                  "  !  lfg couldn't keep it, so it asks again next time  ·  see ~/.lfg/log",
                  '  ✦  Your Mac password changed since lfg kept it',
                  '     Type your Mac password once; lfg keeps it instead.',
                  '  !  Your Mac password changed since lfg kept it  ·  type lfg in Terminal once',
                  '  !  macOS no longer takes the password lfg kept  ·  type lfg in Terminal once',
                  "  !  Nothing was removed  ·  lfg's helper is still here · try it in Terminal",
                  '  ✓  lfg keeps the new password  ·  it won\'t ask again']
        for t in texts:
            self.assertLess(len(t), 80, t)
        for t in texts:
            self.assertIn(t.split('  ·  ')[0].strip(' ✓!✦'), open(lfg.__file__).read().replace("\\'", "'"))


class Trust(unittest.TestCase):
    """What the helper may run on: nothing anyone but root could change."""

    def test_root_tree(self):
        d = os.path.realpath(tempfile.mkdtemp(prefix='lfgtrust-'))
        try:
            os.makedirs(d + '/fw/Versions/3.9/bin')
            open(d + '/fw/Versions/3.9/bin/python3', 'w').close()
            os.symlink('Versions/3.9', d + '/fw/Current')
            for p, _, fs in os.walk(d):
                os.chmod(p, 0o755)
            with mock.patch.object(lfg, 'ROOT_UID', os.getuid()):
                ok = all(not (os.lstat(a).st_mode & 0o022) for a in ('/', os.path.dirname(d)))
                if not ok:
                    self.skipTest('a folder above the temp folder is group-writable here')
                self.assertTrue(lfg.root_tree(d + '/fw'))
                os.chmod(d + '/fw/Versions/3.9/bin/python3', 0o664)
                self.assertFalse(lfg.root_tree(d + '/fw'))  # a file others may change
                os.chmod(d + '/fw/Versions/3.9/bin/python3', 0o644)
                os.symlink('/tmp', d + '/fw/out')
                self.assertFalse(lfg.root_tree(d + '/fw'))  # a link out to a place anyone may change
                os.unlink(d + '/fw/out')
                os.chmod(d + '/fw', 0o775)
                self.assertFalse(lfg.root_only(d + '/fw/Versions/3.9/bin/python3'))  # a folder above it
            self.assertFalse(lfg.root_tree(d + '/fw'))  # not root's at all
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_the_real_python_is_judged_as_expected(self):
        """Read-only look at this Mac's own Command Line Tools Python (nothing is run as root)."""
        clt = '/Library/Developer/CommandLineTools/usr/bin/python3'
        if not os.path.exists(clt):
            self.skipTest('no Command Line Tools here')
        with mock.patch.object(lfg, 'PYTHONS', (clt,)):
            self.assertEqual(lfg.trusted_python(), os.path.realpath(clt))
        with mock.patch.object(lfg, 'PYTHONS', (os.path.realpath(sys.executable),)):
            if not lfg.root_only(os.path.realpath(sys.executable)):
                self.assertIsNone(lfg.trusted_python())  # e.g. Homebrew's: he could change it

    def test_the_install_refuses_anyone_but_root(self):
        with mock.patch.object(lfg, 'ROOT_UID', 0):
            if os.getuid() != 0:
                self.assertEqual(lfg.helper_install([str(os.getuid())]), 2)

    def test_the_loops_are_one_line_and_keep_the_marks_older_lfgs_read(self):
        for loop in (lfg.HELPER_LOOP, lfg.USER_LOOP):
            self.assertNotIn('\n', loop)
            self.assertNotIn('grep', loop)
        self.assertIn('cap=$5', lfg.HELPER_LOOP)
        self.assertIn('cap=$5', lfg.USER_LOOP)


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
