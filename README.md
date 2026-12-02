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

---

**LFG = let's fucking go.** Type `lfg` and shut the lid: your Mac keeps working for as long as you said, then it can sleep again.

I wanted my laptop to stay awake with the lid shut while things kept running: a long download, a render, an AI agent working through the night. I tried `caffeinate`, I tried apps, and none of them did the whole job. So I made my own.

```
curl -fsSL https://raw.githubusercontent.com/udayanwalvekar/lfg/main/lfg.sh | bash
```

It opens with a short welcome and offers to switch lfg on right away. You can also download [`lfg.sh`](lfg.sh) and run `bash lfg.sh`.

**Needs:** a Mac, an admin account on it (you type your Mac password to start and to stop), and Python 3.9 or newer (it comes with Apple's Command Line Tools: `xcode-select --install`).

The installer puts the program in `~/.local/share/lfg` and the `lfg` command in a folder already on your PATH. It changes no Mac settings. (Only if no suitable folder is on your PATH does it add `~/.local/bin` to it, in `~/.zshrc`, or `~/.bash_profile` if your shell is bash.)

## How to use it

**Just type `lfg` and press Enter.** Type your Mac password once and it's on for 3 hours.

<img src="docs/start.png" alt="Typing lfg: it asks for the Mac password once, then says it is on until 22:17 with 3 hours left" width="700">

**Want a set number of hours?** Write the hours: `lfg 6` is 6 hours, `lfg 1.5` is an hour and a half.

**Already on?** Type `lfg` again. It shows when it started, when it ends and how much time is left, then lets you add 3 hours, 6 hours or any number you type, turn it off, or leave it. Adding time needs no password.

<img src="docs/picker.png" alt="lfg while on: started, ends, time left, a progress bar, and the choices Add 3 hours, Add 6 hours, Custom, Turn it off now, Leave it as it is" width="700">

Pick Custom and type the hours: the new end time shows as you type.

<img src="docs/custom.png" alt="Custom: typing 2.5 hours shows the new end time as you type" width="700">

**Done early?** `lfg off`.

**While it's on, your screen lock is off: anyone who opens the lid gets in without a password.** Keep the laptop with you.

## lfg vs caffeinate

`caffeinate` is the command that comes with every Mac. lfg uses it inside, and adds what it doesn't do:

| | `caffeinate` | `lfg` |
|---|---|---|
| Lid open | Works fine: stops idle sleep (`-i`, the default) | Works too |
| Lid shut | Even with `-s`: Apple forces clamshell sleep, or the Mac hits dark wake | The Mac stays fully awake |
| Speed with the lid shut | Dark wake throttles CPU, memory and disk: the same task takes 3x longer | 100% |
| What it needs for the lid shut | Apple's official way: an external display, keyboard and mouse, with power plugged in | No external hardware |
| Screen lock | Not touched | Off while it runs, then back the way you had it |
| How long | Until you stop it, for the seconds you give `-t`, or until the command you give it ends | For the hours you set; add time whenever you like |
| At the end | Stops keeping the Mac awake | Lid sleep comes back by itself; a Terminal window asks for your password to put the screen lock back |
| Password | None | Once to start, once to stop: keeping the Mac awake with the lid shut is a system setting, so it needs your admin password |

## Commands

| Type | What happens |
|---|---|
| `lfg` | On for 3 hours. Asks your Mac password once. |
| `lfg 6` | On for 6 hours from now. Never cuts a longer run short. |
| `lfg` (while on) | Shows when it started, when it ends and how long is left, then lets you add 3 hours, 6 hours or any number you type, turn it off, or leave it. |
| `lfg +2` | Adds 2 hours to the current end. No password while it's on. |
| `lfg off` | Off now: sleep and your screen lock come back. Asks your password. |
| `lfg status` | Says whether it is on and until when. Changes nothing. |
| `lfg update` | Gets the newest lfg right now. You rarely need it: lfg updates itself (see below). A run that is on keeps going. |
| `lfg uninstall` | Removes lfg. If a run is on or left something off, it asks you to run `lfg off` first. |

lfg updates itself, like Claude Code. About once a day, when you use it, it checks GitHub for a newer lfg in the background and installs it for next time. A run that is on keeps going. The next time you use lfg, it tells you once: `lfg updated itself · 1.1.0 → 1.1.1`. To turn this off, type `lfg update off` (`lfg update on` turns it back on).

## What it does

While it's on, the Mac doesn't sleep when you close the lid, stays on Wi-Fi, and doesn't lock its screen. When the time is up, lid sleep comes back by itself and a Terminal window asks for your password to put the screen lock back the way you had it (if you keep it off, there's no window and it stays off). If that window doesn't show up, run `lfg off`.

- **Anyone who opens the lid gets in without a password while it's on.** Keep the laptop with you, or turn lfg off before you leave it somewhere.
- Don't put the Mac in a bag while it's on: a closed laptop that stays awake gets hot.
- Adding time needs no password, so an agent can run `lfg +3` while you're away. That also means any program on your Mac can push the end time out, up to 72 hours ahead.
- If the Mac restarts during a run, lid sleep stays off until you run `lfg off`. `lfg status` tells you when that's the case.
- Every step is written to `~/.lfg/log`. Your password never is.

## Remove it

```
lfg off
lfg uninstall
```

This removes the program, the `lfg` command and `~/.lfg`.

## Licence

MIT
