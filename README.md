# lfg

## Why not caffeinate?

**what caffeinate does**
- stops your mac's idle sleep
- `-i` is the default flag
- `-s` blocks system sleep (but not dark wake)
- works fine for lid open

**what caffeinate does NOT do**
- run at 100% with lid closed
- closed lid is a CLAMSHELL event
- apple forces CLAMSHELL SLEEP even in caffeinate
- or your mac hits DARK WAKE
- DARK WAKE throttles cpu, memory, disk
- same task takes: 3x longer

**how to avoid DARK WAKE**
- apple's official way is external hardware
- external display, keyboard, mouse
- with power plugged in

**what LFG does**
- keeps your mac fully awake
- keeps performance at 100%
- works with the lid closed
- everything apple officially supports
- without the external hardware

## lfg vs caffeinate vs Apple's official way

| | `caffeinate` | Apple's official way | `lfg` |
|---|---|---|---|
| Lid open | Works fine (`-i`, the default) | Not&nbsp;needed | Works |
| Lid closed | CLAMSHELL SLEEP or DARK WAKE, even with `-s` | Fully&nbsp;awake | Fully&nbsp;awake |
| Performance, lid closed | DARK WAKE throttles CPU, memory, disk: 3x longer | 100% | 100% |
| External display, keyboard, mouse | Doesn't help | Needed | Not&nbsp;needed |
| Power plugged in | Needed for `-s` | Needed | Not&nbsp;needed |

---

**LFG = let's fucking go.** Type `lfg` and shut the lid: your Mac keeps working for as long as you said, then it can sleep again. It asks for your Mac password once, the first time.

I wanted my laptop to stay awake with the lid shut while things kept running: a long download, a render, an AI agent working through the night. I tried `caffeinate`, I tried apps, and none of them did the whole job. So I made my own.

```
curl -fsSL https://raw.githubusercontent.com/udayanwalvekar/lfg/main/lfg.sh | bash
```

It opens with a short welcome and offers to switch lfg on right away. You can also download [`lfg.sh`](lfg.sh) and run `bash lfg.sh`.

**Needs:** a Mac, an admin account on it (you type your Mac password once, the first time), and Python 3.9 or newer. Apple's Command Line Tools have it (`xcode-select --install`), and lfg needs them to keep your password: without them it asks for it every time you switch it on or off.

The installer puts the program in `~/.local/share/lfg` and the `lfg` command in a folder already on your PATH. It changes no Mac settings. (Only if no suitable folder is on your PATH does it add `~/.local/bin` to it, in `~/.zshrc`, or `~/.bash_profile` if your shell is bash.)

## How to use it

**Just type `lfg` and press Enter.** It's on for 3 hours. The first time, it asks for your Mac password. After that it never asks again, until you change your Mac password (then it asks once more).

<img src="docs/start.png" alt="Typing lfg: it asks for the Mac password once, then says it is on until 22:17 with 3 hours left" width="700">

**Want a set number of hours?** Write the hours: `lfg 6` is 6 hours, `lfg 1.5` is an hour and a half.

**Already on?** Type `lfg` again. It shows when it started, when it ends and how much time is left, then lets you add 3 hours, 6 hours or any number you type, turn it off, or leave it.

<img src="docs/picker.png" alt="lfg while on: started, ends, time left, a progress bar, and the choices Add 3 hours, Add 6 hours, Custom, Turn it off now, Leave it as it is" width="700">

Pick Custom and type the hours: the new end time shows as you type.

<img src="docs/custom.png" alt="Custom: typing 2.5 hours shows the new end time as you type" width="700">

**Done early?** `lfg off`.

None of these needs a terminal, so an agent (say, an assistant that runs on your Mac) can switch lfg on, add time and turn it off from a chat.

**While it's on, your screen lock is off: anyone who opens the lid gets in without a password.** Keep the laptop with you.

## Commands

| Type | What happens |
|---|---|
| `lfg` | On for 3 hours. Asks your Mac password the first time only. |
| `lfg 6` | On for 6 hours from now. Never cuts a longer run short. |
| `lfg` (while on) | Shows when it started, when it ends and how long is left, then lets you add 3 hours, 6 hours or any number you type, turn it off, or leave it. |
| `lfg +2` | Adds 2 hours to the current end. |
| `lfg off` | Off now: sleep and your screen lock come back. |
| `lfg status` | Says whether it is on and until when. Changes nothing. |
| `lfg update` | Gets the newest lfg right now. You rarely need it: lfg updates itself (see below). A run that is on keeps going. |
| `lfg uninstall` | Removes lfg, its helper and the password it keeps. If a run is on or left something off, it asks you to run `lfg off` first. |

lfg updates itself, like Claude Code. About once a day, when you use it, it checks GitHub for a newer lfg in the background and installs it for next time. A run that is on keeps going. The next time you use lfg, it tells you once: `lfg updated itself · 1.1.0 → 1.1.1`. To turn this off, type `lfg update off` (`lfg update on` turns it back on).

## What it does

While it's on, the Mac doesn't sleep when you close the lid, stays on Wi-Fi, and doesn't lock its screen. Ten minutes before the end, a notification says when it ends and how to add time (`lfg +3`). When the time is up, your screen lock comes back the way you had it, then lid sleep, by themselves (if you keep the lock off, it stays off).

If lfg couldn't put the lock back, because you changed your Mac password during the run or it can't keep the password on this Mac, one dialog asks for your password. It waits until you've stopped typing for 30 seconds. Press Cancel to skip it; a notification then says the lock is still off, and it stays off until you run `lfg off`. Starting or stopping lfg closes a dialog that is still open. The notifications come from macOS as "Script Editor"; if you never allowed those, turn them on in System Settings > Notifications.

- **Anyone who opens the lid gets in without a password while it's on.** Keep the laptop with you, or turn lfg off before you leave it somewhere.
- Don't put the Mac in a bag while it's on: a closed laptop that stays awake gets hot.
- No password after the first time, so an agent can run `lfg`, `lfg +3` or `lfg off` while you're away. That also means any program running as you can switch lfg on, which turns your screen lock off, for up to 2 years.
- If the Mac restarts during a run, the run ends: lfg's helper puts your screen lock and lid sleep back by itself, within a minute of you logging in again.
- Every step is written to `~/.lfg/log`, and the helper's to `/var/db/lfg/<your user id>.log` (only you can read it). Your password never is.

## Your password, once

**Your Mac password is kept sealed on this Mac so lfg can switch the screen lock. No app can read it without admin rights, but anything you let run lfg can switch the lock.**

macOS turns the screen lock on or off only with your login password, every time. So the first time you type it, lfg puts in a small helper that runs as root (a LaunchDaemon) and keeps the password in a file only root can read, in `/var/db/lfg`, left out of Time Machine backups. The helper:

- takes asks only from your own account, and only four: switch on until a time, off, keep a new password, remove itself;
- runs only code that only root can change: its own copy of lfg, on Apple's own Python (the Command Line Tools'), never one you or an app could edit;
- hands the password to macOS on a pipe, never on a command line, so it never shows up in `ps`;
- isn't updated by lfg's daily update. lfg updates itself as before; the helper stays as it was put in.

What it can't protect against: a program that already has admin rights (it could read the file, as it could read anything else); a backup app that runs as root, other than Time Machine (it may copy the file to its disk); and a Mac without FileVault that someone takes apart (the file is on the disk; turn FileVault on). The password isn't sealed to the Secure Enclave: a root program on the same Mac could unseal it anyway, and it couldn't be tested yet.

| | lfg 1.1 | lfg 1.2 |
|---|---|---|
| Mac password | Every time you switch it on or off | Once, and again after you change it |
| Who can switch it on | You, in a terminal | You, or any program running as you (an agent) |
| At the end | A Terminal window asks for your password to put the screen lock back | The screen lock comes back by itself |
| Where your password is | Nowhere | A root-only file on this Mac |

`lfg uninstall` takes the helper and the password away.

## Remove it

```
lfg off
lfg uninstall
```

This removes the program, the `lfg` command, `~/.lfg`, and the helper with the password it keeps.

## Licence

MIT
