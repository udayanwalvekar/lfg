#!/usr/bin/env bash
# Runs the real lfg.sh in throwaway home folders: no terminal, piped, an update, someone else's lfg already there,
# a pyenv-style python3 shim first on PATH, a cut-short file, uninstall. Never touches the real home or any Mac
# setting (lfg status only reads).
# Run: bash tests/test_install.sh   (exits non-zero if anything failed)
set -euo pipefail
cd "$(dirname "$0")/.."
./build.sh >/dev/null
ROOT="$(mktemp -d "${TMPDIR:-/tmp}/lfg-install-test.XXXXXX")"
trap 'rm -rf "$ROOT"' EXIT
FAILED=0
ok()  { printf '  ok    %s\n' "$*"; }
bad() { printf '  FAIL  %s\n' "$*"; FAILED=1; }
limit() { perl -e 'alarm shift; exec @ARGV' "$@"; }  # nothing may run away: 60 s at most

fresh() {  # a new home with ~/.local/bin on PATH; prints its path
  local h="$ROOT/home-$1"
  mkdir -p "$h/.local/bin"
  echo "$h"
}
run() {  # run a command in that home, with no terminal
  local h="$1"; shift
  case "$h" in "$ROOT"/*) ;; *) echo "refusing: $h is not a test home" >&2; exit 99 ;; esac
  limit 60 env -i HOME="$h" PATH="${EXTRA_PATH:-}$h/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin" \
    ${LFG_QUIET:+LFG_QUIET=1} ${LFG_PROGRAM_ONLY:+LFG_PROGRAM_ONLY=1} LFG_SELF_UPDATE="${SELF_UPDATE:-0}" \
    "$@" </dev/null 2>&1
}

echo "lfg.sh, in throwaway homes:"

H="$(fresh plain)"
out="$(run "$H" bash "$PWD/lfg.sh")" && [ -x "$H/.local/share/lfg/lfg" ] && [ -L "$H/.local/bin/lfg" ] \
  && ok "bash lfg.sh installs (no terminal)" || bad "bash lfg.sh: $out"
v="$(run "$H" lfg --version)" || true; [ "$v" = "lfg $(sed -n "s/^VERSION = '\(.*\)'$/\1/p" lfg)" ] \
  && ok "lfg --version answers ($v)" || bad "lfg --version: $v"
grep -q "is installed" <<<"$out" && ok "says what to do next" || bad "no closing words: $out"
grep -q $'\x1b' <<<"$out" && bad "colour codes with no terminal: $out" || ok "plain text with no terminal"
s="$(run "$H" lfg status)" && grep -Eq "lfg is (on|off)|Lid sleep is off" <<<"$s" && ok "lfg status reads the Mac" \
  || bad "lfg status: $s"
[ ! -e "$H/.zshrc" ] && ok "no settings file touched (~/.local/bin already on PATH)" || bad "wrote $H/.zshrc"

H="$(fresh piped)"
out="$(run "$H" bash -c "cat '$PWD/lfg.sh' | bash; echo AFTER")" || true
grep -q AFTER <<<"$out" && [ -x "$H/.local/share/lfg/lfg" ] && ok "cat lfg.sh | bash installs and the shell carries on" \
  || bad "piped: $out"

out="$(LFG_QUIET=1 run "$H" bash "$PWD/lfg.sh")" || true
grep -q "is installed" <<<"$out" && bad "an update showed the closing words: $out" || ok "an update is quiet"

H="$(fresh nopath)"
out="$(limit 60 env -i HOME="$H" PATH="/usr/bin:/bin:/usr/sbin:/sbin" SHELL=/bin/zsh bash "$PWD/lfg.sh" </dev/null 2>&1)" || true
grep -q 'local/bin' "$H/.zshrc" 2>/dev/null && grep -q "new terminal tab" <<<"$out" && [ -L "$H/.local/bin/lfg" ] \
  && ok "no usable folder on PATH: adds ~/.local/bin to .zshrc and says so" || bad "no PATH folder: $out"

H="$(fresh foreign)"
printf '#!/bin/sh\ntouch "$HOME/FOREIGN-RAN"\n' > "$H/.local/bin/lfg" && chmod +x "$H/.local/bin/lfg"
printf 'alias lfg="echo mine"\n' > "$H/.zshrc"
out="$(run "$H" bash "$PWD/lfg.sh")" || true
[ ! -e "$H/FOREIGN-RAN" ] && ok "someone else's lfg is never run" || bad "the installer ran someone else's lfg"
grep -q "another program" <<<"$out" && [ ! -L "$H/.local/bin/lfg" ] && ok "...left in place, and it says so" \
  || bad "foreign lfg: $out"
grep -q "own lfg alias" <<<"$out" && ok "an lfg alias in .zshrc is pointed out" || bad "alias not mentioned: $out"
for form in 'alias -g lfg=x' 'function lfg {' 'lfg() {' '  function lfg() {'; do
  printf '%s\n' "$form" > "$H/.zshrc"
  out="$(run "$H" bash "$PWD/lfg.sh")" || true
  grep -q "own lfg alias" <<<"$out" && ok "...also when written as: $form" || bad "not pointed out: $form"
done
printf 'alias lfgx=1\nfunction lfgo {\n' > "$H/.zshrc"
out="$(run "$H" bash "$PWD/lfg.sh")" || true
grep -q "own lfg alias" <<<"$out" && bad "lfgx/lfgo mistaken for lfg" || ok "...and not for other names (lfgx, lfgo)"

H="$(fresh lockedrc)"
mkdir -p "$H/x" && touch "$H/.zshrc" && chmod 444 "$H/.zshrc"
out="$(limit 60 env -i HOME="$H" PATH="/usr/bin:/bin:/usr/sbin:/sbin" SHELL=/bin/zsh bash "$PWD/lfg.sh" </dev/null 2>&1)" \
  && [ -L "$H/.local/bin/lfg" ] && grep -q "couldn't add" <<<"$out" \
  && ok "a read-only .zshrc: still installs, and says the PATH line couldn't be added" || bad "read-only .zshrc: $out"
chmod 644 "$H/.zshrc"

H="$(fresh shim)"
mkdir -p "$H/shims"
REAL="$(command -v python3)"
printf '#!/usr/bin/env bash\nexec "%s" "$@"\n' "$REAL" > "$H/shims/python3" && chmod +x "$H/shims/python3"
out="$(EXTRA_PATH="$H/shims:" run "$H" bash "$PWD/lfg.sh")" || true
py="$(head -n 1 "$H/.local/share/lfg/lfg" 2>/dev/null | sed 's/^#!//; s/ -I$//' || true)"
[ -n "$py" ] && [ "$(head -c 2 "$py")" != '#!' ] && ok "a python3 shim first on PATH is not written into lfg ($py)" \
  || bad "with a shim first on PATH: ${py:-not installed}: $out"
v="$(EXTRA_PATH="$H/shims:" run "$H" lfg --version)" || true
[ "${v#lfg }" != "$v" ] && ok "...and lfg runs" || bad "lfg under a shim: $v"

H="$(fresh cut)"
run "$H" bash "$PWD/lfg.sh" >/dev/null || true
before="$(shasum "$H/.local/share/lfg/lfg" 2>/dev/null || true)"
head -c 20000 lfg.sh > "$ROOT/cut.sh"
if run "$H" bash "$ROOT/cut.sh" >/dev/null; then bad "a cut-short file said it worked"; else ok "a cut-short file fails"; fi
[ -n "$before" ] && [ "$(shasum "$H/.local/share/lfg/lfg")" = "$before" ] && ok "...and changes nothing" || bad "a cut-short file changed lfg"

H="$(fresh gone)"
run "$H" bash "$PWD/lfg.sh" >/dev/null || true
mkdir -p "$H/.lfg" && echo x > "$H/.lfg/log"
out="$(run "$H" lfg uninstall)" || true
[ ! -e "$H/.local/share/lfg" ] && [ ! -L "$H/.local/bin/lfg" ] && [ ! -e "$H/.lfg" ] && grep -q "removed" <<<"$out" \
  && ok "lfg uninstall removes the program, the command and ~/.lfg" || bad "uninstall: $out"

H="$(fresh bg)"
out="$(limit 60 env -i HOME="$H" PATH="/usr/bin:/bin:/usr/sbin:/sbin" SHELL=/bin/zsh LFG_QUIET=1 LFG_PROGRAM_ONLY=1 \
  bash "$PWD/lfg.sh" </dev/null 2>&1)" || true
[ -x "$H/.local/share/lfg/lfg" ] && [ ! -L "$H/.local/bin/lfg" ] && [ ! -e "$H/.zshrc" ] && [ -z "$out" ] \
  && ok "an update in the background replaces the program only: no link, no .zshrc, nothing said" \
  || bad "program only: $out"
if [ -x /opt/homebrew/bin/python3 ] && /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  out="$(limit 60 env -i HOME="$H" PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin" LFG_QUIET=1 LFG_PROGRAM_ONLY=1 \
    LFG_PYTHON=/usr/bin/python3 bash "$PWD/lfg.sh" </dev/null 2>&1)" || true
  [ "$(head -n 1 "$H/.local/share/lfg/lfg")" = "#!/usr/bin/python3 -I" ] \
    && ok "...and keeps the Python lfg runs on, though Homebrew's comes first on PATH" \
    || bad "update moved lfg to $(head -n 1 "$H/.local/share/lfg/lfg"): $out"
else
  echo "  skip  keeps the Python (needs Homebrew's python3 and Apple's)"
fi

# lfg updating itself for real: an installed copy that thinks it is older, pointed at this build.
H="$(fresh self)"
run "$H" bash "$PWD/lfg.sh" >/dev/null || true
P="$H/.local/share/lfg/lfg"
NEW="$(sed -n "s/^VERSION = '\(.*\)'$/\1/p" lfg)"
sed -i '' -e "s/^VERSION = '.*'$/VERSION = '1.0.9'/" -e "s|^LATEST = .*|LATEST = 'file://$PWD/lfg.sh'|" "$P"
before="$(ls -l "$H/.local/bin/lfg")"
out1="$(SELF_UPDATE=1 run "$H" lfg status)" || true
for _ in $(seq 1 100); do grep -q "^VERSION = '$NEW'$" "$P" && break; sleep 0.2; done
grep -q "^VERSION = '$NEW'$" "$P" && ok "lfg status looked for a newer lfg in the background and installed it (1.0.9 → $NEW)" \
  || bad "no background update: $out1 / $(cat "$H/.lfg/update.log" 2>/dev/null)"
grep -q "updated itself" <<<"$out1" && bad "the note came before the update: $out1" || ok "...nothing said while it ran"
out2="$(SELF_UPDATE=1 run "$H" lfg status)" || true
grep -q "lfg updated itself.*1.0.9 → $NEW" <<<"$out2" && ok "...the next use says so once" || bad "no note: $out2"
out3="$(SELF_UPDATE=1 run "$H" lfg status)" || true
grep -q "updated itself" <<<"$out3" && bad "the note came twice: $out3" || ok "...and the one after says nothing"
[ "$(ls -l "$H/.local/bin/lfg")" = "$before" ] && [ ! -e "$H/.zshrc" ] && ok "...link and shell settings untouched" \
  || bad "the background update touched the link or .zshrc"
[ ! -e "$H/.lfg/update-lock" ] && ok "...no lock left behind" || bad "update lock left behind"

# Old code runs updates: lfg 1.0.0, the first version people installed, must take this one.
if OLD="$(git show 4b4ff96:lfg.sh 2>/dev/null)" && [ -n "$OLD" ]; then
  H="$(fresh old)"
  printf '%s\n' "$OLD" > "$ROOT/old.sh"
  run "$H" bash "$ROOT/old.sh" >/dev/null || true
  sed -i '' -e "s|^LATEST = .*|LATEST = 'file://$PWD/lfg.sh'|" "$H/.local/share/lfg/lfg"
  out="$(run "$H" lfg update)" || true
  v="$(run "$H" lfg --version)" || true
  grep -q "updated 1.0.0 → $NEW" <<<"$out" && [ "$v" = "lfg $NEW" ] && ok "lfg 1.0.0's own lfg update takes this version" \
    || bad "1.0.0 -> $NEW: $out / $v"
else
  echo "  skip  1.0.0 -> this (no git history here)"
fi

exit "$FAILED"
