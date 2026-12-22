# Windows restart test handoff (for Claude Code)

You are Claude Code on a real Windows PC, in a fresh copy of this repository. This test
answers one question: **does the scanner reliably start again by
itself** after a restart, a shutdown, a sign-out and sleep, and does its login entry stay?

They start you with: *"Read docs/windows-restart-test.md and carry out the test."*
After each restart they say: *"Read docs/windows-restart-test.md and continue from phase X."*

## What is already known

**This whole test passed on a Windows 11 PC on 2026-12-21/22**, with commit `e8c833e`: two
restarts, a shutdown, a sign-out, sleep, a pause and "off stays off". No window flashed at
sign-in, with the scanner on or off. Repeat it after changes to starting, stopping or the
login entry, or on another PC. Not covered then: a shutdown with *Fast Startup* on (phase D).

In an earlier retest the login entry seemed to **disappear** within about 3 minutes after Turn
on. The likely cause was the check, not the scanner: the Claude desktop app can give Claude's
own shell a private copy of the registry, so that shell did not see the real entry. Checked in
the real registry, the entry stayed. Nothing in the code removes it except `off`.

How starting at login works on Windows: "on" writes a value named `crypto-scanner` under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. At sign-in, Windows runs it:
`pythonw.exe scanner_admin.py --role desktop start`, which starts the scanner hidden.

Since commit `b5fae17`, `scanner-admin.log` in the project folder gets one line for every
start, stop, restart, on and off, for example:

```
2026-12-21 02:41:58 desktop on ok running=True at_login=True pid=1234 parent=5678
```

A `start` line at sign-in time is Windows starting it from the login entry. **If the entry is
gone and there is no `off` line, first check that you are looking at the real registry (see
Rules); if you are, something outside the scanner removed it.** The manager
window then shows, in orange, `on, but it will NOT start at login`.

## Rules

- **Never ask for the Telegram token or chat id in the chat, and never print, read or
  decrypt them.** Don't open `.env` or `%USERPROFILE%\.config\crypto-scanner\secret.key`.
- **In the Claude desktop app, don't run `status`, `on`, `off` or `reg query` in your own
  shell.** It can have a private copy of the registry, so you would check or change the wrong
  one. Run them in the app's Terminal panel, or let the person run them. The manager window
  uses the real registry too.
- Test on this PC only. Don't contact a Raspberry Pi or other remote device.
- **Ask before every restart, shutdown, sign-out or sleep**, and before installing anything.
- You cannot see popups or Telegram. Ask the person, and record their answer.
- Don't change code during the test. Report first, then propose fixes.
- **A restart ends this session.** Write the results file before every phase that needs one.
- The scanner on every other computer stays off for the whole test.

Commands are for PowerShell, in the project folder. Two checks are used throughout; run both
each time a step says **Check**:

```powershell
venv\Scripts\python scanner_admin.py --role desktop status
reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v crypto-scanner
reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" /v crypto-scanner
Get-Content scanner-admin.log -Tail 5
```

Record from `status`: `running`, `enabled`, `login_missing`, `paused`. The second `reg query`
is Windows' own on/off switch under Task Manager > Startup apps. It may not exist (fine), but
if its data starts with `03`, the entry is **disabled there** and Windows will skip it even
though the scanner's `status` says `enabled: true`. Record what it says.

## Phase A. Preparation

1. Record the Windows version, the Python version and path, and the commit
   (`git log -1 --oneline`, or "zip download of" plus the commit shown on GitHub). It must be
   `dd5a013` or newer: `scanner_admin.py` must contain `_record`. Otherwise stop: old copy.
2. If this is a new folder, ask whether to copy `config.json` and `.env` from the earlier copy.
   Copy them unopened. Then turn the scanner off in the **earlier** copy, and check that its
   login entry is gone: only one copy may own `crypto-scanner`.
3. **Person:** double-click `install.bat`. Windows may warn about a downloaded file; choose
   *More info* > *Run anyway*. Answer **1** (this computer), **n** (Telegram: already there or
   later) and **n** (don't start yet). **Pass:** it names a python.org Python, not one under
   `WindowsApps`, ends with `== Done ==`, and the window stays open until a key is pressed.
   Then run both tests:

   ```powershell
   venv\Scripts\python tests\test_scanner.py
   venv\Scripts\python tests\smoke_background.py --live
   ```

   **Pass:** `ALL TESTS PASSED`, `BACKGROUND CHECK PASSED`.
4. **Person:** open `run_manager.bat` and click **Turn on** for This computer. **Check.**
   **Pass:** running and enabled, the Run value points to this folder, the last log line is
   `desktop on ok ... at_login=True`.

## Phase B. Does the entry stay while nothing happens?

Do the **Check** at 1, 3, 5, 10 and 15 minutes after
Turn on. Don't do anything else on the PC in between; the person may use it normally.

**Pass:** all five show `enabled: true`. **If it disappears** from the real registry: write down the time of the first
check without it, the full `scanner-admin.log`, and the key's last-change time:

```powershell
Get-ItemProperty "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" | Format-List
Get-WinEvent -LogName "Microsoft-Windows-Windows Defender/Operational" -MaxEvents 20 |
  Format-Table TimeCreated, Id, Message -Wrap
```

Then ask the person whether they want to catch the culprit with **Process Monitor**, from
Microsoft's own site (learn.microsoft.com/sysinternals). Only if they agree: they download and
start it; set the filter `Path` contains `CurrentVersion\Run` and `Operation` is
`RegDeleteValue`; turn the scanner off and on; wait until it disappears again. The `Process
Name` column says who removed it.

## Phase C. Restart

1. **Person:** send `/status` to the Telegram bot. Note the answer.
2. Write the results file. **Person:** Start > Power > **Restart**, sign in, and do nothing for
   2 minutes. Was there any window flashing at sign-in? Then start Claude Code again:
   *"continue from phase C"*.
3. **Check.** **Pass:** `running: true` with nobody starting it, `enabled: true`, and the log
   ends with `desktop start ok` at sign-in time.
4. **Person:** did Telegram say `[DESKTOP] Scanner started` with `Cause: system rebooted (1m ago)`
   or similar? Did a popup appear?
5. Repeat the **Check** at 5 and 15 minutes after sign-in, as in phase B.

## Phase D. Shutdown and power on

1. Write the results file. **Person:** Start > Power > **Shut down**, wait 30 seconds, power
   on, sign in, wait 2 minutes, start Claude Code: *"continue from phase D"*.
2. **Check.** **Pass:** running and enabled, as in phase C.
3. **Person:** what was the cause in the Telegram start message? With Windows' *Fast Startup*
   on, a shutdown is a kind of hibernation, so `service restarted (system up ...)` is expected
   here and is not a failure. Record which one it said. `powercfg /a` lists whether Fast
   Startup is available; an uptime of a few minutes means it was a full start.

## Phase E. Sign out and in

1. Write the results file. **Person:** Start > your name > **Sign out**, sign in again, wait
   2 minutes, start Claude Code: *"continue from phase E"*.
2. **Check.** **Pass:** running and enabled. Windows ends a user's programs at sign-out, so
   the log should show the scanner stopping and a new `start` at sign-in.
3. Look at `crypto_alerts_desktop_bitvavo.log` around the sign-out. Was there a
   `Scanner stopped`, or did it end without one? Record which; both are acceptable.

## Phase F. Sleep

1. Write the results file. **Person:** Start > Power > **Sleep**, wait at least 5 minutes, wake
   it. Claude Code may still be open.
2. **Pass:** within 2 minutes the scanner log shows a new `Connected to` / `Subscribed to`
   line, or `Connection back after`. `/status` in Telegram says `Prices: coming in`.

## Phase G. A pause survives a restart

1. **Person:** send `/off` to the bot. It must answer `Alerts are off.`
2. Write the results file. **Person:** restart, sign in, start Claude Code: *"continue from phase G"*.
3. **Check:** `running: true`, `paused: true`. **Person:** does the Telegram start message say
   `Alerts are off`? Does the window show `alerts paused with /off in Telegram`?
4. **Person:** send `/on`. It must answer `Alerts are on.` **Check:** `paused: false`.

## Phase H. Off stays off

1. **Person:** click **Turn off**. **Check.** **Pass:** not running, `enabled: false`, the Run
   value is gone, and the log ends with `desktop off ok`.
2. Write the results file. **Person:** restart, sign in, wait 2 minutes, start Claude Code:
   *"continue from phase H"*.
3. **Check.** **Pass:** **not** running, no new `start` line in `scanner-admin.log`, and no
   start message in Telegram.
4. Ask whether the scanner should be on or off on this PC from now on, and leave it that way.

## Report

Keep the results in `windows_test_results\windows-restart-test-<date>.md` in the project
folder. Git ignores that folder. Update it before every restart, so nothing is lost.

```
# Windows restart test results
Windows: ...   Python: ...   Commit: ...

| Phase | Result (pass / fail / not tested) | What was seen, and by whom |
|---|---|---|

## Login entry checks
| Time | Phase | running | enabled | Run value | StartupApproved | Last scanner-admin.log line |
|---|---|---|---|---|---|---|

## Problems
For each: what happened, what was expected, the exact error, the likely cause (file:line).
```

Paste the whole `scanner-admin.log` at the end: it holds no secrets, only times, actions,
on/off state and process numbers. Leave out user names, computer names, home folder paths,
tokens and chat ids. End with a short summary: what works, what doesn't, what was not tested.

**Fixing problems:** only after the report, and only if the person agrees. Work on a new
branch, add a test where possible, run both tests from phase A again, and ask before pushing.
The same code also runs on Linux and macOS, so don't break those.
