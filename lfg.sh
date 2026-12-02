#!/usr/bin/env bash
# lfg, in one file. Install it with:   bash lfg.sh
# or, from anywhere:   curl -fsSL https://raw.githubusercontent.com/udayanwalvekar/lfg/main/lfg.sh | bash
#
# What it does: puts lfg on this Mac (the program goes in ~/.local/share/lfg, the command in a folder already on
# your PATH), then opens a short welcome that offers to switch it on. lfg keeps the Mac awake with the lid shut
# for a few hours, then puts sleep and the screen lock back. It updates itself about once a day, like Claude Code.
# Nothing is downloaded: the program is inside this file. Installing changes no Mac settings; lfg itself does,
# only when you run it and type your password.
# Remove it all again with:   lfg uninstall
set -euo pipefail

SHARE="${HOME}/.local/share/lfg"

fail() { printf 'lfg install: %s\n' "$*" >&2; exit 1; }
note() { printf '%s\n' "$*"; }

[ "$(uname -s)" = "Darwin" ] || fail "lfg works on macOS only."

# Python 3.9 or newer, without setting off the "install developer tools" pop-up (/usr/bin/python3 is only a
# stand-in until those tools are installed). Fixed places first: a python3 early on PATH is often a pyenv or asdf
# shim (a small script) or a virtualenv that may be deleted later. An update says which Python runs lfg now
# (LFG_PYTHON): that one first, so an update never moves lfg to another Python by itself.
PY=""
for c in ${LFG_PYTHON:+"$LFG_PYTHON"} /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3 python3; do
  p="$(command -v "$c" 2>/dev/null || true)"
  [ -n "$p" ] || continue
  if [ "$p" = "/usr/bin/python3" ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
  "$p" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null || continue
  # A #! line can't point at another script (bash would run the program itself as shell): the real Python then.
  if [ "$(head -c 2 "$p" 2>/dev/null)" = '#!' ]; then
    p="$("$p" -I -c 'import sys; print(sys.executable)' 2>/dev/null || true)"
    if [ -z "$p" ] || [ ! -x "$p" ] || [ "$(head -c 2 "$p" 2>/dev/null)" = '#!' ]; then continue; fi
  fi
  PY="$p"
  break
done
[ -n "$PY" ] || fail "lfg needs Python 3.9 or newer. Get it with: xcode-select --install   (then run this again)"

mkdir -p "$SHARE"
# A new file of its own (two installs at once, say an update and Alfred's setup, never share one). No EXIT trap
# to clean it up: macOS's bash 3.2 then exits 0 on the syntax error a cut-short file ends in, and that error is
# what stops a broken download. A copy left by a cut-short file is cleared by the next install, after an hour.
find "$SHARE" -maxdepth 1 -name '.lfg.new.*' -mmin +60 -exec rm -f {} + 2>/dev/null || true
NEW="$(mktemp "${SHARE}/.lfg.new.XXXXXX")"
{ printf '#!%s -I\n' "$PY"  # the Python found above, by its path
  cat <<'LFG_PROGRAM_END'
"""lfg: keep the Mac awake with the lid shut (and the screen unlocked) for a few
hours, then put sleep and the screen lock back.

  lfg            on for 3 hours. Already on? Shows when it started, when it
                 ends and how long is left, then: add 3 h, add 6 h, add any
                 number of hours (Custom), turn off, or leave it.
  lfg 6          on for 6 hours from now (never cuts a longer run short)
  lfg +2         add 2 hours to the current end
  lfg 0 | off    off now: sleep and the screen lock come back
  lfg status     say whether it is on; changes nothing
  lfg update     get the newest lfg now (it also updates itself, once a day;
                 lfg update off stops that, lfg update on starts it again)
  lfg uninstall  remove lfg from this Mac

Your Mac password is asked once, when you turn lfg on. Extending and turning it off need no password, so an
agent can extend it while you are away (`lfg +3`).

lfg updates itself, like Claude Code: about once a day, when you use it, it looks for a newer lfg in the
background and installs it for next time. `lfg update off` turns that off, `lfg update on` back on.

How it works: one time on disk (~/.lfg/until) says when it ends. Two small background loops read it every
5 seconds: one (run as admin) turns lid sleep back on when the time has passed, the other keeps the Mac
awake until then and, at the end, turns the screen lock back on with the password you typed at the start
(lid sleep comes back a few seconds after it).
It holds that password in memory only (never on disk or on a command line) and forgets it then; if macOS
won't take it, a Terminal window asks for it. Extending = writing a later time; nothing is restarted.
https://github.com/udayanwalvekar/lfg
"""
import datetime, fcntl, getpass, os, pwd, re, select, shutil, signal, stat, subprocess, sys, tempfile, termios, time, tty

# Digits and dots only, and nothing after it on the line: older lfgs run the update and look for exactly this.
VERSION = '1.2.0'
REPO = 'udayanwalvekar/lfg'
LATEST = 'https://raw.githubusercontent.com/%s/main/lfg.sh' % REPO
CHECK_EVERY = 24 * 3600  # how often lfg looks for a newer lfg by itself

HOME = os.path.expanduser('~')
STATE = os.path.join(HOME, '.lfg')
SHARE = os.path.join(HOME, '.local', 'share', 'lfg')  # where the installer puts the program
DEADLINE = os.path.join(STATE, 'until')
STARTED = os.path.join(STATE, 'started')  # when the current run began (kept across extends)
LOCK_BEFORE = os.path.join(STATE, 'lock-before')  # the screen lock as it was before lfg: immediate, seconds, off
LOG = os.path.join(STATE, 'log')
SUDO, PMSET, SYSADMINCTL, ID = '/usr/bin/sudo', '/usr/bin/pmset', '/usr/sbin/sysadminctl', '/usr/bin/id'
CAFFEINATE, OSASCRIPT, PS, SH = '/usr/bin/caffeinate', '/usr/bin/osascript', '/bin/ps', '/bin/sh'
CURL, NOTHING = '/usr/bin/curl', '/usr/bin/true'
ROOT = 'root'  # the user the admin loop runs as
TICK = 5  # seconds between the loops' looks at the end time (lfg off waits for the admin loop's next look)
GRACE = 3  # looks the admin loop waits after a natural end, so the screen lock is back before lid sleep
LOOP_WAIT = 30  # how long lfg waits for loops to finish (loops started by lfg 1.1.0 and older look every 20 s)
DEFAULT_HOURS = 3
MAX_HOURS = 72  # an end further away than this is refused here and ignored by the loops (a typo, not a wish)
TRIES = 3

# The two loops, each ONE line (ps prints a command on one line; a newline inside would break reading it back).
# Args: $1 end-time file, $2 seconds between looks, $3 the end time at start, $4 program, $5 furthest end allowed.
# A file that is missing, not a plain file (a pipe, a link), half-written or not a plain time keeps the last
# good end: the run never stops early because of a bad read, and never runs on forever either. 0 = stop now.
_READ = ('e=; if [ -f "$f" ] && [ ! -L "$f" ]; then e=$(/usr/bin/head -c 12 "$f" 2>/dev/null); fi; '
         'now=$(/bin/date +%s); '
         'case $e in ""|*[!0-9]*|???????????*) e=$good;; esac; '
         '[ "$e" -gt $((now + cap)) ] && e=$good; good=$e; [ "$now" -ge "$e" ] && break; ')
# As admin: lid sleep comes back once the end has passed, $6 seconds later at a natural end, so the keep-awake
# loop has put the screen lock back first (a Mac whose lid is shut sleeps the moment lid sleep returns). 0 = now.
ROOT_LOOP = ('f=$1; tick=$2; good=$3; pmset=$4; cap=$5; g=${6:-0}; '
             'while :; do ' + _READ.replace('[ "$now" -ge "$e" ] && break; ',
                                             '[ "$e" -eq 0 ] && break; [ "$now" -ge $((e + g)) ] && break; ') +
             '/bin/sleep "$tick"; done; "$pmset" -a disablesleep 0')
# As him: keep the Mac awake (caffeinate ends by itself if this loop is killed), and at the end (natural or
# lfg off) put the screen lock back as it was ($10), with the password lfg handed it on stdin when it started.
# The password lives only in this shell's memory: read with the read builtin, given to sysadminctl through a
# pipe from the printf builtin (never a here-doc, which bash 3.2 writes to a temp file, never an argument).
# If the lock is still off after that, a natural end opens a Terminal window that asks for the password
# ($6 osascript, or a program that does nothing when the lock was off before lfg); after lfg off, lfg itself
# sees it and asks. Screen lock off before lfg ($10 = off): nothing to put back.
HOLDS = 'IFS= read -r pw;'  # in the command line of a keep-awake loop that holds the password (lfg 1.2.0 and up)
USER_LOOP = ('f=$1; tick=$2; good=$3; caff=$4; cap=$5; osa=$6; sa=$9; was=${10}; log=${11}; c=; pw=; r=; ' + HOLDS +
             ' exec </dev/null; '
             'while :; do ' + _READ +
             'if [ -z "$c" ] || ! kill -0 "$c" 2>/dev/null; then "$caff" -dimsu -t 259200 -w $$ & c=$!; fi; '
             '/bin/sleep "$tick"; done; '
             '[ -n "$c" ] && kill "$c" 2>/dev/null; '
             'if [ "$was" != off ]; then '
             'if [ -n "$pw" ]; then printf "%s\\n" "$pw" | "$sa" -screenLock "$was" -password - >/dev/null 2>&1; '
             'r=$?; else r=none; fi; pw=; '
             'echo "$(/bin/date "+%Y-%m-%d %H:%M:%S")  screen lock back to $was with the held password: $r" >>"$log"; '
             'case $("$sa" -screenLock status 2>&1) in *"screenLock is off"*) '
             'echo "$(/bin/date "+%Y-%m-%d %H:%M:%S")  screen lock still off" >>"$log"; '
             '[ "$e" -ne 0 ] && "$osa" -e "$7" -e "$8";; esac; fi; pw=')
def relock(value):
    """The Terminal window's script, only when the held password didn't put the lock back at a natural end:
    the screen lock back to `value` (immediate or seconds, already checked to be one of those)."""
    return ('tell application "Terminal" to do script "echo; echo \'  lfg is over. Type your Mac password to turn '
            'the screen lock back on.\'; sysadminctl -screenLock %s -password -"' % value)

# ---- looks (same colours as ccd / ccdm) ------------------------------------------------------------------
TEAL, SKY, AMBER = (45, 212, 191), (56, 189, 248), (251, 191, 36)
STOPS = [(45, 212, 191), (56, 189, 248), (167, 139, 250), (244, 114, 182), (251, 113, 133)]
TRACK = (43, 45, 58)
EIGHTHS = ['', '▏', '▎', '▍', '▌', '▋', '▊', '▉']
TRUECOLOR = os.environ.get('COLORTERM') in ('truecolor', '24bit')


def colour(c, back=False):
    kind = 48 if back else 38
    if TRUECOLOR:
        return '%d;2;%d;%d;%d' % ((kind,) + tuple(c))
    if max(c) - min(c) < 24:  # a grey: the 24-step grey ramp is closer than the colour cube
        return '%d;5;%d' % (kind, 232 + min(23, max(0, round((sum(c) / 3 - 8) / 10))))
    return '%d;5;%d' % (kind, 16 + 36 * round(c[0] / 51) + 6 * round(c[1] / 51) + round(c[2] / 51))


def heat(t):
    x = min(max(t, 0), 1) * (len(STOPS) - 1)
    i = min(int(x), len(STOPS) - 2)
    return tuple(round(a + (b - a) * (x - i)) for a, b in zip(STOPS[i], STOPS[i + 1]))


def bar(done, width):
    """How much of the run has gone, as (text, style) pieces: gradient fill, a fractional tip, the track
    (the same bar as ccdm's usage bars)."""
    cells = min(max(done, 0), 1) * width
    full = int(cells)
    part = EIGHTHS[int((cells - full) * 8)]
    out = []
    for i in range(full):
        c = colour(heat(int(i / width * 24) / 23))
        if out and out[-1][1] == c:
            out[-1] = (out[-1][0] + '█', c)
        else:
            out.append(('█', c))
    if part:
        out.append((part, colour(heat(max(done, 0.01))) + ';' + colour(TRACK, back=True)))
    out.append(('█' * (width - full - (1 if part else 0)), colour(TRACK)))
    return out


def line(pieces, out=None):
    """Print (text, style) pieces as one line. In a terminal: coloured and cut at the window edge (never
    wraps). Anywhere else (an agent, a pipe): plain text, whole."""
    out = out or sys.stdout
    if out.isatty():
        try:
            cols = os.get_terminal_size(out.fileno()).columns
        except OSError:
            cols = 80
        print(paint(pieces, cols), file=out, flush=True)
    else:
        print(''.join(t for t, _ in pieces), file=out, flush=True)


def say(mark, text, note='', style=None, out=None):
    """One line of output: a coloured mark, the words, an optional dim note."""
    line([('  %s  ' % mark, (style or colour(TEAL)) + ';1'), (text, '')] + ([('  ·  ' + note, '2')] if note else []), out)


def aside(text, out=None):
    """A dim second line under the one above."""
    line([('     ' + text, '2')], out)


def clock(epoch, now=None):
    """'00:30', '12:14 tomorrow', '12:14 Tue'."""
    now = now or time.time()
    t, today = datetime.datetime.fromtimestamp(epoch), datetime.datetime.fromtimestamp(now).date()
    days = (t.date() - today).days
    return t.strftime('%H:%M') + ('' if days <= 0 else ' tomorrow' if days == 1 else t.strftime(' %a'))


def span(secs):
    m = max(0, round(secs / 60))
    h, m = divmod(m, 60)
    return '%dh %02dm' % (h, m) if h else '%dm' % m


def since(epoch, now=None):
    """'21:14' today, '21:14 yesterday', '21:14 Sat'."""
    now = now or time.time()
    t, today = datetime.datetime.fromtimestamp(epoch), datetime.datetime.fromtimestamp(now).date()
    days = (today - t.date()).days
    return t.strftime('%H:%M') + ('' if days <= 0 else ' yesterday' if days == 1 else t.strftime(' %a'))


def hours_words(h):
    return ('%g hour' % h) + ('' if h == 1 else 's')


# ---- what is running -------------------------------------------------------------------------------------
def log(text):
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        with open(LOG, 'a') as f:
            f.write('%s  %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), text))
    except OSError:
        pass


def run(args, pw=None, **kw):
    """Run a program; the password, if any, goes in on stdin only (never on a command line)."""
    try:
        return subprocess.run(args, input=(pw + '\n') if pw is not None else None, text=True,
                              capture_output=True, timeout=kw.pop('timeout', 30), **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 99, '', str(e))


def seconds(etime):
    """ps elapsed time [[dd-]hh:]mm:ss -> seconds."""
    days, _, rest = etime.rpartition('-')
    parts = [int(p) for p in rest.split(':')]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def processes():
    out = []
    for line in run([PS, '-axww', '-o', 'pid=,ppid=,user=,etime=,command=']).stdout.splitlines():
        bits = line.split(None, 4)
        if len(bits) == 5 and bits[0].isdigit():
            try:
                out.append(dict(pid=int(bits[0]), ppid=int(bits[1]), user=bits[2], age=seconds(bits[3]), cmd=bits[4]))
            except ValueError:
                continue
    return out


def read_time(path):
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with open(path) as f:
            text = f.read(12).strip()
    except OSError:
        return None
    return int(text) if text.isdigit() and len(text) <= 10 else None


def write_text(path, text):
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE, prefix='.time-')
    with os.fdopen(fd, 'w') as f:
        f.write(text + '\n')
    os.replace(tmp, path)  # all at once: a loop never reads half a number


def write_time(path, epoch):
    write_text(path, '%d' % epoch)


def read_end():
    return read_time(DEADLINE)


def write_end(epoch):
    write_time(DEADLINE, epoch)


def sleep_disabled():
    m = re.search(r'SleepDisabled\s+(\d)', run([PMSET, '-g']).stdout)
    return bool(m and m.group(1) == '1')


def lock_setting():
    """The screen lock now: 'off', 'immediate', a number of seconds (as text), or None if macOS didn't say."""
    r = run([SYSADMINCTL, '-screenLock', 'status'])
    text = r.stdout + r.stderr
    if 'screenLock is off' in text:
        return 'off'
    m = re.search(r'screenLock delay is (immediate|\d{1,6})\b', text)
    return m.group(1) if m else None


def lock_off():
    return lock_setting() == 'off'


def read_lock_before():
    try:
        if not stat.S_ISREG(os.lstat(LOCK_BEFORE).st_mode):
            return None
        with open(LOCK_BEFORE) as f:
            v = f.read(12).strip()
    except OSError:
        return None
    return v if v in ('off', 'immediate') or (v.isdigit() and len(v) <= 6) else None


def remember_lock(now):
    """Before a run turns the screen lock off: keep how it was, to put it back exactly so. A lock that is off
    only because an earlier run's lock window was ignored keeps the setting saved back then."""
    if now is None or (now == 'off' and read_lock_before() is not None):
        return
    write_text(LOCK_BEFORE, now)


def status():
    """Everything lfg needs to know, read from the Mac itself (live processes + the lid-sleep setting)."""
    now, me = time.time(), pwd.getpwuid(os.getuid()).pw_name
    procs = processes()
    mine = lambda p, name: p['cmd'].startswith(SH + ' -c ') and (' %s %s ' % (name, DEADLINE)) in p['cmd']
    s = dict(now=now, admin=[p for p in procs if p['user'] == ROOT and mine(p, 'lfg-root')],
             awake=[p for p in procs if p['user'] == me and mine(p, 'lfg-user')],
             sleep_off=sleep_disabled(), lock=lock_setting(), lock_was=read_lock_before(), end=read_end())
    s['lock_off'] = s['lock'] == 'off'
    # This run puts the screen lock back by itself (its loop holds the password): lfg off needs no password.
    s['holds'] = any(HOLDS in p['cmd'] for p in s['awake'])
    # Off because of lfg (it was on before a run), not because that is how he keeps it.
    s['lock_left_off'] = s['lock_off'] and s['lock_was'] not in (None, 'off')
    s['started'] = None
    if s['admin'] and s['end'] and s['end'] > now:
        s['kind'], s['until'] = 'on', s['end']
        first = read_time(STARTED)
        loop = now - max(p['age'] for p in s['admin'])
        s['started'] = first if first and first <= now else loop
    elif s['sleep_off']:
        s['kind'], s['until'] = 'stuck', None
    else:
        s['kind'], s['until'] = 'off', None
    return s


def describe(s, out=None):
    if s['kind'] == 'on':
        left = s['until'] - s['now']
        say('✦', 'lfg is on until ' + clock(s['until'], s['now']), span(left) + ' left', out=out)
        aside('Started %s, %s ago' % (since(s['started'], s['now']), span(s['now'] - s['started'])), out)
        if not s['sleep_off']:
            aside('But lid sleep is back ON: something else changed it. lfg 0, then lfg, sets it right.', out)
    elif s['kind'] == 'stuck' and (s['admin'] or s['awake']):  # its end has passed: the loops are finishing
        say('·', 'lfg is finishing', 'sleep and the screen lock come back in a few seconds', style='2', out=out)
    elif s['kind'] == 'stuck':
        say('!', 'Lid sleep is off and nothing will turn it back on', style=colour(AMBER), out=out)
        aside('Left over from an earlier run, or set by something else. lfg starts a fresh run; lfg off puts it back.', out)
    else:
        say('·', 'lfg is off', 'lfg = 3 hours, lfg 6 = 6 hours', style='2', out=out)
    if s['kind'] in ('off', 'stuck') and s['lock_left_off']:
        say('!', 'The screen lock is still off', 'lfg off turns it back on', style=colour(AMBER), out=out)


# ---- the password, once ----------------------------------------------------------------------------------
class NoTerminal(Exception):
    pass


def ask(prompt):
    """Read the password from the terminal itself, never from piped input. getpass puts echo back even on
    Ctrl-C."""
    try:
        os.close(os.open('/dev/tty', os.O_RDWR))
    except OSError:
        raise NoTerminal
    return getpass.getpass(prompt)


def is_admin():
    """In the admin group (out of the box, only admins can use sudo). If id can't tell, assume so."""
    r = run([ID, '-Gn'])
    return r.returncode != 0 or 'admin' in r.stdout.split()


def password(why, more=''):
    """His Mac password, checked with sudo before anything changes. None if he gave up."""
    say('✦', why)
    if more:
        aside(more)
    for left in range(TRIES, 0, -1):
        pw = ask('     Mac password: ')
        if run([SUDO, '-S', '-p', '', '-k', '-v'], pw).returncode == 0:
            # -k first: the check really checks this password, not a sudo still remembered from earlier
            log('password ok')
            return pw
        log('password refused')
        if not is_admin():  # no password would do: say why instead of asking again
            say('!', 'lfg needs an admin account on this Mac', 'yours is a standard account · nothing changed',
                style=colour(AMBER))
            aside('Keeping the Mac awake with the lid shut is a setting only an admin can change.')
            return None
        if left > 1:
            say('!', "That password didn't work", '%d more %s' % (left - 1, 'try' if left == 2 else 'tries'),
                style=colour(AMBER))
    say('!', 'Password not accepted', 'nothing changed', style=colour(AMBER))
    return None


# ---- doing it --------------------------------------------------------------------------------------------
class Busy:
    """Ctrl-C waits while the Mac's settings are being changed, so a run is never left half made."""

    def __enter__(self):
        self.old = signal.signal(signal.SIGINT, signal.SIG_IGN)

    def __exit__(self, *exc):
        signal.signal(signal.SIGINT, self.old)


def wait_for(test, secs=5):
    stop = time.time() + secs
    while time.time() < stop:
        s = status()
        if test(s):
            return s
        time.sleep(0.25)
    return status()


def screen_lock(pw, want):
    """Screen lock to `want` (off, immediate or seconds), with the password on stdin. Judged by reading it back;
    if the piped password was not taken, sysadminctl asks in the terminal itself."""
    done = (lambda: lock_off()) if want == 'off' else (lambda: not lock_off())
    if done():
        return True
    r = run([SYSADMINCTL, '-screenLock', want, '-password', '-'], pw)
    log('screen lock %s: exit %d' % (want, r.returncode))
    if done():
        return True
    say('!', 'The screen lock needs your password once more', 'macOS did not take it the first time',
        style=colour(AMBER))
    try:
        subprocess.run([SYSADMINCTL, '-screenLock', want, '-password', '-'], stdin=open('/dev/tty'), timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return done()


def start(end, pw):
    """Make lfg run until `end`. Reads the Mac afresh: what was on screen before the password may be stale.
    The admin loop comes first, so lid sleep is only switched off once something will switch it back on.
    Returns the status afterwards; the caller reports from that, never from what it hoped."""
    s = status()
    if (s['admin'] or s['awake']) and s['kind'] != 'on':
        # Loops whose end has passed (or that were told to stop) are about to finish and put sleep back.
        # Let them go first, so their "sleep back on" cannot land after this run's "sleep off".
        s = wait_for(lambda x: not x['admin'] and not x['awake'], LOOP_WAIT)
    write_end(end)
    log('end set to %s' % clock(end))
    # When this run began: carried over from a run already going, else now.
    write_time(STARTED, int(s['started'] if s['kind'] == 'on' and s['started'] else time.time()))
    remember_lock(s['lock'])
    was = read_lock_before() or 'immediate'
    if not s['admin']:
        subprocess.run([SUDO, '-S', '-p', '', '-b', SH, '-c', ROOT_LOOP, 'lfg-root', DEADLINE, str(TICK), str(end),
                        PMSET, str(MAX_HOURS * 3600), str(GRACE * TICK)], input=pw + '\n', text=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, timeout=30)
        if not wait_for(lambda x: x['admin'])['admin']:
            log('admin loop did not start: nothing else changed')
            return status()
    r = run([SUDO, '-S', '-p', '', PMSET, '-a', 'disablesleep', '1'], pw)
    log('lid sleep off: exit %d' % r.returncode)
    if not s['awake']:
        loop = subprocess.Popen([SH, '-c', USER_LOOP, 'lfg-user', DEADLINE, str(TICK), str(end), CAFFEINATE,
                                 str(MAX_HOURS * 3600), NOTHING if was == 'off' else OSASCRIPT,
                                 'tell application "Terminal" to activate', relock(was), SYSADMINCTL, was, LOG],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, text=True)
        try:  # the password, on its stdin only: the loop puts the screen lock back with it at the end
            loop.stdin.write(pw + '\n')
            loop.stdin.close()
        except OSError:
            log('could not hand the password to the keep-awake loop: the end will ask for it')
    screen_lock(pw, 'off')
    new = wait_for(lambda x: x['admin'] and x['awake'] and x['sleep_off'])
    log('loops: admin %s, awake %s, lid sleep off %s, screen lock off %s'
        % (bool(new['admin']), bool(new['awake']), new['sleep_off'], new['lock_off']))
    return new


def lock_bad(s):
    """The screen lock is off, and it wasn't before lfg (no record: on is the safe side)."""
    return s['lock_off'] and (s['lock_was'] or 'immediate') != 'off'


def put_back(s):
    """Nothing of a run is left: no loops, lid sleep on, the screen lock as it was."""
    return not s['admin'] and not s['awake'] and not s['sleep_off'] and not lock_bad(s)


def free_off(s):
    """The loops still running can put back everything that is left, with no password: lid sleep (the admin
    loop) and the screen lock (a keep-awake loop that holds the password). Also true in the seconds after a
    natural end while they are finishing."""
    if not (s.get('admin') or s.get('awake')):
        return False
    return (not lock_bad(s) or s.get('holds')) and (not s['sleep_off'] or bool(s.get('admin')))


def turn_off_free():
    """This run's loops put everything back by themselves: the admin loop lid sleep, the keep-awake loop the
    screen lock with the password it holds. 0 tells them to, at their next look. The keep-awake loop puts the
    lock back before it ends, so once both loops are gone the answer is in."""
    write_end(0)
    log('off (no password): told the loops')
    new = wait_for(lambda x: not x['admin'] and not x['awake'], LOOP_WAIT)
    log('off (no password): loops %s, lid sleep off %s, screen lock off %s'
        % (bool(new['admin'] or new['awake']), new['sleep_off'], new['lock_off']))
    return new


def turn_off(pw):
    write_end(0)  # the loops see 0 at their next look and end (a loop that holds the password relocks too)
    r = run([SUDO, '-S', '-p', '', PMSET, '-a', 'disablesleep', '0'], pw)
    log('off: lid sleep back on, exit %d' % r.returncode)
    was = read_lock_before() or 'immediate'  # no record: on is the safe side
    if was != 'off':
        screen_lock(pw, was)
    return status()


# ---- the choice when it is already on ----------------------------------------------------------------
def choices(s):
    base = s['until']
    return [('add', 3, 'Add 3 hours', 'until ' + clock(base + 3 * 3600, s['now'])),
            ('add', 6, 'Add 6 hours', 'until ' + clock(base + 6 * 3600, s['now'])),
            ('custom', None, 'Custom…', 'type how many hours to add'),
            ('off', 0, 'Turn it off now', 'sleep and screen lock come back · ' +
             ('no password' if free_off(s) else 'asks your password')),
            ('leave', 0, 'Leave it as it is', '')]


def press(n, at, key):
    """One key in the list -> (highlighted row, 'go' | 'quit' | None)."""
    if key in ('up', 'k', 'down', 'j'):
        return (at + (-1 if key in ('up', 'k') else 1)) % n, None
    if key == 'enter':
        return at, 'go'
    if key in ('esc', 'q'):
        return at, 'quit'
    if len(key) == 1 and key.isdigit() and 1 <= int(key) <= n:
        return int(key) - 1, 'go'
    return at, None


def custom_hours(s, typed):
    """What he has typed into Custom -> (hours or None, problem or '')."""
    if not typed:
        return None, ''
    try:
        h = float(typed)
    except ValueError:
        return None, 'a number of hours, e.g. 2 or 1.5'
    room = (s['now'] + MAX_HOURS * 3600 - s['until']) / 3600
    if not 0 < h:
        return None, 'more than 0'
    if h > room:
        return None, 'at most %g more (lfg runs up to %d hours ahead)' % (int(room * 10) / 10, MAX_HOURS)
    return h, ''


def type_key(typed, key):
    """One key while typing into Custom -> (typed, 'go' | 'back' | None)."""
    if key == 'enter':
        return typed, 'go'
    if key in ('esc', 'up', 'down'):
        return typed, 'back'
    if key in ('\x7f', '\x08'):
        return typed[:-1], None
    if len(key) == 1 and (key.isdigit() or key == '.') and len(typed) < 5:
        return typed + key, None
    return typed, None


def head(s, cols):
    """The top of the list: where the run stands."""
    teal = colour(TEAL)
    left, gone = s['until'] - s['now'], s['now'] - s['started']
    width = max(10, min(40, cols - 18))
    rows = [[], [('  ✦  ', teal), ('lfg is on', '1')], [],
            [('     Started  ', '2'), ('%-16s' % since(s['started'], s['now']), ''), (span(gone) + ' ago', '2')],
            [('     Ends     ', '2'), ('%-16s' % clock(s['until'], s['now']), ''), (span(left) + ' left', teal + ';1')],
            [('     ', '')] + bar(gone / max(left + gone, 1), width)
            + [('  %d%% done' % round(100 * gone / max(left + gone, 1)), '2')]]
    return rows


def frame(s, rows, at, cols, typing=None):
    teal = colour(TEAL)
    out = head(s, cols) + [[]]
    for i, (kind, _, label, note) in enumerate(rows):
        on = i == at
        lead = [('  ❯ ' if on else '    ', teal + ';1'), ('%d  ' % (i + 1), teal if on else '2')]
        if kind == 'custom' and on and typing is not None:
            h, problem = custom_hours(s, typing)
            box = ' %s▏' % typing
            entry = [('Add', '1'), (box, teal + ';1'), (' hours'.ljust(18 - 3 - len(box)), '1')]  # 18 = label column
            tail = (problem, colour(AMBER)) if problem else \
                ('until ' + clock(s['until'] + h * 3600, s['now']), '2') if h else ('type a number, e.g. 2 or 1.5', '2')
            out.append(lead + entry + [tail])
            continue
        out.append(lead + [('%-18s' % label, '1' if on else ''), (note, '2')])
    hint = '  Type the hours  ·  Enter add  ·  Esc back' if typing is not None else \
        '  ↑ ↓ move  ·  Enter choose  ·  or press its number  ·  Esc leave it'
    out += [[], [(hint, '2')]]
    return out


def paint(pieces, cols):
    left, out = cols - 1, ''
    for text, style in pieces:
        text = text[:max(left, 0)]
        left -= len(text)
        if text:
            out += '\x1b[%sm%s\x1b[0m' % (style, text) if style and not os.environ.get('NO_COLOR') else text
    return out


class Menu:
    """The choice, drawn on the terminal itself (/dev/tty) on its spare screen, so the shell looks untouched
    afterwards. Raises OSError / termios.error when there is no terminal."""

    def __init__(self):
        self.fd = os.open('/dev/tty', os.O_RDWR)
        self.old = termios.tcgetattr(self.fd)
        try:
            tty.setcbreak(self.fd)
            mode = termios.tcgetattr(self.fd)
            off = bytes([os.fpathconf(self.fd, 'PC_VDISABLE')])
            for k in ('VSUSP', 'VDSUSP', 'VQUIT'):  # Ctrl-Z / Ctrl-\ would leave this screen stuck up
                if hasattr(termios, k):
                    mode[6][getattr(termios, k)] = off
            termios.tcsetattr(self.fd, termios.TCSANOW, mode)
            os.write(self.fd, b'\x1b[?1049h\x1b[?25l')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.fd is None:
            return
        os.write(self.fd, b'\x1b[?25h\x1b[?1049l')
        termios.tcsetattr(self.fd, termios.TCSAFLUSH, self.old)
        os.close(self.fd)
        self.fd = None

    def key(self):
        b = os.read(self.fd, 1)
        if b in (b'\r', b'\n'):
            return 'enter'
        if b in (b'', b'\x04', b'\x03'):
            return 'esc'
        if b != b'\x1b':
            return b.decode('latin-1')
        seq = b''  # an arrow is Esc + more bytes at once; read the whole code so its digits are not row numbers
        while select.select([self.fd], [], [], 0.05)[0]:
            seq += os.read(self.fd, 1)
            if len(seq) > 1 and 0x40 <= seq[-1] <= 0x7e:
                break
        if not seq:
            return 'esc'
        return {b'A': 'up', b'B': 'down'}.get(seq[-1:], '') if seq[:1] in (b'[', b'O') else ''

    def choose(self, s, rows):
        termios.tcflush(self.fd, termios.TCIFLUSH)  # keys typed before the list showed are dropped
        at, typing = 0, None  # typing: what he has typed into Custom, or None while moving in the list
        while True:
            cols = os.get_terminal_size(self.fd).columns
            lines = frame(s, rows, at, cols, typing)
            os.write(self.fd, ('\x1b[H\x1b[J' + '\r\n'.join(paint(l, cols) for l in lines)).encode())
            key = self.key()
            if typing is not None:
                typing, act = type_key(typing, key)
                if act == 'back':
                    typing = None
                elif act == 'go':
                    h = custom_hours(s, typing)[0]
                    if h:
                        return ('add', h, 'Add %g hours' % h, '')
                continue
            at, act = press(len(rows), at, key)
            if act == 'go' and rows[at][0] == 'custom':
                typing = ''
            elif act:
                return rows[at] if act == 'go' else None


def pick(s):
    try:
        menu = Menu()
    except (OSError, termios.error):
        return None
    try:
        return menu.choose(s, choices(s))
    finally:
        menu.close()


# ---- main ------------------------------------------------------------------------------------------------
def parse(args):
    """-> (what, hours). what: start | add | off | status | help | bad."""
    if not args:
        return 'start', None
    a = args[0].lower()
    if a in ('status', 's', '?'):
        return 'status', None
    if a in ('off', 'stop', '0'):
        return 'off', None
    if a in ('help', '-h', '--help'):
        return 'help', None
    if a in ('version', '--version', '-v'):
        return 'version', None
    if a in ('update', 'uninstall', 'setup', 'installed'):
        return a, None
    add = a.startswith('+')
    try:
        h = float(a[1:] if add else a)
    except ValueError:
        return 'bad', None
    if not 0 < h <= MAX_HOURS or h != h:
        return 'bad', h
    return ('add' if add else 'start'), h


def finish_on(s, verb):
    say('✓', '%s until %s' % (verb, clock(s['until'], s['now'])), span(s['until'] - s['now']) + ' left')
    aside('Lid shut is fine. Run lfg again to extend or turn it off.')
    if not s['lock_off']:
        say('!', 'The screen lock is still on', 'the Mac will lock when idle', style=colour(AMBER))


def report(new, verb, failed):
    """Say what is true now (read from the Mac), not what was meant to happen."""
    if new['kind'] == 'on' and new['sleep_off']:
        finish_on(new, verb)
        return 0
    say('!', failed, style=colour(AMBER))
    describe(new)
    aside('What happened is in ~/.lfg/log')
    return 1


def extend(end):
    """Already running (new style): a later end time is all it takes. No password."""
    write_end(end)
    log('extended to %s' % clock(end))
    return report(status(), 'Extended', 'Could not extend')


def locked(fn):
    """One lfg at a time: a second window waits for nothing and says so."""
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    with open(os.path.join(STATE, 'lock'), 'w') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say('!', 'lfg is busy in another window', 'try again in a moment', style=colour(AMBER))
            return 1
        return fn()


def main(args=None):
    args = sys.argv[1:] if args is None else args
    what, hours = parse(args)
    if what == 'help':
        print(__doc__.strip().split('\n\nYour Mac')[0])
        return 0
    if what == 'bad':
        say('!', 'lfg takes a number of hours (up to %d), +hours, off or status' % MAX_HOURS, 'e.g. lfg 6',
            style=colour(AMBER))
        return 2
    if what == 'version':
        print('lfg ' + VERSION)
        return 0
    if what in ('update', 'uninstall', 'setup', 'installed'):
        return {'update': update, 'uninstall': uninstall, 'setup': setup, 'installed': setup}[what](args[1:])
    self_update()
    if what == 'status':
        describe(status())
        return 0
    try:
        return locked(lambda: act(what, hours, status()))
    except NoTerminal:
        say('!', 'This needs your Mac password', 'run lfg in Terminal', style=colour(AMBER))
        return 1
    except KeyboardInterrupt:  # only possible at the password or the list: changes are made with Ctrl-C held
        print()
        say('·', 'Stopped', 'nothing changed', style='2')
        return 130


# ---- the first run ---------------------------------------------------------------------------------------
class Ask:
    """A question in the terminal itself, the way Claude Code and ccd ask: a ❯ list, then the answer folded to
    one line. Keys come from /dev/tty, never stdin (under `curl … | bash` stdin is the script).
    Raises OSError / termios.error when there is no terminal."""

    def __init__(self):
        self.fd = os.open('/dev/tty', os.O_RDWR)
        try:
            self.old = termios.tcgetattr(self.fd)
        except BaseException:
            os.close(self.fd)
            raise

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def put(self, s):
        os.write(self.fd, s.encode())

    def cols(self):
        try:
            return os.get_terminal_size(self.fd).columns or 80  # 0 = a terminal with no size set (a script's)
        except OSError:
            return 80

    def say(self, lines):
        self.put(''.join(paint(l, self.cols()) + '\r\n' for l in lines))

    def key(self):
        return Menu.key(self)

    def choose(self, question, options, at=0):
        """options: [(label, dim note)]. The index chosen, or None for Esc / Ctrl-C."""
        teal, dim = colour(TEAL), '2'
        now = {'at': at}

        def draw():
            out = [[('  ' + question, '1')], []]
            for i, (label, sub) in enumerate(options):
                on = i == now['at']
                out.append([('  ❯ ' if on else '    ', teal + ';1'), ('%d. ' % (i + 1), teal if on else dim),
                            (label, teal if on else ''), ('  · ' + sub if sub else '', dim)])
            return out + [[], [('  Enter to confirm · Esc to skip', dim)]]
        n, got = 0, None
        termios.tcflush(self.fd, termios.TCIFLUSH)  # keys typed before the question showed are dropped
        try:
            tty.setcbreak(self.fd)
            mode = termios.tcgetattr(self.fd)
            off = bytes([os.fpathconf(self.fd, 'PC_VDISABLE')])
            for k in ('VSUSP', 'VDSUSP', 'VQUIT'):  # they would stop or kill lfg with the terminal left half set
                if hasattr(termios, k):
                    mode[6][getattr(termios, k)] = off
            termios.tcsetattr(self.fd, termios.TCSANOW, mode)
            self.put('\x1b[?25l')
            while True:
                lines = draw()
                self.put(('\x1b[%dA' % n if n else '') + '\r\x1b[J'
                         + ''.join(paint(l, self.cols()) + '\r\n' for l in lines))
                n = len(lines)
                if not select.select([self.fd], [], [], IDLE)[0]:  # nobody there (a script on a terminal): skip
                    break
                now['at'], act = press(len(options), now['at'], self.key())
                if act:
                    got = now['at'] if act == 'go' else None
                    break
        except KeyboardInterrupt:
            got = None
        finally:
            self.put(('\x1b[%dA' % n if n else '') + '\r\x1b[J\x1b[?25h')
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
        self.say([[('  ✓ ' if got is not None else '  · ', teal if got is not None else dim), (question, dim),
                   ('  ' + options[got][0] if got is not None else '  skipped', '')]])
        return got


IDLE = 60  # seconds a question waits for a key before it counts as skipped


def offer(now):
    """The welcome's question: (question, options)."""
    end = now + DEFAULT_HOURS * 3600
    return ('Keep this Mac awake now?',
            [('Switch it on for %d hours' % DEFAULT_HOURS, 'until %s · asks your password' % clock(end, now)),
             ('Not now', 'type lfg any time')])


def welcome(cols):
    """The top of the first run, laid out like Claude Code's and ccd's: the name, a rule, a picture, what it is."""
    teal, dim = colour(TEAL), '2'
    w = max(10, min(cols - 4, 58))
    rule = [('  ' + '┄' * w, dim)]
    return [[], [('  ✦ ', teal), ('lfg', teal + ';1'), ('  v' + VERSION, dim)], rule, [],
            [('  ', '')] + bar(0.62, w), [],
            [('  Keep your Mac awake with the lid shut, for as long as you say.', '')],
            [('  When the time is up, sleep and your screen lock come back by themselves.', dim)],
            [("  lfg = let's fucking go.", dim)], [], rule, []]


HOW_TO = [('lfg', 'on for 3 hours · asks your Mac password once'),
          ('lfg 6', 'on for 6 hours'),
          ('lfg +2', 'add 2 hours · no password'),
          ('lfg status', 'on or off, and until when'),
          ('lfg off', 'off now: sleep and your screen lock come back')]
HOW_TO_MORE = ["Type lfg while it's on to see the time left, add more or turn it off.",
               'lfg updates itself, like Claude Code. lfg help for the rest.']


def how_to():
    sky, dim = colour(SKY), '2'
    return ([[('  ', ''), ('%-13s' % cmd, sky + ';1'), (what, dim)] for cmd, what in HOW_TO] + [[]]
            + [[('  ' + more, dim)] for more in HOW_TO_MORE] + [[]])


def setup(args):
    """The first run, shown by the installer: what lfg is, whether this Mac is ready, an offer to switch it on
    now, then how to use it. With nobody watching (an agent, another installer writing to a log, no terminal):
    plain lines, no question."""
    try:
        if not sys.stdout.isatty():
            raise OSError('nobody is watching')
        q = Ask()
    except (OSError, termios.error):
        print('lfg %s is installed.' % VERSION)
        print()
        print('\n'.join('  %-13s%s' % row for row in HOW_TO))
        print()
        print('\n'.join(HOW_TO_MORE))
        print('Switching it on asks for your Mac password, so type lfg in Terminal.')
        return 0
    teal, dim, amber = colour(TEAL), '2', colour(AMBER)
    try:
        return welcomed(q, teal, dim, amber)
    except KeyboardInterrupt:  # before the question (reading the Mac) or at the password: nothing changed
        print()
        say('·', 'Stopped', 'nothing changed', style=dim)
        return 0
    finally:
        q.close()


def welcomed(q, teal, dim, amber):
    go = None
    try:
        q.say(welcome(q.cols()))
        s = status()
        rows = [[('  ✓ ', teal), ('An admin account: lfg can keep this Mac awake', '')] if is_admin() else
                [('  · ', amber), ('A standard account: switching lfg on needs an admin password', '')]]
        if s['kind'] == 'on':
            rows.append([('  ✦ ', teal), ('lfg is on until ' + clock(s['until'], s['now']), ''),
                         ('  · %s left' % span(s['until'] - s['now']), dim)])
        elif s['kind'] == 'stuck':
            rows.append([('  ! ', amber), ('Lid sleep is off and nothing will turn it back on', ''),
                         ('  · lfg off puts it back', dim)])
        if s['kind'] != 'on' and s['lock_left_off']:
            rows.append([('  ! ', amber), ('The screen lock is still off', ''), ('  · lfg off turns it back on', dim)])
        unreachable = bool(os.environ.get('LFG_UNREACHABLE'))
        if unreachable:  # another lfg or an alias wins: never switch on one that lfg off wouldn't reach
            rows.append([('  ! ', amber), ('Typing lfg reaches something else here', ''), ('  · see below', dim)])
        q.say(rows + [[]])
        if s['kind'] == 'off' and not s['lock_left_off'] and not unreachable:
            go = q.choose(*offer(s['now']))
    finally:
        q.close()
    if go == 0:
        print()
        locked(lambda: act('start', DEFAULT_HOURS, status()))
    for row in [[], [('  ✦ ', teal), ('lfg', teal + ';1'), ('  v%s is ready' % VERSION, dim)], []] + how_to():
        line(row)
    return 0


# ---- install, update, remove ----------------------------------------------------------------------------
def here(name):
    """A file of lfg's own in ~/.lfg."""
    return os.path.join(STATE, name)


def take_update_lock():
    """True when this process now holds the update lock (one update at a time, and none during an uninstall).
    One older than an hour was left by an update that was killed (a shutdown) and is taken over."""
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        os.mkdir(here('update-lock'))
        return True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(here('update-lock')) < 3600:
                return False
            os.utime(here('update-lock'))
            return True
        except OSError:
            return False
    except OSError:
        return False


def free_update_lock():
    try:
        os.rmdir(here('update-lock'))
    except OSError:
        pass


def self_update():
    """Like Claude Code: about once a day, when lfg is used, look for a newer lfg in the background and install
    it for next time; the next use says so once. Nothing waits for it, and a run that is on is not touched (its
    loops are small shell programs, not this file). Only the installed copy updates itself.
    Off: `lfg update off`, or LFG_SELF_UPDATE=0 for one use."""
    if os.path.realpath(__file__) != os.path.realpath(os.path.join(SHARE, 'lfg')):
        return  # a copy run from somewhere else (a checkout, a test) never does
    try:
        with open(here('updated')) as f:
            was = f.read().split()
        os.unlink(here('updated'))
        if len(was) == 2 and was[1] == VERSION:  # a note older than what runs now (a later lfg update) is dropped
            say('✦', 'lfg updated itself', '%s → %s' % tuple(was), out=sys.stderr)
    except OSError:
        pass
    if os.environ.get('LFG_SELF_UPDATE') == '0' or os.path.exists(here('self-update-off')):
        return
    try:
        if time.time() - os.path.getmtime(here('update-checked')) < CHECK_EVERY:
            return
    except OSError:
        pass  # never checked
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        open(here('update-checked'), 'w').close()  # first, so uses in the same minute don't all check
        with open(here('update.log'), 'a') as out:
            subprocess.Popen([sys.executable, '-I', os.path.realpath(__file__), 'update', '--auto'],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, close_fds=True,
                             cwd='/')  # never holds the folder it was started in (an external disk)
    except OSError:
        pass


def fetch(url):
    """The page's bytes, by the Mac's own curl (its certificates work even where this Python's don't)."""
    try:
        r = subprocess.run([CURL, '-fsSL', '--max-time', '30', url], capture_output=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OSError(str(e))
    if r.returncode:
        raise OSError(r.stderr.decode('utf-8', 'replace').strip() or 'curl exit %d' % r.returncode)
    return r.stdout


def update(args):
    """`lfg update`: fetch the newest lfg.sh and run it over this one. A run that is on keeps going.
    `lfg update --auto` is the once-a-day check in the background (self_update): dated lines to ~/.lfg/update.log
    only, never an error, the program only (never the command's link or the shell's settings: it may run with an
    agent's PATH), and a note for the next use to say. `lfg update off` / `lfg update on`: whether lfg updates
    itself."""
    if args[:1] == ['off']:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        open(here('self-update-off'), 'w').close()
        say('✓', 'lfg no longer updates itself', 'lfg update on undoes this')
        return 0
    if args[:1] == ['on']:
        try:
            os.unlink(here('self-update-off'))
        except OSError:
            pass
        say('✓', 'lfg updates itself again', 'about once a day, when you use it')
        return 0
    quiet = '--auto' in args
    if not take_update_lock():
        if quiet:
            return 0
        print('lfg update: another lfg update is running. Try again in a minute.', file=sys.stderr)
        return 1
    try:
        return install_newest(args, quiet)
    except Exception as e:
        if not quiet:
            raise
        print('%s lfg update --auto: %r' % (time.strftime('%Y-%m-%d %H:%M'), e))  # a background check never fails
        return 0
    finally:
        free_update_lock()


def install_newest(args, quiet):
    def stop(why):
        if quiet:
            print('%s %s' % (time.strftime('%Y-%m-%d %H:%M'), why))
            return 0
        print('lfg update: ' + why, file=sys.stderr)
        return 1
    if not quiet:
        print('lfg: checking for a newer lfg…', file=sys.stderr)
    try:
        body = fetch(LATEST + '?v=%d' % time.time())
    except OSError as e:
        return stop("couldn't reach GitHub (%s). Nothing changed." % e)
    found = re.search(rb"^VERSION = '([0-9.]+)'$", body, re.M)
    if not (body.startswith(b'#!/usr/bin/env bash') and b'LFG_PROGRAM_END' in body and found):
        return stop("what came back doesn't look like lfg. Nothing changed.")
    new = found.group(1).decode()
    number = lambda v: tuple(int(x) for x in v.split('.') if x.isdigit())
    if number(new) <= number(VERSION) and '--force' not in args:
        if not quiet:
            print('lfg: you have the newest, %s' % VERSION)
        return 0
    if quiet and not os.path.exists(os.path.join(SHARE, 'lfg')):  # removed meanwhile: never put it back
        return stop('lfg is no longer installed. Nothing changed.')
    env = dict(os.environ, LFG_QUIET='1', LFG_PYTHON=sys.executable)  # keep the Python lfg runs on now
    if quiet:
        env['LFG_PROGRAM_ONLY'] = '1'
    fd, path = tempfile.mkstemp(suffix='.sh')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(body)
        code = subprocess.run(['/bin/bash', path], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL).returncode
    finally:
        os.unlink(path)
    if code:
        return stop('the update to %s did not finish. The lfg you had still works.' % new)
    if quiet:
        print('%s updated %s → %s' % (time.strftime('%Y-%m-%d %H:%M'), VERSION, new))
        write_text(here('updated'), '%s %s' % (VERSION, new))
    else:
        try:
            os.unlink(here('updated'))  # a note from an earlier background update is out of date now
        except OSError:
            pass
        print('lfg: updated %s → %s' % (VERSION, new))
    return 0


def uninstall(args):
    """`lfg uninstall`: remove the program, its command and ~/.lfg. Refused while a run is on, so nothing is
    left with lid sleep off and no one to turn it back on."""
    s = status()
    if s['kind'] in ('on', 'stuck') or s['admin'] or s['awake'] or s['lock_left_off']:
        why = 'lfg is on right now' if s['kind'] == 'on' or s['admin'] or s['awake'] else \
            'Lid sleep is still off' if s['kind'] == 'stuck' else 'The screen lock is still off from a run'
        say('!', why, 'lfg off puts it right · then lfg uninstall', style=colour(AMBER))
        return 1
    for waited in range(90):  # an update that is running would put lfg back: wait for it, then keep new ones out
        if take_update_lock():
            break
        if not waited:
            print('lfg: waiting for an lfg update to finish…', file=sys.stderr)
        time.sleep(1)
    me = os.path.realpath(os.path.join(SHARE, 'lfg'))
    places = [os.path.join(HOME, '.local', 'bin'), '/opt/homebrew/bin', '/usr/local/bin', os.path.join(HOME, 'bin')]
    for d in os.environ.get('PATH', '').split(':') + places:  # the installer's choices, wherever this runs from
        p = os.path.join(d, 'lfg')
        if d and os.path.islink(p) and os.path.realpath(p) == me:
            os.unlink(p)
    shutil.rmtree(SHARE, ignore_errors=True)
    shutil.rmtree(STATE, ignore_errors=True)
    say('✓', 'lfg is removed')
    return 0


def act(what, hours, s):
    running = s['kind'] == 'on'
    if what == 'off':
        if s['kind'] == 'off' and not s['lock_left_off']:
            describe(s)
            return 0
        more = ''
        if free_off(s):  # the loops put it all back by themselves: no password
            say('✦', 'Turning lfg off', 'sleep and your screen lock come back in a few seconds')
            with Busy():
                new = turn_off_free()
            if put_back(new):
                say('✓', 'lfg is off · sleep and the screen lock are back as you had them')
                return 0
            more = "They didn't all come back by themselves, so this needs your password."
        pw = password('Turn lfg off · sleep and your screen lock come back', more)
        if pw is None:
            return 1
        with Busy():
            new = turn_off(pw)
        del pw
        if not new['sleep_off'] and not lock_bad(new):
            say('✓', 'lfg is off · sleep and the screen lock are back as you had them')
            return 0
        left = [w for w, bad in (('lid sleep is still off', new['sleep_off']),
                                 ('the screen lock is still off', lock_bad(new))) if bad]
        say('!', 'Turned off, but ' + ' and '.join(left), 'see ~/.lfg/log', style=colour(AMBER))
        return 1

    if running and hours is None:  # plain `lfg` while it is on: say so, offer to extend or stop
        choice = pick(s)
        if choice is None:
            describe(s)
            return 0
        kind, h, _, _ = choice
        if kind == 'leave':
            describe(s)
            return 0
        if kind == 'off':
            return act('off', None, s)
        now = status()  # the list may have been open a while: add to the end as it is NOW
        base = now['until'] if now['kind'] == 'on' else time.time()
        return grow(base + h * 3600)

    if running:
        end = s['until'] + hours * 3600 if what == 'add' else s['now'] + hours * 3600
        if end <= s['until']:
            say('✦', 'Already on until %s' % clock(s['until'], s['now']),
                'later than %s from now · nothing changed · lfg +%g adds time' % (hours_words(hours), hours))
            return 0
        return grow(end)

    hours = hours or DEFAULT_HOURS
    end = int(s['now'] + hours * 3600)
    pw = password('lfg · keep the Mac awake with the lid shut until %s (%s)' % (clock(end, s['now']),
                                                                              hours_words(hours)),
                  'Lid sleep was left off by an earlier lfg; this sorts that out too.'
                  if s['kind'] == 'stuck' and not (s['admin'] or s['awake']) else '')
    if pw is None:
        return 1
    with Busy():
        new = start(end, pw)
    del pw
    return report(new, 'On', 'Could not start lfg')


def grow(end):
    end = int(end)
    if end - time.time() > MAX_HOURS * 3600:
        say('!', 'That is more than %d hours from now' % MAX_HOURS, 'nothing changed', style=colour(AMBER))
        return 2
    s = status()
    if s['kind'] == 'on' and s['until'] - time.time() > 5:
        return extend(end)
    # Ending this very moment, or already ended: starting again needs the password.
    why = 'It was just ending, so this needs your password.' if s['kind'] == 'on' else \
        'It ended while you were choosing, so this starts it again.'
    pw = password('Keep the Mac awake until %s' % clock(end, s['now']), why)
    if pw is None:
        return 1
    with Busy():
        new = start(end, pw)
    del pw
    return report(new, 'Extended', 'Could not extend')


if __name__ == '__main__':
    sys.exit(main())
LFG_PROGRAM_END
} > "$NEW"
"$PY" -I -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$NEW" 2>/dev/null \
  || { rm -f "$NEW"; fail "this file is damaged (cut short?); get a fresh copy of lfg.sh"; }
chmod 755 "$NEW"
"$NEW" --version >/dev/null 2>&1 </dev/null || { rm -f "$NEW"; fail "lfg didn't start with ${PY}; nothing was changed"; }
mv -f "$NEW" "${SHARE}/lfg"
# lfg updating itself in the background: the program only. It may run with an agent's or a script's PATH, so the
# command's link and the shell's settings, set up by the person, are never touched from here.
if [ -n "${LFG_PROGRAM_ONLY:-}" ]; then
  exit 0
fi

# A folder already on PATH, so lfg works in this terminal straight away.
BIN=""
for d in "${HOME}/.local/bin" /opt/homebrew/bin /usr/local/bin "${HOME}/bin"; do
  case ":${PATH}:" in
    *":${d}:"*) if [ -d "$d" ] && [ -w "$d" ]; then BIN="$d"; break; fi ;;
  esac
done
NEW_TAB=""
if [ -z "$BIN" ]; then  # none: ~/.local/bin, and a PATH line for it unless their settings have one
  BIN="${HOME}/.local/bin"
  mkdir -p "$BIN"
  RC="${HOME}/.zshrc"
  case "${SHELL:-}" in */bash) RC="${HOME}/.bash_profile" ;; esac
  if ! grep -Eqs '^[^#]*PATH=.*\.local/bin' "$RC"; then
    if ! { printf '\n# lfg\nexport PATH="$HOME/.local/bin:$PATH"\n' >> "$RC"; } 2>/dev/null; then
      note "lfg install: couldn't add ~/.local/bin to your PATH in ${RC/#$HOME/~} (not writable)."
    fi
  fi
  NEW_TAB=1
fi

# What would stop typing lfg from reaching this one, said after the welcome (so it isn't scrolled away) and told
# to the welcome, which then doesn't offer to switch on an lfg that lfg off wouldn't reach.
BLOCKED=""
LATER=""
t="${BIN}/lfg"
if { [ -e "$t" ] || [ -L "$t" ]; } && { [ ! -L "$t" ] || [ "$(readlink "$t")" != "${SHARE}/lfg" ]; }; then
  LATER="lfg install: ${t} is another program, so it was left alone: typing lfg won't reach this one."
  BLOCKED=1
else
  ln -sfn "${SHARE}/lfg" "$t"
fi

# Their own alias or function called lfg would win over the program.
for rc in "${HOME}/.zshrc" "${HOME}/.bashrc" "${HOME}/.bash_profile" "${HOME}/.zprofile"; do
  if grep -Eqs '^[[:space:]]*(alias([[:space:]]+-[a-zA-Z]+)*[[:space:]]+lfg=|function[[:space:]]+lfg([[:space:]({]|$)|lfg[[:space:]]*\(\))' "$rc"; then
    LATER="${LATER:+${LATER}
}lfg install: ${rc/#$HOME/~} has its own lfg alias or function, which wins over this one. Remove it to use this lfg."
  fi
done

# The welcome and the offer to switch it on (not on an update). Only when someone is watching: output to a
# terminal, and a terminal to read keys from, never this script's input. Another installer that runs this one
# with its output in a log (Alfred's does) gets plain lines instead, never a screen drawn over its own.
if [ -z "${LFG_QUIET:-}" ]; then
  if [ -t 1 ] && { : </dev/tty; } 2>/dev/null; then
    LFG_UNREACHABLE="${LATER:+1}" "${SHARE}/lfg" setup </dev/tty || stty sane </dev/tty 2>/dev/null || true
  else
    LFG_UNREACHABLE="${LATER:+1}" "${SHARE}/lfg" setup </dev/null || true
  fi
fi
if [ -n "$LATER" ]; then
  note "$LATER"
fi
if [ -n "$BLOCKED" ]; then
  note "To use lfg anyway, run it by its full path: ${SHARE}/lfg"
fi
if [ -n "$NEW_TAB" ]; then
  note "Open a new terminal tab for lfg to be found."
fi
