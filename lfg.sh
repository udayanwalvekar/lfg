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

Your Mac password is asked once in lfg's lifetime: the first time, and again only after you change it. lfg
keeps it sealed on this Mac, readable only by a small helper that runs as root, so it can switch the screen
lock for you. `lfg uninstall` takes the helper and the password away with the rest.
Extending needs no password, so an agent can extend it while you are away (`lfg +3`).

lfg updates itself, like Claude Code: about once a day, when you use it, it looks for a newer lfg in the
background and installs it for next time. `lfg update off` turns that off, `lfg update on` back on.

How it works: one time on disk (~/.lfg/until) says when it ends. Two small background loops read it every
20 seconds: one (run as admin) turns the screen lock and lid sleep back on when the time has passed, the other
keeps the Mac awake until then. The helper (a LaunchDaemon) takes requests only from your own account, over
a socket only root can create, and only these: on until a time, off, keep a new password, remove itself.
If the lock is still off after that (no helper, or a changed
password), one dialog asks for the password. Extending = writing a later time; nothing is restarted.
https://github.com/udayanwalvekar/lfg
"""
import datetime, fcntl, getpass, json, os, plistlib, pwd, re, select, shutil, signal, socket, stat, struct, subprocess, sys
import tempfile, termios, time, tty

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
CAT = '/bin/cat'
CURL = '/usr/bin/curl'
ROOT = 'root'  # the user the admin loop runs as
TICK = 20  # seconds between the loops' looks at the end time
DEFAULT_HOURS = 3
MAX_HOURS = 2 * 365 * 24  # 2 years. An end further away is refused here and ignored by the loops (a typo, not a wish)
MAX_WORDS = '2 years'
OLD_CAP = 72 * 3600  # the furthest end that loops started by lfg 1.1.0 and older take (their own copy of the limit)
TRIES = 3

# The two loops, each ONE line (ps prints a command on one line; a newline inside would break reading it back).
# Args: $1 end-time file, $2 seconds between looks, $3 the end time at start, $4 program, $5 furthest end allowed.
# A file that is missing, not a plain file (a pipe, a link), half-written or not a plain time keeps the last
# good end: the run never stops early because of a bad read, and never runs on forever either. 0 = stop now.
_READ = ('e=; if [ -f "$f" ] && [ ! -L "$f" ]; then e=$(/usr/bin/head -c 12 "$f" 2>/dev/null); fi; '
         'now=$(/bin/date +%s); '
         'case $e in ""|*[!0-9]*|???????????*) e=$good;; esac; '
         '[ "$e" -gt $((now + cap)) ] && e=$good; good=$e; [ "$now" -ge "$e" ] && break; ')
# As admin: lid sleep comes back once the end has passed.
ROOT_LOOP = ('f=$1; tick=$2; good=$3; pmset=$4; cap=$5; '
             'while :; do ' + _READ + '/bin/sleep "$tick"; done; "$pmset" -a disablesleep 0')
# As him: keep the Mac awake (caffeinate ends by itself if this loop is killed). Ten minutes before the end, a
# notification ("lfg ends at 23:34. Run lfg +3 in Terminal to add 3 hours"). At a natural end, once you have been
# idle a while (so it never lands on what you are typing), one dialog with a padlock icon says what happened and
# what the password is for. Cancel leaves the lock off.
# $6 osascript, $7 sysadminctl, $8 the lock setting from before lfg (off = nothing to put back: nothing at the end),
# $9 ioreg, $10 idle seconds, $11 padlock icon, $12 heads-up seconds (0 = none).
# Loops that end together: only the one that makes $f.relock asks. Nothing is asked once the lock is back on.
ICONS = '/System/Library/CoreServices/CoreTypes.bundle/Contents/Resources/'
LOCKED_ICON = ICONS + 'LockedIcon.icns'
IOREG = '/usr/sbin/ioreg'
IDLE_SECS = 30  # idle time before the dialog may appear
WARN_SECS = 600  # heads-up notification this long before the end


def osa_args(*lines):
    return ' '.join("-e '%s'" % l for l in lines)


NOTIFY = osa_args('on run a', 'display notification (item 1 of a) with title "lfg"', 'end run')
PASSWORD = osa_args('on run a', 'tell me to activate', 'set ic to note',
                    'if (item 2 of a) is not "" then set ic to ((POSIX file (item 2 of a)) as alias)',
                    'text returned of (display dialog (item 1 of a) default answer "" with hidden answer '
                    'with title "lfg" with icon ic '
                    'buttons {"Cancel", "Turn On"} default button 2 cancel button 1)', 'end run')
ASK_TEXT = ('lfg has ended, but your screen lock is still off.\n'
            'Enter your Mac password to turn it back on. macOS needs it to change this setting.')
# The ending runs as its own process (lfg-relock), so a dialog still waiting for you to stop typing is never
# mistaken for a run: a new lfg starts as usual and the waiting one then sees a later end and quits.
# Args: $1 end file, $2 tick, $3 sysadminctl, $4 osascript, $5 lock setting to put back, $6 ioreg, $7 idle seconds,
# $8 padlock icon, $9 the text, $10 seconds to give the helper to put the lock back by itself (0 = no helper).
END_LOOP = ('f=$1; tick=$2; sac=$3; osa=$4; val=$5; ior=$6; idl=$7; lck=$8; m=$9; /bin/sleep "@@{10:-0}"; '
            '/bin/mkdir "$f.relock" 2>/dev/null || exit 0; '
            'lock_off() { "$sac" -screenLock status 2>&1 | /usr/bin/grep -q "screenLock is off"; }; '
            'again() { x=$(/usr/bin/head -c 12 "$f" 2>/dev/null); case $x in ""|*[!0-9]*) return 1;; esac; '
            '[ "$x" -gt "$(/bin/date +%s)" ]; }; '
            'giveup() { lock_off || exit 0; again && exit 0; "$osa" ' + NOTIFY + ' "Screen lock is still off. '
            'Run lfg off in Terminal to turn it back on." >/dev/null 2>&1; exit 0; }; '
            'while :; do lock_off || exit 0; again && exit 0; '
            'i=$("$ior" -c IOHIDSystem | /usr/bin/awk \'/HIDIdleTime/{print int($NF/1000000000); exit}\'); '
            '[ -z "$i" ] || [ "$i" -ge "$idl" ] && break; /bin/sleep "$tick"; done; '
            'n=0; while [ $n -lt 3 ]; do '
            'lock_off || exit 0; again && exit 0; '
            'p=$("$osa" ' + PASSWORD + ' "$m" "$lck") || giveup; '
            'lock_off || exit 0; again && exit 0; '
            'printf "%s\\n" "$p" | "$sac" -screenLock "$val" -password - >/dev/null 2>&1; '
            'n=$((n+1)); m="That password didn\'t work. Try your Mac password again."; '
            'done; giveup').replace('@@{', '$' + '{')
# Args: $1 end file, $2 tick, $3 end at start, $4 caffeinate, $5 furthest end allowed, $6 osascript, $7 sysadminctl,
# $8 lock setting before lfg, $9 ioreg, $10 idle seconds, $11 padlock icon, $12 heads-up seconds, $13 END_LOOP,
# $14 the dialog text, $15 seconds to give the helper first.
USER_LOOP = ('f=$1; tick=$2; good=$3; caff=$4; cap=$5; osa=$6; sac=$7; val=$8; ior=$9; idl=@@{10}; lck=@@{11}; '
             'wn=@@{12}; fin=@@{13}; txt=@@{14}; gr=@@{15:-0}; c=; seen=; w=; '
             'while :; do ' + _READ +
             'd=$((e - now)); if [ "$d" -gt "$wn" ]; then seen=1; w=; '
             'elif [ -n "$seen" ] && [ -z "$w" ] && [ "$wn" -gt 0 ]; then w=1; '
             '"$osa" ' + NOTIFY + ' "lfg ends at $(/bin/date -r "$e" +%H:%M). Run lfg +3 in Terminal to add 3 hours." >/dev/null 2>&1; fi; '
             'if [ -z "$c" ] || ! kill -0 "$c" 2>/dev/null; then "$caff" -dimsu -t 259200 -w $$ & c=$!; fi; '
             '/bin/sleep "$tick"; done; '
             '[ -n "$c" ] && kill "$c" 2>/dev/null; '
             '[ "$e" -ne 0 ] && [ "$val" != off ] || exit 0; '
             'exec /bin/sh -c "$fin" lfg-relock "$f" "$tick" "$sac" "$osa" "$val" "$ior" "$idl" "$lck" "$txt" "$gr"').replace('@@{', '$' + '{')


def icon(path):
    return path if os.path.isfile(path) else ''


def stop_relock():
    """An ending still waiting or asking belongs to the run that ended: when a run starts or stops, stop it and
    close its dialog."""
    procs = processes()
    ids = {p['pid'] for p in procs if p['cmd'].startswith(SH + ' -c ') and (' lfg-relock %s ' % DEADLINE) in p['cmd']}
    found = set(ids)
    while True:
        more = {p['pid'] for p in procs if p['ppid'] in found} - found
        if not more:
            break
        found |= more
    for pid in sorted(found, reverse=True):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def clear_relock():
    try:
        os.rmdir(DEADLINE + '.relock')
    except OSError:
        pass

# Started by the helper, as root, instead of ROOT_LOOP: the same marker and the same first five arguments (so
# every lfg sees it and its limit), but at the end it runs the helper's end step, which puts the screen lock back
# with the kept password FIRST and then lid sleep (a Mac whose lid is shut sleeps the moment lid sleep returns).
# Args: $4 the root-owned Python, $6 the helper program (root-owned), $7 whose run it is (uid).
# Root reads his end file with the root-owned Python, never following a link and never waiting on a pipe, and
# only if it is a plain file of his (a shell test-then-read could be raced into another file or a pipe).
_SAFE_READ = ('e=$("$py" -I -S -B -c \'import os,stat,sys;exec("try:\\n d=os.open(sys.argv[1],os.O_RDONLY|'
              'os.O_NOFOLLOW|os.O_NONBLOCK);s=os.fstat(d)\\n if stat.S_ISREG(s.st_mode) and s.st_uid==int(sys.argv[2]):'
              'print(os.read(d,12).decode().strip())\\nexcept Exception:pass")\' "$f" "$7" 2>/dev/null); ')
HELPER_LOOP = ('f=$1; tick=$2; good=$3; py=$4; cap=$5; '
               'while :; do ' + _READ.replace(_READ[:_READ.index('now=')], _SAFE_READ) +
               '/bin/sleep "$tick"; done; exec "$py" -I -S -B "$6" helper-end "$7"')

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
            cols = os.get_terminal_size(out.fileno()).columns or 80  # 0 = a terminal with no size set (a script's)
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


def day(t, today):
    """A day a week or more away: ' 9 Jan', or ' 9 Jan 2028' in another year (a weekday alone would be wrong)."""
    return ' %d %s' % (t.day, t.strftime('%b')) + ('' if t.year == today.year else ' %d' % t.year)


def clock(epoch, now=None):
    """'00:30', '12:14 tomorrow', '12:14 Tue', '12:14 9 Jan'."""
    now = now or time.time()
    t, today = datetime.datetime.fromtimestamp(epoch), datetime.datetime.fromtimestamp(now).date()
    days = (t.date() - today).days
    return t.strftime('%H:%M') + ('' if days <= 0 else ' tomorrow' if days == 1 else
                                  t.strftime(' %a') if days < 7 else day(t, today))


def span(secs):
    """'45m', '69h 16m'; from 72 hours on, days: '29d 4h'."""
    m = max(0, round(secs / 60))
    h, m = divmod(m, 60)
    if h >= 72:
        return '%dd %dh' % divmod(h, 24)
    return '%dh %02dm' % (h, m) if h else '%dm' % m


def since(epoch, now=None):
    """'21:14' today, '21:14 yesterday', '21:14 Sat', '21:14 9 Jan'."""
    now = now or time.time()
    t, today = datetime.datetime.fromtimestamp(epoch), datetime.datetime.fromtimestamp(now).date()
    days = (today - t.date()).days
    return t.strftime('%H:%M') + ('' if days <= 0 else ' yesterday' if days == 1 else
                                  t.strftime(' %a') if days < 7 else day(t, today))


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
                              **dict(dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30), **kw))
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 99, '', str(e))


def sudo(args, pw, rest='', **kw):
    """sudo with the password he already typed: no question, and no Touch ID window either. Where Touch ID is
    on for sudo, macOS shows its window for every single sudo, password on stdin (-S) or not; since macOS 26 it
    stays away when sudo has a program to ask (-A). Here that is `cat -` ('-' being the prompt sudo hands it),
    which passes on the password waiting on stdin. In a session of its own: with -A, sudo would otherwise write
    its own lines ("Sorry, try again.") straight on the terminal.
    `rest` is for the program itself. cat would take that too, so then sudo asks lfg (see askpass)."""
    ask, prompt = (os.path.realpath(__file__), 'askpass') if rest else (CAT, '-')
    return run([SUDO, '-A', '-p', prompt] + args, pw + ('\n' + rest if rest else ''),
               env=dict(os.environ, SUDO_ASKPASS=ask), start_new_session=True, **kw)


def askpass():
    """Run by sudo: the first line on stdin, one byte at a time, so the rest stays there for the program."""
    line = b''
    while not line.endswith(b'\n') and len(line) < 1024:
        c = os.read(0, 1)
        if not c:
            break
        line += c
    os.write(1, line)
    return 0


def seconds(etime):
    """ps elapsed time [[dd-]hh:]mm:ss -> seconds."""
    days, _, rest = etime.rpartition('-')
    parts = [int(p) for p in rest.split(':')]
    while len(parts) < 3:
        parts.insert(0, 0)
    return (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]


def processes(sure=False):
    """What is running. sure: raise when ps itself failed, instead of an empty list that looks like nothing is."""
    out = []
    # ruid: the real user. A setuid program anyone can start under a made-up name shows user root, but keeps
    # its caller's real uid; lfg's own admin loops (sudo, the helper) have root's.
    r = run([PS, '-axww', '-o', 'pid=,ppid=,user=,ruid=,etime=,command='])
    if sure and r.returncode:
        raise OSError('ps failed: exit %d' % r.returncode)
    for line in r.stdout.splitlines():
        bits = line.split(None, 5)
        if len(bits) == 6 and bits[0].isdigit():
            try:
                out.append(dict(pid=int(bits[0]), ppid=int(bits[1]), user=bits[2], ruid=int(bits[3]),
                                age=seconds(bits[4]), cmd=bits[5]))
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


def lock_setting(cmd=None):
    """The screen lock now: 'off', 'immediate', a number of seconds (as text), or None if macOS didn't say.
    `cmd`: another way to ask (the helper asks as him, in his own login)."""
    r = run(cmd or [SYSADMINCTL, '-screenLock', 'status'])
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
    only because an earlier run's lock dialog was ignored keeps the setting saved back then."""
    if now is None or (now == 'off' and read_lock_before() is not None):
        return
    write_text(LOCK_BEFORE, now)


def loop_cap(p, name):
    """The furthest end (seconds from now) a running loop takes: its 4th argument after the end file (tick, end,
    program, limit). Unreadable = the old 72 hours, the careful side."""
    rest = p['cmd'].split(' %s %s ' % (name, DEADLINE), 1)[-1].split()
    try:
        return int(rest[3])
    except (IndexError, ValueError):
        return OLD_CAP


def status():
    """Everything lfg needs to know, read from the Mac itself (live processes + the lid-sleep setting)."""
    now, me = time.time(), pwd.getpwuid(os.getuid()).pw_name
    procs = processes()
    mine = lambda p, name: p['cmd'].startswith(SH + ' -c ') and (' %s %s ' % (name, DEADLINE)) in p['cmd']
    s = dict(now=now, admin=[p for p in procs if p['user'] == ROOT and p['ruid'] == ROOT_UID and mine(p, 'lfg-root')],
             awake=[p for p in procs if p['user'] == me and mine(p, 'lfg-user')],
             sleep_off=sleep_disabled(), lock=lock_setting(), lock_was=read_lock_before(), end=read_end())
    s['lock_off'] = s['lock'] == 'off'
    # Off because of lfg (it was on before a run), not because that is how he keeps it.
    s['lock_left_off'] = s['lock_off'] and s['lock_was'] not in (None, 'off')
    s['started'] = None
    # How far ahead the running loops follow the end: each was given its own copy of the limit when it started.
    s['cap'] = min([loop_cap(p, 'lfg-root') for p in s['admin']] + [loop_cap(p, 'lfg-user') for p in s['awake']],
                   default=None)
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


def terminal():
    """A terminal to ask in (not so for an agent, or a program started from a chat)."""
    try:
        os.close(os.open('/dev/tty', os.O_RDWR))
        return True
    except OSError:
        return False


def ask(prompt):
    """Read the password from the terminal itself, never from piped input. getpass puts echo back even on
    Ctrl-C."""
    if not terminal():
        raise NoTerminal
    return getpass.getpass(prompt)


def is_admin():
    """In the admin group (out of the box, only admins can use sudo). If id can't tell, assume so."""
    r = run([ID, '-Gn'])
    return r.returncode != 0 or 'admin' in r.stdout.split()


def password(why, more=''):
    """His Mac password, checked with sudo before anything changes. None if he gave up."""
    say('✦', why)
    for text in more.split('\n') if more else []:
        aside(text)
    for left in range(TRIES, 0, -1):
        pw = ask('     Mac password: ')
        if sudo(['-k', '-v'], pw).returncode == 0:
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


# ---- the helper: the Mac password once in lfg's lifetime --------------------------------------------------
# A LaunchDaemon (root), one per person, put in with the password the first time lfg asks for it. It keeps that
# password in a file only root can read, and switches lid sleep (pmset) and the screen lock when lfg asks over its
# socket. The screen lock is switched by sysadminctl run AS HIM, in his own login (macOS ties it to that), with
# the password on a pipe: never on a command line, in the environment or in a log. The helper runs only
# root-owned code: a copy of this program in a root-only folder, on a Python whose every file only root can
# change. It takes asks only from his own account (the socket's peer), and only these: hello, on until a time,
# off, keep a new password, remove itself.
HELPER_V = 1  # what the helper understands. A newer lfg that needs more puts in a newer helper (one password)
HELPER_TOOLS, DAEMONS, KEPT = '/Library/PrivilegedHelperTools', '/Library/LaunchDaemons', '/var/db/lfg'
LAUNCHCTL, TMUTIL = '/bin/launchctl', '/usr/bin/tmutil'
PYTHONS = ('/Library/Developer/CommandLineTools/usr/bin/python3',  # Apple's Command Line Tools (root's)
           '/Applications/Xcode.app/Contents/Developer/usr/bin/python3')
ROOT_UID = 0
HELPER_SOURCE = None  # what the helper is a copy of; None = this file (tests: a stand-in)
HELPER_DEADLINE = None  # the end file the helper's loops read; None = the owner's ~/.lfg/until (tests: a stand-in)
WRONG = 253  # sysadminctl's exit code for a wrong password (macOS 26.6). Exit 0 alone proves nothing: read it back
KEEP_TRIES = 5  # wrong passwords the helper checks in 10 minutes, then it stops checking for a while
HELPER_LOOK = 60  # seconds between the helper's looks for a run no loop looks after (a restart, a logout)
CONSOLE = '/dev/console'  # owned by whoever is logged in at the Mac
HELPER = 'helper'  # "the helper does it": what get_admin() returns instead of a password
KEEP_NOTE = "Once: lfg keeps it sealed on this Mac and won't ask again."
WHY = {'password': 'Your Mac password changed since lfg kept it.',
       'lock': "macOS wouldn't switch the screen lock with the password lfg kept.",
       'session': "Nobody is logged in at the Mac, so the screen lock can't be switched.",
       'wait': 'Too many wrong passwords: try again in 10 minutes.'}


def helper_label(uid):
    return 'io.github.udayanwalvekar.lfg.%d' % uid


def helper_files(uid):
    """Where one person's helper lives. /var/db/lfg is root's (others may only pass through); his folder in it,
    with the password, is root's alone; the socket is his to connect to, but only root can remove or replace it."""
    label = helper_label(uid)
    return dict(plist=os.path.join(DAEMONS, label + '.plist'), prog=os.path.join(HELPER_TOOLS, label),
                sock=os.path.join(KEPT, '%d.sock' % uid), log=os.path.join(KEPT, '%d.log' % uid),
                dir=os.path.join(KEPT, str(uid)))


def root_only(path):
    """`path` and every folder above it are root's, and writable by no one else."""
    path = os.path.realpath(path)
    while True:
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if st.st_uid not in (0, ROOT_UID) or st.st_mode & 0o022:  # ROOT_UID: tests' stand-in for root
            return False
        if path == '/':
            return True
        path = os.path.dirname(path)


def root_tree(top):
    """`top`, everything in it and every folder above it: only root can change any of it."""
    top = os.path.realpath(top)
    if not root_only(top):
        return False
    for d, dirs, files in os.walk(top):
        for name in dirs + files:
            p = os.path.join(d, name)
            try:
                st = os.lstat(p)
            except OSError:
                return False
            if st.st_uid not in (0, ROOT_UID):
                return False
            if stat.S_ISLNK(st.st_mode):
                real = os.path.realpath(p)
                if not (real == top or real.startswith(top + '/')) and not root_only(real):
                    return False
            elif st.st_mode & 0o022:
                return False
    return True


def trusted_python():
    """A Python 3.9 or newer that only root can change, every file of it (a root program runs on it). None if
    this Mac has none: then there is no helper and lfg asks for the password each time, as it used to."""
    for c in PYTHONS:
        real = os.path.realpath(c)
        if not os.path.isfile(real) or not root_only(real):
            continue
        r = run([real, '-I', '-S', '-c', 'import sys; print(sys.version_info >= (3, 9)); print(sys.base_prefix)'],
                timeout=20)
        out = r.stdout.split('\n')
        if r.returncode or len(out) < 2 or out[0] != 'True':
            continue
        top = re.sub(r'(\.framework)/Versions/[^/]+$', r'\1', os.path.realpath(out[1].strip()))
        if root_tree(top) and (real == top or real.startswith(top + '/') or root_only(real)):
            return real
    return None


def peer(conn):
    """The account at the other end of a local socket (macOS: LOCAL_PEERCRED, a struct xucred)."""
    version, uid = struct.unpack_from('=II', conn.getsockopt(0, 1, 76))  # SOL_LOCAL, LOCAL_PEERCRED
    return uid if version == 0 else None


# -- what runs as root --
def hlog(uid, text):
    """The helper's own log: root writes it, only he (and root) can read it. Never the password."""
    try:
        fd = os.open(helper_files(uid)['log'], os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        if os.fstat(fd).st_uid != uid:
            os.fchown(fd, uid, -1)
        with os.fdopen(fd, 'a') as f:
            f.write('%s  %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), text))
    except OSError:
        pass


def kept(uid, name):
    """A file in his root-only folder, or None."""
    try:
        fd = os.open(os.path.join(helper_files(uid)['dir'], name), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            return f.read(4096)
    except OSError:
        return None


def unkeep(uid, name):
    try:
        os.unlink(os.path.join(helper_files(uid)['dir'], name))
    except OSError:
        pass


def keep(uid, name, text):
    """Into his root-only folder, all at once, readable by root alone."""
    d = helper_files(uid)['dir']
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.new-')  # 0600
    with os.fdopen(fd, 'w') as f:
        f.write(text)
    os.replace(tmp, os.path.join(d, name))


def as_him(uid, args):
    """A command run as him, in his own login: the screen lock belongs to it."""
    return [LAUNCHCTL, 'asuser', str(uid), SUDO, '-u', '#%d' % uid] + args


def his_lock(uid):
    """His screen lock, or None when he isn't logged in at the Mac (seen on the test Mac: before anyone logs in,
    macOS answers 'immediate' whatever the setting is, so it is not asked then)."""
    try:
        if os.stat(CONSOLE).st_uid != uid:
            return None
    except OSError:
        return None
    return lock_setting(as_him(uid, [SYSADMINCTL, '-screenLock', 'status']))


def set_his_lock(uid, want, pw):
    """sysadminctl's exit code. The password goes in on a pipe; the command line says only '-'."""
    return run(as_him(uid, [SYSADMINCTL, '-screenLock', want, '-password', '-']), pw).returncode


def helper_deadline(uid):
    return HELPER_DEADLINE or os.path.join(pwd.getpwuid(uid).pw_dir, '.lfg', 'until')


def helper_loops(uid):
    """His runs' admin loops (any lfg's: they all carry this mark). Raises when it can't tell: "none" would end a
    run that is on."""
    mark = ' lfg-root %s ' % helper_deadline(uid)
    return [p for p in processes(sure=True)
            if p['user'] == ROOT and p['ruid'] == ROOT_UID and p['cmd'].startswith(SH + ' -c ') and mark in p['cmd']]


class Held:
    """One change at a time for one person: an ask and a loop's end step never cross."""

    def __init__(self, uid):
        self.path = os.path.join(helper_files(uid)['dir'], 'busy')

    def __enter__(self):
        self.f = open(self.path, 'a')
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        self.f.close()


def lock_word(v):
    """A screen-lock value lfg may put back: off, immediate or seconds."""
    return v if v in ('off', 'immediate') or (v.isdigit() and len(v) <= 6) else None


def put_back(uid, his=None):
    """The screen lock back as it was, FIRST, then lid sleep. -> (lock as it was?, why not). The run's record goes
    once it is all back, or when only he can help (his password changed: the warnings say so). With nobody
    logged in (a restart, a logout) it stays, and the helper tries again every minute until he is.
    his: how lfg says the lock was, for a run the helper didn't start (an older lfg's) and has no record of."""
    was = lock_word((kept(uid, 'lock-before') or '').strip()) or his or 'immediate'
    ok, why = True, ''
    if was != 'off':
        now = his_lock(uid)
        if now is None:  # nobody logged in: lid sleep now, the lock when he is (the helper looks every minute)
            ok, why = False, 'session'
        elif now == 'off':
            pw = kept(uid, 'password')
            code = set_his_lock(uid, was, pw) if pw else None
            ok = his_lock(uid) not in ('off', None)
            why = '' if ok else 'password' if code == WRONG or not pw else 'lock'
            hlog(uid, 'screen lock back to %s: %s' % (was, 'ok' if ok else '%s (exit %s)' % (why, code)))
    r = run([PMSET, '-a', 'disablesleep', '0']) if sleep_disabled() else None  # once, not every minute
    if r:
        hlog(uid, 'lid sleep back on: exit %d' % r.returncode)
    if why != 'session' and not (r and r.returncode):
        unkeep(uid, 'run')
    if ok:  # kept while the lock is still off: what to put it back to
        unkeep(uid, 'lock-before')
    return ok, why


def left_over(uid):
    """A run of his that no loop looks after any more (the Mac restarted, the loops were killed): put it all back.
    Run when the helper starts and every minute."""
    if kept(uid, 'run') is None:
        return
    with Held(uid):
        if kept(uid, 'run') is not None and not helper_loops(uid):
            put_back(uid)


def helper_on(uid, end, was, kids):
    """On until `end`: his admin loop (the helper's kind), the screen lock off, then lid sleep off. Anything that
    fails leaves things as they were."""
    now = time.time()
    if not (end.isdigit() and len(end) <= 10 and now < int(end) <= now + MAX_HOURS * 3600 + 60 and lock_word(was)):
        return dict(ok=False, why='bad')
    pw = kept(uid, 'password')
    if pw is None:
        return dict(ok=False, why='password')
    lock = his_lock(uid)
    if lock is None:
        return dict(ok=False, why='session')
    # How the lock was before lfg: as the helper reads it, never as the asker says, unless it is off already: then
    # a run is on (keep what it kept) or it was off before lfg came (his own setting, or a lock left off).
    if lock != 'off':
        keep(uid, 'lock-before', lock)
    elif kept(uid, 'lock-before') is None:
        keep(uid, 'lock-before', was)
    keep(uid, 'run', end)
    mine = None
    if not helper_loops(uid):  # first, so lid sleep is only switched off once something will switch it back on
        mine = subprocess.Popen([SH, '-c', HELPER_LOOP, 'lfg-root', helper_deadline(uid), str(TICK), end,
                                 sys.executable, str(MAX_HOURS * 3600), helper_files(uid)['prog'], str(uid)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, close_fds=True, cwd='/')
        kids.append(mine)
    if lock != 'off':
        code = set_his_lock(uid, 'off', pw)
        if his_lock(uid) != 'off':
            hlog(uid, 'screen lock would not go off: exit %d' % code)
            if mine:
                mine.kill()
                mine.wait()
            return dict(ok=False, why='password' if code == WRONG else 'lock')
    r = run([PMSET, '-a', 'disablesleep', '1'])
    hlog(uid, 'on until %s: screen lock off, lid sleep off (exit %d)' % (end, r.returncode))
    if r.returncode:  # never half on: what this ask changed goes back
        if mine:
            mine.kill()
            mine.wait()
        if not helper_loops(uid):
            put_back(uid)
        return dict(ok=False, why='failed')
    return dict(ok=True, why='')


def helper_off(uid, his):
    """Off now: his admin loops stopped, the screen lock back, then lid sleep."""
    try:
        loops = helper_loops(uid)
    except OSError:  # can't tell: they stop by themselves, the end file says 0
        loops = []
    for p in loops:
        try:
            os.kill(p['pid'], signal.SIGTERM)
        except OSError:
            pass
    ok, why = put_back(uid, his)
    return dict(ok=ok, why=why)


def helper_keep(uid, rest, wrong):
    """A new password (he changed his Mac password). Kept only if macOS takes it: the screen lock set to what it
    already is, which checks the password and changes nothing."""
    now = time.time()
    wrong[:] = [t for t in wrong if now - t < 600]
    if len(wrong) >= KEEP_TRIES:
        return dict(ok=False, why='wait')
    pw = rest.split(b'\n', 1)[0].decode('utf-8')
    if not pw or '\x00' in pw:
        return dict(ok=False, why='wrong')
    lock = his_lock(uid)
    if lock is None:
        return dict(ok=False, why='session')
    code = set_his_lock(uid, lock, pw)
    if code != 0 or his_lock(uid) != lock:
        if code == WRONG:
            wrong.append(now)
        hlog(uid, 'a new password was not taken: exit %d' % code)
        return dict(ok=False, why='wrong' if code == WRONG else 'failed')
    keep(uid, 'password', pw)
    hlog(uid, 'kept a new password')
    return dict(ok=True)


def remove_helper(uid):
    f = helper_files(uid)
    for k in ('plist', 'prog', 'sock', 'log'):
        try:
            os.unlink(f[k])
        except OSError:
            pass
    shutil.rmtree(f['dir'], ignore_errors=True)
    try:
        os.rmdir(KEPT)  # only if no one else's helper is left in it
    except OSError:
        pass


def helper_answer(conn, uid, kids, wrong):
    """One ask -> its answer. Only from his own account, only the asks below, arguments checked to the letter."""
    who = peer(conn)
    if who != uid:
        hlog(uid, 'refused an ask from uid %s' % who)
        return dict(ok=False, why='not yours')
    data = b''
    while len(data) < 4096:
        chunk = conn.recv(4096 - len(data))
        if not chunk:
            break
        data += chunk
    head, _, rest = data.partition(b'\n')
    words = head.decode('ascii', 'replace').split()
    what = words[0] if words else ''
    if what == 'hello':
        return dict(ok=True, v=HELPER_V, version=VERSION, password=os.path.exists(os.path.join(
            helper_files(uid)['dir'], 'password')))
    with Held(uid):
        if what == 'on' and len(words) == 3:
            return helper_on(uid, words[1], words[2], kids)
        if what == 'off' and len(words) == 2 and lock_word(words[1]):
            return helper_off(uid, words[1])
        if what == 'keep' and len(words) == 1:
            return helper_keep(uid, rest, wrong)
        if what == 'remove' and len(words) == 1:
            if helper_loops(uid):
                return dict(ok=False, why='on')
            remove_helper(uid)
            hlog(uid, 'removed')
            return dict(ok=True, bye=True)
    return dict(ok=False, why='unknown')


def helper(args):
    """`helper <uid>`: the LaunchDaemon itself (launchd starts it as root, at boot and when it stops)."""
    uid = int(args[0])
    f = helper_files(uid)
    pwd.getpwuid(uid)
    os.umask(0o022)  # its log readable by him; the password file and the socket get their own modes
    try:
        os.unlink(f['sock'])
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(f['sock'])
    os.chown(f['sock'], uid, -1)
    os.chmod(f['sock'], 0o600)
    srv.listen(8)
    srv.settimeout(HELPER_LOOK)
    hlog(uid, 'helper %s is up' % VERSION)
    kids, wrong = [], []
    while True:
        kids[:] = [k for k in kids if k.poll() is None]  # loops it started that have ended: reaped
        try:
            left_over(uid)
        except Exception as e:
            hlog(uid, 'looking for a left-over run failed: %s' % type(e).__name__)
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        with conn:
            try:
                conn.settimeout(10)
                reply = helper_answer(conn, uid, kids, wrong)
            except Exception as e:  # one bad ask never stops the helper; never says more than what went wrong
                hlog(uid, 'an ask failed: %s' % type(e).__name__)
                reply = dict(ok=False, why='failed')
            try:
                conn.sendall((json.dumps(reply) + '\n').encode())
            except OSError:
                pass
        if reply.get('bye'):
            srv.close()
            run([LAUNCHCTL, 'bootout', 'system/' + helper_label(uid)])  # ends this process
            return 0  # bootout didn't: a clean exit is not restarted, and its file is gone at the next boot


def helper_end(args):
    """`helper-end <uid>`: a run's last step, run by its admin loop (root) when the end has passed."""
    uid = int(args[0])
    with Held(uid):
        if helper_loops(uid):  # a newer run started while this one ended: it is in charge now
            hlog(uid, 'a run ended while a newer one is on: nothing put back')
            return 0
        put_back(uid)
    return 0


def helper_install(args):
    """`helper-install <uid>`: run by lfg through sudo, his password on stdin. Puts the helper in and keeps the
    password, only if macOS takes it. Exit codes: 2 bad ask, 3 password not taken, 4 nobody logged in,
    5 no Python only root can change, 6 a folder that isn't root's, 7 launchd said no, 8 Time Machine
    exclusion failed."""
    if os.getuid() != ROOT_UID or len(args) != 1 or not args[0].isdigit():
        return 2
    uid = int(args[0])
    try:
        pwd.getpwuid(uid)
    except KeyError:
        return 2
    if uid == 0:
        return 2
    pw = ''
    for _ in range(2):  # sudo may have read the first copy, or not (a sudo still remembered, Touch ID)
        pw = sys.stdin.readline()[:1024].rstrip('\n')
        if pw:
            break
    if not pw:
        return 3
    py = os.path.realpath(sys.executable)
    if trusted_python() != py:
        return 5
    f = helper_files(uid)
    for d, mode in ((KEPT, 0o711), (f['dir'], 0o700), (HELPER_TOOLS, 0o755)):
        os.makedirs(d, exist_ok=True)
        if d != HELPER_TOOLS:
            os.chown(d, ROOT_UID, -1)
            os.chmod(d, mode)
        if not root_only(d):
            return 6
    lock = his_lock(uid)
    if lock is None:
        return 4
    code = set_his_lock(uid, lock, pw)  # the same setting again: checks the password, changes nothing
    if code != 0 or his_lock(uid) != lock:
        return 3
    if run([TMUTIL, 'addexclusion', KEPT]).returncode:  # out of Time Machine backups, before the password is in
        return 8
    keep(uid, 'password', pw)
    with open(HELPER_SOURCE or os.path.realpath(__file__), 'rb') as src:
        body = src.read()
    label = helper_label(uid)
    plist = plistlib.dumps(dict(Label=label, ProgramArguments=[py, '-I', '-S', '-B', f['prog'], 'helper', str(uid)],
                                RunAtLoad=True, KeepAlive=dict(SuccessfulExit=False), AbandonProcessGroup=True))
    for path, data in ((f['prog'], body), (f['plist'], plist)):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.lfg-')
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    run([LAUNCHCTL, 'bootout', 'system/' + label])  # an older helper of his, if any
    for _ in range(10):
        if run([LAUNCHCTL, 'bootstrap', 'system', f['plist']]).returncode == 0:
            return 0
        time.sleep(0.5)
    return 7


# -- what runs as him --
def ask_helper(words, secret=None, timeout=60):
    """One ask to his helper -> its answer, or None (no helper, or no answer). Asks only a helper in a folder
    that is root's and that root is listening on: the password is never handed to anything else."""
    f = helper_files(os.getuid())
    try:
        st = os.lstat(KEPT)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != ROOT_UID or st.st_mode & 0o022:
            return None
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with c:
            c.settimeout(timeout)
            c.connect(f['sock'])
            if peer(c) != ROOT_UID:
                return None
            c.sendall((words + '\n' + ('' if secret is None else secret + '\n')).encode())
            c.shutdown(socket.SHUT_WR)
            data = b''
            while len(data) < 65536:
                chunk = c.recv(4096)
                if not chunk:
                    break
                data += chunk
        answer = json.loads(data.decode())
        return answer if isinstance(answer, dict) else None
    except (OSError, ValueError):
        return None


def can_do(hello):
    """A helper's hello says it can do the admin steps with no password now."""
    return bool(hello and hello.get('ok') and hello.get('v', 0) >= HELPER_V and hello.get('password'))


def helped():
    """His helper is here and can do the admin steps with no password now."""
    return can_do(ask_helper('hello', timeout=10))


def helper_present():
    f = helper_files(os.getuid())
    return any(os.path.lexists(f[k]) for k in ('plist', 'prog', 'sock', 'dir'))


def wait_until(test, secs):
    stop = time.time() + secs
    while time.time() < stop:
        if test():
            return True
        time.sleep(0.25)
    return test()


def put_in_helper(pw, py):
    """The first time lfg has his password: put the helper in with it. True when it answers."""
    r = sudo([py, '-I', '-S', '-B', HELPER_SOURCE or os.path.realpath(__file__), 'helper-install',
              str(os.getuid())], pw, rest=pw, timeout=120)
    log('helper put in: exit %d' % r.returncode)
    return r.returncode == 0 and wait_until(helped, 15)


def get_admin(why, more=''):
    """How the admin steps get done: HELPER (no password), his password (the old way), or None if he gave up.
    The first time lfg asks, the helper goes in with that password, so it never asks again."""
    hello = ask_helper('hello', timeout=10)
    if can_do(hello):
        return HELPER
    if hello is None and os.path.exists(helper_files(os.getuid())['plist']) and wait_until(helped, 30):
        return HELPER  # put in, but not answering yet: just after the Mac starts, it takes a few seconds
    py = trusted_python()
    pw = password(why, '\n'.join(t for t in (more, KEEP_NOTE if py else '') if t))
    if pw is None or py is None:
        if pw is not None:
            log('no helper: this Mac has no Python only root can change (Apple Command Line Tools)')
        return pw
    if put_in_helper(pw, py):
        say('✓', "lfg won't ask for your Mac password again", 'lfg uninstall takes it away')
        return HELPER
    if helper_present() and ask_helper('keep', secret=pw) and helped():  # a helper from before, lost its password
        return HELPER
    say('!', "lfg couldn't keep it, so it asks again next time", 'see ~/.lfg/log', style=colour(AMBER))
    return pw


def renew_password(why):
    """The kept password stopped working (he changed his Mac password; not every macOS says so in as many words,
    then why = 'lock'): ask once, keep the new one.
    -> HELPER, his password (if the helper wouldn't keep it), or None."""
    if not terminal():  # an agent, a chat: say it once, plainly
        say('!', WHY[why].rstrip('.'), 'type lfg in Terminal once', style=colour(AMBER))
        return None
    pw = password(WHY[why].rstrip('.'), 'Type your Mac password once; lfg keeps it instead.')
    if pw is None:
        return None
    r = ask_helper('keep', secret=pw) or {}
    log('new password kept: %s' % ('yes' if r.get('ok') else r.get('why', 'no answer')))
    if r.get('ok'):
        say('✓', 'lfg keeps the new password', "it won't ask again")
        return HELPER
    return pw


REMOVE_HELPER = ('"$1" bootout "system/$2" >/dev/null 2>&1; /bin/rm -f "$3" "$4" "$5" "$6"; /bin/rm -rf "$7"; '
                 '/bin/rmdir "$8" >/dev/null 2>&1; exit 0')


def remove_my_helper():
    """Take his helper and the kept password away (uninstall). True when nothing of it is left. Asks the helper;
    if it doesn't answer, the password, once, takes it out."""
    r = ask_helper('remove') or {}
    if r.get('why') == 'on':
        return False
    if wait_until(lambda: not helper_present(), 5 if r.get('ok') else 0):
        log('helper removed')
        return True
    pw = password("Take lfg's helper out", 'It needs your Mac password this once.')
    if pw is None:
        return False
    f, uid = helper_files(os.getuid()), os.getuid()
    sudo([SH, '-c', REMOVE_HELPER, 'lfg-remove', LAUNCHCTL, helper_label(uid), f['plist'], f['prog'], f['sock'],
          f['log'], f['dir'], KEPT], pw)
    del pw
    gone = not helper_present()
    log('helper removed with the password: %s' % gone)
    return gone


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
    """Make lfg run until `end`, with his password or (pw = HELPER) by his helper. Reads the Mac afresh: what was
    on screen before the password may be stale.
    The admin loop comes first, so lid sleep is only switched off once something will switch it back on.
    Loops already running that can't follow an end this far ahead (started by an older lfg, whose limit was 72
    hours) are told to stop (0: no lock dialog) and new ones start; when the run began is kept.
    Returns the status afterwards; the caller reports from that, never from what it hoped."""
    s, carry = status(), None
    if (s['admin'] or s['awake']) and end - time.time() > s['cap']:
        carry = s
        say('✦', 'Restarting it so it can go up to %s ahead' % MAX_WORDS, 'up to 30 seconds')
        write_end(0)
        log('loops follow at most %dh ahead: new ones for %s' % (s['cap'] // 3600, clock(end)))
        s = status()
    if (s['admin'] or s['awake']) and s['kind'] != 'on':
        # Loops whose end has passed (or that were told to stop) are about to finish and put sleep back.
        # Let them go first, so their "sleep back on" cannot land after this run's "sleep off".
        s = wait_for(lambda x: not x['admin'] and not x['awake'], TICK + 10)
    if carry and (s['admin'] or s['awake']):  # the old loops did not stop: leave that run exactly as it was
        write_end(carry['end'] or 0)
        log('old loops did not stop: end file put back')
        return status()
    stop_relock()
    write_end(end)
    clear_relock()
    log('end set to %s' % clock(end))
    # When this run began: carried over from a run already going, else now.
    began = (carry or s)['started'] if (carry or s)['kind'] == 'on' else None
    write_time(STARTED, int(began or time.time()))
    remember_lock(s['lock'])
    was = read_lock_before() or 'immediate'
    if pw == HELPER:
        r = ask_helper('on %d %s' % (end, was)) or dict(why='no answer')
        if not r.get('ok'):
            log('the helper did not switch it on: %s' % r.get('why'))
            new = status()
            new['why'] = r.get('why')
            return new
    elif not s['admin']:
        sudo(['-b', SH, '-c', ROOT_LOOP, 'lfg-root', DEADLINE, str(TICK), str(end), PMSET, str(MAX_HOURS * 3600)],
             pw, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not wait_for(lambda x: x['admin'])['admin']:
            log('admin loop did not start: nothing else changed')
            return status()
    if pw != HELPER:
        r = sudo([PMSET, '-a', 'disablesleep', '1'], pw)
        log('lid sleep off: exit %d' % r.returncode)
    if not s['awake']:
        subprocess.Popen([SH, '-c', USER_LOOP, 'lfg-user', DEADLINE, str(TICK), str(end), CAFFEINATE,
                          str(MAX_HOURS * 3600), OSASCRIPT, SYSADMINCTL, was, IOREG, str(IDLE_SECS),
                          icon(LOCKED_ICON), str(WARN_SECS), END_LOOP, ASK_TEXT, str(TICK + 15 if pw == HELPER else 0)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    if pw != HELPER:
        screen_lock(pw, 'off')
    new = wait_for(lambda x: x['admin'] and x['awake'] and x['sleep_off'])
    log('loops: admin %s, awake %s, lid sleep off %s, screen lock off %s'
        % (bool(new['admin']), bool(new['awake']), new['sleep_off'], new['lock_off']))
    return new


def turn_off(pw):
    write_end(0)  # the loops see 0 at their next look and end quietly (no lock dialog)
    stop_relock()
    clear_relock()
    if pw == HELPER:  # it stops the admin loops and puts the lock back, then lid sleep
        r = ask_helper('off ' + (read_lock_before() or 'immediate')) or dict(why='no answer')
        log('off by the helper: %s' % ('done' if r.get('ok') else r.get('why')))
        for p in status()['awake']:  # his keep-awake loops end now, not at their next look (uninstall can follow)
            try:
                os.kill(p['pid'], signal.SIGTERM)
            except OSError:
                pass
        new = wait_for(lambda x: not x['awake'], 3)
        new['why'] = r.get('why')
        return new
    r = sudo([PMSET, '-a', 'disablesleep', '0'], pw)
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
             ('no password' if s.get('helped') else 'asks your password')),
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
        return None, 'at most %g more (lfg runs up to %s ahead)' % (int(room * 10) / 10, MAX_WORDS)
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
    began, ends = since(s['started'], s['now']), clock(s['until'], s['now'])
    w = max(16, len(began) + 2, len(ends) + 2)  # a date with its year is 17
    rows = [[], [('  ✦  ', teal), ('lfg is on', '1')], [],
            [('     Started  ', '2'), (began.ljust(w), ''), (span(gone) + ' ago', '2')],
            [('     Ends     ', '2'), (ends.ljust(w), ''), (span(left) + ' left', teal + ';1')],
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
    if a in ('update', 'uninstall', 'setup', 'installed', 'helper', 'helper-end', 'helper-install'):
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
    if new.get('why') in WHY:
        aside(WHY[new['why']])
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
    if args == ['askpass']:
        return askpass()
    what, hours = parse(args)
    if what == 'help':
        print(__doc__.strip().split('\n\nYour Mac')[0])
        return 0
    if what == 'bad':
        say('!', 'lfg takes a number of hours, +hours, off or status', 'e.g. lfg 6', style=colour(AMBER))
        aside('Up to %d hours (%s)' % (MAX_HOURS, MAX_WORDS))
        return 2
    if what == 'version':
        print('lfg ' + VERSION)
        return 0
    if what in ('helper', 'helper-end', 'helper-install'):  # the helper's own (as root; see helper_install)
        return {'helper': helper, 'helper-end': helper_end, 'helper-install': helper_install}[what](args[1:])
    if what in ('update', 'uninstall', 'setup', 'installed'):
        return {'update': update, 'uninstall': uninstall, 'setup': setup, 'installed': setup}[what](args[1:])
    self_update()
    if what == 'status':
        describe(status())
        return 0
    try:
        return locked(lambda: act(what, hours, status()))
    except NoTerminal:
        say('!', 'This needs your Mac password' + (' once' if trusted_python() else ''), 'run lfg in Terminal',
            style=colour(AMBER))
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


def offer(now, free=False):
    """The welcome's question: (question, options). free: the helper is here, so no password."""
    end = now + DEFAULT_HOURS * 3600
    return ('Keep this Mac awake now?',
            [('Switch it on for %d hours' % DEFAULT_HOURS,
              'until %s · %s' % (clock(end, now), 'no password' if free else 'asks your password')),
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
        if not helped():
            print('The first time, lfg asks for your Mac password, so type lfg in Terminal.')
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
            go = q.choose(*offer(s['now'], helped()))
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
    """`lfg uninstall`: remove the helper and the password it keeps, the program, its command and ~/.lfg.
    Refused while a run is on, so nothing is left with lid sleep off and no one to turn it back on."""
    s = status()
    if s['kind'] in ('on', 'stuck') or s['admin'] or s['awake'] or s['lock_left_off']:
        why = 'lfg is on right now' if s['kind'] == 'on' or s['admin'] or s['awake'] else \
            'Lid sleep is still off' if s['kind'] == 'stuck' else 'The screen lock is still off from a run'
        say('!', why, 'lfg off puts it right · then lfg uninstall', style=colour(AMBER))
        return 1
    if helper_present():  # the helper and the password it keeps go first: never a lfg-less helper left behind
        try:
            gone = remove_my_helper()
        except NoTerminal:
            gone = False
        if not gone:
            say('!', 'Nothing was removed', "lfg's helper is still here · try it in Terminal", style=colour(AMBER))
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
        via = get_admin('Turn lfg off · sleep and your screen lock come back')
        if via is None:
            return 1
        with Busy():
            new = turn_off(via)
        if via == HELPER and new.get('why') in ('password', 'lock') and lock_bad(new):
            via = renew_password(new['why'])  # lid sleep is back already; the lock needs the new password
            if via is not None:
                with Busy():
                    new = turn_off(via)
        del via
        if not new['sleep_off'] and not lock_bad(new):
            say('✓', 'lfg is off · sleep and the screen lock are back as you had them')
            return 0
        left = [w for w, bad in (('lid sleep is still off', new['sleep_off']),
                                 ('the screen lock is still off', lock_bad(new))) if bad]
        say('!', 'Turned off, but ' + ' and '.join(left), 'see ~/.lfg/log', style=colour(AMBER))
        return 1

    if running and hours is None:  # plain `lfg` while it is on: say so, offer to extend or stop
        s['helped'] = helped()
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
    via = get_admin('lfg · keep the Mac awake with the lid shut until %s (%s)' % (clock(end, s['now']),
                                                                                 hours_words(hours)),
                    'Lid sleep was left off by an earlier lfg; this sorts that out too.' if s['kind'] == 'stuck' else '')
    if via is None:
        return 1
    return report(switch_on(end, via), 'On', 'Could not start lfg')


def lock_bad(s):
    """The screen lock is off, and it wasn't before lfg (no record: on is the safe side)."""
    return s['lock_off'] and (s['lock_was'] or 'immediate') != 'off'


def switch_on(end, via):
    """start(), and if the helper's kept password no longer works (he changed his Mac password): ask once, keep
    the new one, and try again."""
    with Busy():
        new = start(end, via)
    if via == HELPER and new.get('why') in ('password', 'lock'):
        via = renew_password(new['why'])
        if via is None:
            new['why'] = 'said'  # renew_password() said why
        else:
            with Busy():
                new = start(end, via)
    return new


def grow(end):
    end = int(end)
    if end - time.time() > MAX_HOURS * 3600:
        say('!', 'That is more than %s from now' % MAX_WORDS, 'nothing changed', style=colour(AMBER))
        return 2
    s = status()
    if s['kind'] == 'on' and s['until'] - time.time() > 5:
        if end - time.time() <= s['cap']:
            return extend(end)
        # Its loops were started by an older lfg and would ignore an end this far ahead.
        why = 'It began under the old %d-hour limit: going further needs your password.' % (s['cap'] // 3600)
    else:
        # Ending this very moment, or already ended: starting again needs the password (or the helper).
        why = 'It was just ending, so this needs your password.' if s['kind'] == 'on' else \
            'It ended while you were choosing, so this starts it again.'
    via = get_admin('Keep the Mac awake until %s' % clock(end, s['now']), why)
    if via is None:
        return 1
    new = switch_on(end, via)
    del via
    if new['kind'] == 'on' and new['until'] != end:
        say('!', 'Could not extend', 'still on until ' + clock(new['until'], new['now']), style=colour(AMBER))
        aside('What happened is in ~/.lfg/log')
        return 1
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
