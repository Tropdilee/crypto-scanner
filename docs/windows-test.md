# Windows test handoff (for Claude Code)

You are Claude Code on a real Windows PC, in a copy of this repository. Test the
parts of the scanner that GitHub's machines cannot, with the person at the PC.

They start you with: *"Read docs/windows-test.md and carry out the test."*

## What is already known

`.github/workflows/tests.yml` passes on Windows with Python 3.9 and 3.13: installing,
on / restart / off, a clean stop, the manager window opening, and a live Bitvavo
connection. It cannot check popups, sound, the `.bat` files, starting after a real login, and
Telegram from Windows. Those are the point of this test. They all passed on a Windows 11 PC on
2026-12-20/21; [windows-restart-test.md](windows-restart-test.md) covers starting by itself in
more detail, and passed there too.

How it works on Windows: there is no service. `scanner_admin.py` starts
`scanner_desktop.py` as a hidden background process and notes it in
`scanner-desktop.pid`. To stop it, it creates `scanner-desktop.stop`, which the scanner
checks every second. "On" adds a login entry named `crypto-scanner` under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. All of this is in
`platform_support.py` and `scanner_admin.py`.

## Rules

- **Never ask for the Telegram token or chat id in the chat, and never print, read or
  decrypt them.** The person types them into the manager window. Don't open `.env` or
  `%USERPROFILE%\.config\crypto-scanner\secret.key`.
- **In the Claude desktop app, don't run `status`, `on`, `off` or `reg query` in your own
  shell.** It can have a private copy of the registry, so you would check or change the wrong
  one. Run them in the app's Terminal panel, or let the person run them. The manager window
  uses the real registry too.
- Test on this PC only. Don't set up or contact a remote device such as a Raspberry Pi.
- Ask before you reboot, sign out, or install anything outside this folder.
- You cannot see or hear popups and sound. Ask the person, and record their answer.
  Never mark such a step as passed because a command gave no error.
- Don't change code during the test. Finish the list, report, then propose fixes.
- A `WebSocket error` or `WebSocket closed` line just before `Scanner stopped` is normal
  when stopping, not a failure.
- Run the steps one at a time, and wait for the person where a step says **Person**.

Commands below are for PowerShell, in the project folder.

## 0. Preparation

1. **Person:** turn the scanner off on every other computer, or alerts arrive twice.
2. Record the Windows version, and which Python is used:

   ```powershell
   [System.Environment]::OSVersion.VersionString
   py -c "import sys, tkinter; print(sys.version); print(sys.executable)"
   ```

   Needed: Python 3.9 or newer, with tkinter. If the path contains `WindowsApps`, it is the
   Microsoft Store version. That one may keep registry changes to itself, so the login
   entry would not work. Ask the person to install Python from python.org instead.
3. Check that `platform_support.py` and `run_manager.bat` exist. If not, this is an old copy.
4. If `venv`, `.env` or `config.json` already exists, this is not a fresh copy. Say so
   and ask before going on. Back up an existing `config.json`.

## 1. Install

`install.py` asks questions, so answer them through a pipe: this computer only, no
Telegram yet, don't start yet.

```powershell
"1","n","n" | py install.py
```

**Pass:** it ends with `== Done ==` and no error.

## 2. Automatic tests

```powershell
venv\Scripts\python tests\test_scanner.py
venv\Scripts\python tests\smoke_background.py --live
```

**Pass:** `ALL TESTS PASSED` and `BACKGROUND CHECK PASSED`. A manager window flashes up
during the second one; that is normal. Both use a temporary copy and their own login entry.

## 3. The .bat files, popup and sound

1. **Person:** double-click `start_scanner.bat`. Windows may warn about a downloaded file.
   - Does a popup "Crypto Scanner started" appear? Do you hear a sound?
   - Does the window say the scanner is running?
2. **Person:** press Ctrl+C in that window. If it asks to terminate the batch job, answer `N`.
3. Check the log:

   ```powershell
   Get-Content crypto_alerts_desktop_bitvavo.log -Tail 15
   ```

   **Pass:** it has `Subscribed to ... markets` and ends with `Scanner stopped`.
4. **Person:** double-click `run_manager.bat`. The manager window should open, without a
   black console window staying behind it.

If there is no popup, check Windows Settings > System > Notifications and Do Not Disturb
before calling it a bug.

## 4. The manager window

**Person** does these in the window; you check the result.

1. Click **Turn on** for "This computer". The text should become `on (starts at login)`
   and the log should fill. No console window should appear, not even for a moment.
2. You check:

   ```powershell
   venv\Scripts\python scanner_admin.py --role desktop status
   reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v crypto-scanner
   ```

   **Pass:** `"running": true`, `"enabled": true`, and the entry points to this folder.
3. Close the window, wait 10 seconds, run `status` again. The scanner must still run.
4. Open the window again. In **Settings**, change "Maximum alerts per minute" to 19 and
   save. Then try 0: it must be refused, and stay 19. Put it back to 20.
5. Click **Turn off**. **Pass:** it takes a few seconds, not 30. The log ends with
   `Scanner stopped`, `status` gives `"running": false` and `"enabled": false`, and the
   `reg query` now fails because the entry is gone.

## 5. A real alert

The normal settings need an hour and a 15% rise, so make them very sensitive for a moment.
Telegram stays off here, because this can give many alerts.

```powershell
Copy-Item config.json config.before-test.json
'{"changes":{"enable_telegram_alert":false,"window_minutes":1,"alert_threshold_percent":0.1,"min_quote_volume_24h":0,"max_alerts_per_minute":3}}' | venv\Scripts\python scanner_admin.py --role desktop set-config
venv\Scripts\python scanner_admin.py --role desktop start
```

If there is no `config.json` to copy, skip that line and delete `config.json` afterwards
instead of restoring it.

Wait 2 to 5 minutes. **Person:** do alert popups appear, with a readable coin name and
percentage, and a sound? Compare with the alerts in the log.

Always restore the settings afterwards, also when the step fails:

```powershell
venv\Scripts\python scanner_admin.py --role desktop stop
Move-Item -Force config.before-test.json config.json
```

## 6. Telegram

1. **Person:** in the manager window, tab **Telegram**: fill in the token and chat id, then
   **Apply and encrypt**. Only the last 4 characters may show afterwards.
2. **Person:** click **Send test message**. Does it arrive?
3. **Person:** click **Turn on**. A "Scanner started" message should arrive, starting
   with `[DESKTOP]`.
4. You check, without printing any values. **Pass:** it prints `encrypted: True plain: False`.

   ```powershell
   venv\Scripts\python -c "import secrets_store as s; d=s.describe(); print('encrypted:', d['encrypted'], 'plain:', d['plain'])"
   ```

5. **Person:** with the scanner on, send the bot these one by one. Each gets an answer
   within a few seconds:
   - `/status`: says it is running and that prices are coming in
   - `/off 1`: alerts are off; about a minute later it says by itself that they are on again
   - `/off` and then `/on`
   - `/set 12` and then `/set 15`

   No answer? Look for `Telegram commands:` in the log. "Another program is listening" means
   a second scanner or another app uses the same bot.

## 7. Starting at login

Leave the scanner **on**. Save the results so far first (see Report): the restart ends
this session.

1. **Person:** restart the PC, sign in, wait a minute, and start you again with:
   *"Read docs/windows-test.md and continue from step 7."*
2. Run `status`. **Pass:** `"running": true` without anyone starting it, and no console
   window appeared at login.
3. **Person:** did Telegram say `Cause: system rebooted`? "Service restarted" is also
   possible after *Shut down* instead of *Restart*, because Windows then keeps its uptime.
4. Optional. **Person:** let the PC sleep for 5 minutes and wake it. **Pass:** within about
   2 minutes the log shows a new `Connected to` line or keeps growing.

## 8. Finish

Ask whether the scanner should stay on here. If not, turn it off in the manager window and
check that the login entry is gone.

If the login entry is ever missing while the scanner runs (the window then says so in
orange), copy the last lines of `scanner-admin.log` into the report. It lists every on, off,
start and stop with the time. No `off` there? Check first that you looked at the real registry
(see Rules); if you did, something outside the scanner removed it.

## Report

Keep the results in `windows-test-results.md` in the project folder. Git ignores that
file. Update it after every step, so a restart loses nothing.

```
# Windows test results
Windows: ...   Python: ...   Commit: (git log -1 --oneline, or "zip download")

| Step | Result (pass / fail / not tested) | What was seen, and by whom |
|---|---|---|

## Problems
For each: what happened, what was expected, the exact error, the likely cause (file:line).
```

Leave out user names, computer names, home folder paths, tokens and chat ids, so the file
can be shared. End with a short summary for the person: what works, what doesn't, and what
you could not test.

**Fixing problems:** only after the report, and only if the person agrees. Work on a new
branch, add a test where possible, run both tests from step 2 again, and ask before pushing.
The same code also runs on Linux and macOS, so don't break those.

## Short retest after fixes

For a PC that already passed the full test. Download the files again first, then
`"1","n","n" | py install.py` (it keeps `config.json` and `.env`) and step 2.

1. **Restart while off.** With the scanner off, **Restart scanner** must be greyed out.
   Saving a setting must not ask to restart. Then `venv\Scripts\python scanner_admin.py
   --role desktop restart` must refuse, and the scanner must stay off.
2. **Warm-up text.** Set the time window to 30 minutes in Settings and click **Turn on**. The
   question must say "about 27 minutes", not "about an hour". Put it back to 60 afterwards.
3. **Telegram commands.** Step 6, item 5.
4. **Internet outage** (optional). **Person:** turn Wi-Fi off for 3 minutes while the
   scanner runs. **Pass:** one `Cannot connect` line, not a pair every 5 seconds, then
   `Connection back after N failed attempts`.
