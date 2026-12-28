# Crypto scanner (Bitvavo / Binance)

Watches every spot market on an exchange and sends you a Telegram message (and,
on a desktop, a popup) when a coin rises fast: by default +15% within 60 minutes. It can watch for fast falls too.
Runs on your own computer, on a Raspberry Pi or any always-on Linux machine, or
both, managed from one window.

> **Disclaimer - read this first.** This tool only sends notifications. It does
> not trade, it is not financial advice, and an alert is not a signal to buy.
> Measured over weeks of real data, a fast price rise was followed by a further
> rise about half the time or less; on Bitvavo, more often by a fall. Treat an
> alert as "something is moving, have a look". Crypto is volatile and you can
> lose money. You use this software at your own risk; see [LICENSE](LICENSE).

## Install

| System | How |
|---|---|
| Windows | Double-click `install.bat` |
| macOS | Double-click `install.command`. The first time, macOS may refuse a downloaded file: right-click it, choose **Open**, then **Open** |
| Linux | `./install.sh` in a terminal |

Each finds Python 3.9 or newer and runs `install.py`, or says how to get Python first. On
Windows it can install Python for you. Python from the Microsoft Store does not work: it cannot
make the scanner start at login. Already have Python? `python3 install.py` does the same.

The installer asks where the scanner should run:

1. **This computer only** - fine for a desktop; a laptop only scans while it is awake.
2. **A remote device only** - a Raspberry Pi, or any Debian/Ubuntu machine with systemd
   that you can reach over SSH. It is installed there as a service that starts at boot.
3. **Both** - you pick which one runs, so you never get every alert twice.

It sets up a Python environment, stores your Telegram details encrypted, sets up an SSH
key for the remote device if needed (you type that device's password once), copies the
files and installs the service. It uses only the Python standard library, so it runs
before anything else is installed, and it is safe to run again.

Then use the manager window for everything day to day:

```bash
./run_manager.sh            # Windows: run_manager.bat, macOS: run_manager.command (double-click)
```

To update a remote device after changing the code:

```bash
python3 install.py --update
```

It copies the latest files (never its `config.json`, `.env` or database) and offers to
restart the scanner there.

**Tested on:** Ubuntu 24.04 as "this computer", and a Raspberry Pi 3 running Raspberry
Pi OS (Debian 13) as the remote device. On **Windows and macOS** every change is tested
automatically on GitHub's machines: installing, turning the scanner on and off, the
manager window and a live exchange connection. On a **Windows 11** PC, popups, sound, Telegram,
starting by itself after a restart, shutdown or sign-out, and reconnecting after sleep were also
tried by hand and work. Not tried by hand yet: macOS, managing a remote device from Windows or
macOS, and the trend, Follow and Ignore features on Windows. Reports are welcome.
[docs/windows-test.md](docs/windows-test.md) and
[docs/windows-restart-test.md](docs/windows-restart-test.md) are step-by-step Windows tests for
Claude Code.

## Telegram

1. Message `@BotFather` in Telegram, send `/newbot`, and copy the token it gives you.
2. Send your new bot any message (a bot cannot start a conversation itself).
3. Find your chat id: `test_telegram.py` below looks it up for you. Or message
   [@userinfobot](https://t.me/userinfobot) in Telegram: it answers with your id. Check the
   username exactly, as look-alike bots exist. It is a separate service, and it sees your
   Telegram profile, as any bot you message does.
4. Store the details, encrypted:

```bash
./venv/bin/python secrets_store.py set        # token hidden while typing
./venv/bin/python test_telegram.py            # finds your chat id, sends a test message
```

The installer and the manager window can do this for you too.

Credentials are stored encrypted in `.env` (`TELEGRAM_BOT_TOKEN_ENC` / `TELEGRAM_CHAT_ID_ENC`)
with the key in `~/.config/crypto-scanner/secret.key`, outside the project and readable
only by you. Plain `TELEGRAM_BOT_TOKEN=` lines are still read, but the scanner warns until
you run `secrets_store.py encrypt`.

What encryption protects against: the scanner must start by itself after a reboot, so the
key lives on the same machine. It stops the token leaking through copies of the project
(backups, uploads, a screenshot of the file). It does not stop someone who can already log
in to that machine as you.

### Commands

Send these to your bot while the scanner runs:

| Command | What it does |
|---|---|
| `/status` | Is it working, with which settings, and how many alerts in the last 24 hours |
| `/off` | Pause alerts. `/off 10` pauses them for 10 minutes |
| `/on` | Alerts on again, without waiting for the window to fill |
| `/set 15` | Alert at a rise of 15%, and `/set -10` at a fall of 10%. Saved, and used at once |
| `/alerts both` | Alert on `rises`, `falls` or `both` |
| `/follow BTC` | Alert sooner for this coin, and include it in the daily overview. Undo: `/unfollow BTC` |
| `/ignore BTC` | No more alerts for this coin. Undo: `/unignore BTC` |
| `/lists` | The coins you follow and ignore |
| `/results` | What prices did after earlier alerts, split by trend |

Each alert also has **Follow** and **Ignore** buttons that do the same.

- `/off` pauses the alerts; the scanner keeps running, because otherwise it could not hear
  `/on`. A pause survives a restart. Turning the scanner on in the manager window ends it.
- Only the chat you configured is obeyed. If that is a group, every member can use them.
- Telegram allows **one listener per bot**. If another program or a second scanner listens on
  the same bot, give each its own, or set `telegram_commands` to off in one of them.

### Trend, Follow and Ignore

Each alert says what the coin did before the jump:

```
7 days before today: rising, +23.0%, 5 of 7 days up
30 days: 8% below the high
Earlier alerts in 30 days: 3
```

- Today is left out of the 7 days on purpose: the coin has just jumped, so otherwise nearly
  every alert would say "rising". Less than 5% either way is called sideways. Days run from
  midnight to midnight UTC, as on the exchange.
- It describes the past. Whether it predicts anything is being measured, see below.
- If the exchange does not answer within a few seconds, the alert is sent without it. Turn it
  off with `alert_trend`.
- **Follow**: alerts from `follow_threshold_percent` (default 8%, up or down), also when little of the coin
  is traded, and a daily overview in Telegram at `follow_summary_time` (default 09:00 on that
  machine's clock, or `off`). No overview is sent while alerts are paused.
- **Ignore**: never an alert. A coin is on one list at most; the last choice counts.
- The lists are kept per device, in its `config.json`, and changes work without a restart.

### Fast falls

Off by default. Turn them on with `/alerts both` in Telegram, or `alert_on` in Settings
(`rises`, `falls` or `both`). Falls have their own percentage: `fall_threshold_percent`.

- The rule is the one for rises, upside down: against the **highest** price in the window, and
  only at a new low, so a coin that just comes back from a spike gives no alert.
- An alert starts with 📈 or 📉. A coin can give one alert of each kind per hour.
- When the whole market crashes you get five separate alerts, and after that one combined message
  every two minutes. Coins you follow always get their own alert.
- `/results` measures falls apart from rises. A fast fall is not a signal to buy or to sell: it
  can go on falling.

### Does the trend matter?

A day after each alert the scanner looks up the price 1 and 24 hours later, and the trend at
the time of the alert. `/results` in Telegram, or `./venv/bin/python results.py`, sums it up.

- It gives no verdict before there are 30 alerts with a rising trend and 30 with a sideways or
  falling one. After that it says whether the difference can be chance. That test is a rough
  one: alerts on the same day often move together, so a small difference proves nothing.
- Only alerts that fit the current threshold and window count (`results.py --all` shows every
  one), and one per coin per 24 hours. Coins you ignore give no alerts, so they are not in it.
- Prices are read from past 5-minute candles, so the scanner may be off in between. Fees and
  spread are not included. Turn it off with `measure_results`.

## The manager window

![Settings tab of the manager window](docs/manager-settings.png)

- **Where the scanner runs**: on/off for this computer and for the remote device.
  Turning one on offers to turn the other off. "On" also means it comes back by itself:
  at boot on a remote device, at login on a desktop. On Windows and macOS it runs as a
  background process; unlike a systemd service it is not restarted if it crashes. On
  macOS, keep the project folder out of Desktop, Documents and Downloads: macOS may stop
  programs started at login from reading those.
- **Overview & log**: status, memory, temperature, and the end of the saved log file,
  refreshed only when that file changes. It reads the file and is not wired into the
  scanner, so closing the window never affects the scanner.
- **Settings**: every value from `config.json`, checked by the device itself; values it
  refuses keep their current value. Changes apply after a restart, except the settings for
  follow and for falls.
- **Telegram**: new details are encrypted on the device they are for. For a remote
  device they travel over SSH on stdin, never on a command line. Only the last 4
  characters are ever shown.
  The quote assets to choose from come from the exchange itself. The minimum volume is counted
  in the quote asset, so choosing another one converts it (100,000 EUR is about 2 BTC).
- **Follow** and **Ignore**: search the coins of your exchange, and add or remove them on each
  list. If the exchange does not answer you can still type a name.
- **View** menu: light or dark, and larger text. The window remembers it. **Help** menu: this
  guide, donations, and the version.

Remote devices are reached over SSH with your key. The window's connection settings
(no secrets) live in `~/.config/crypto-scanner-gui/settings.json`. While it is open it
keeps one SSH connection to the remote device (about 7 MB there). On Windows, ssh cannot
keep a shared connection, so it logs in for each check and reads the log every 15 seconds.

Prefer the terminal? `./venv/bin/python config_editor.py` edits the same settings.

## How alerts work

Every market streams its price about once a second over one WebSocket connection, so the
exchange's rate limits are never close. For each market the scanner keeps a rolling
window (default 60 minutes) and alerts on a rise when **all** of these hold (for falls, see
[Fast falls](#fast-falls)):

- the coin is not on your ignore list;
- the price is at least the threshold (default 15%, or 8% for a coin you follow) above the
  **lowest** price in the window;
- the price is also the **highest** in the window (`require_new_high`);
- the window has filled up (so no alerts for about an hour after a start);
- that coin has not alerted in the last hour;
- the coin trades at least `min_quote_volume_24h` (default 100,000 EUR) a day, or you follow it;
- fewer than 20 alerts went out in the last minute, across all coins.

Why `require_new_high`: crypto pairs regularly print a one-minute wick 20% below the
market. Measured from that low, any bounce clears the threshold, so without this check
you get alerts about coins that are falling. A real breakout makes new highs; a bounce
off a crash low does not.

Each start sends a Telegram message saying whether the **machine rebooted** or only the
**scanner restarted** (usually after a crash), so an unexpected one tells you something
happened.

## Choosing the exchange

`exchange` is `bitvavo` (default) or `binance`.

| | Bitvavo | Binance |
|---|---|---|
| Default quote asset | EUR | USDC |
| Markets tracked | ~426 EUR (only 11 USDC) | ~258 USDC |
| Price feed | `ticker24h`, explicit market list | `!miniTicker@arr`, one combined stream |

Leave `quote_asset` empty to get the exchange's own default. Each exchange writes its
own log and database (`crypto_alerts_headless_bitvavo.log`, ...).

The defaults (60 minutes / 15%) were measured on Bitvavo, whose euro markets are thin:
15 minutes / 7% produced over a hundred alerts a day there. If you switch exchange,
measure again rather than keeping the numbers:

```bash
./venv/bin/python calibrate_threshold.py                     # exchange from config.json
./venv/bin/python calibrate_threshold.py --exchange binance --coins 60 --days 21
./venv/bin/python calibrate_threshold.py --falls             # the same for fast falls
```

It replays the scanner's exact rule over real one-minute candles (wicks included) on
coins sampled across the whole volume range, and estimates alerts per day and what the
price did afterwards. Fees, spread and slippage are not included.

## Files

```
install.py               installer: this computer, a remote device, or both (--update)
install.bat / .command / .sh   double-click installers: find Python, then run install.py
manager_gui.py           the manager window (run_manager.sh opens it, run_manager.bat on Windows)

scanner_core.py          all the scanning logic: exchanges, alert rule, database, Telegram
scanner_headless.py      launcher for a Pi / server, run under systemd
scanner_desktop.py       launcher with popups and sound, for a desktop or laptop
desktop_notify.py        popups and sound per operating system
telegram_commands.py     commands and the buttons under alerts, from Telegram
trend.py                 the trend in alerts and the daily overview, and coin names
results.py               measures and sums up what prices did after alerts
platform_support.py      processes, start at login and uptime per operating system

scanner_admin.py         status, settings and on/off, used by the window locally and over SSH
secrets_store.py         encrypted Telegram credentials
config_editor.py         settings in the terminal
calibrate_threshold.py   measure which threshold and window suit an exchange
test_telegram.py         check your Telegram setup
install_headless.sh      installs the headless service; install.py runs it on the remote device
run_scanner.sh           run the desktop scanner in a terminal (start_scanner.bat on Windows)
tests/test_scanner.py    regression tests
tests/smoke_background.py  turns a throwaway copy on and off for real
```

All machines share one `config.json` format; the headless launcher simply ignores the
popup settings.

## Logs and data

- Logs go to `crypto_alerts_<headless|desktop>_<exchange>.log`, rotated at 5 MB.
  `log_to_console` also sends them to the console, which on a systemd service means the
  journal: handy for `journalctl -u crypto-scanner.service -f`, but every line is then
  written twice, which matters on an SD card.
- Alerts are always stored in the SQLite database. Price snapshots are off by default
  (`store_snapshots`): the scanner never reads them back, and at one per minute for 426
  markets they came to about 90 MB a day. When on, they are saved every 5 minutes and
  deleted after 14 days.

## Tests

```bash
./venv/bin/python tests/test_scanner.py
```

No network or Telegram needed. It runs in a temporary folder, so your real
`config.json`, database and logs are never touched. `tests/smoke_background.py --live`
does the same with a real scanner and exchange connection. GitHub runs both on Linux,
Windows and macOS for every push.

## Uninstall

Turn the scanner off in the manager window on each device (this also stops it starting
at boot), then delete the project folder and `~/.config/crypto-scanner`. On a remote
device, also remove the service: `sudo rm /etc/systemd/system/crypto-scanner.service`
followed by `sudo systemctl daemon-reload`. On a Linux desktop the user service is
`~/.config/systemd/user/crypto-scanner.service`. On Windows and macOS, turning it off
also removes the login entry.

## Support this project

The scanner is free. If it is useful to you, you can
[buy me a coffee on Ko-fi](https://ko-fi.com/tropdilee). It helps me stay awake on those nights
when I can't let go and just have to see it working. Donations give no extra features or
trading advice.

## License

MIT, see [LICENSE](LICENSE). No warranty: see the disclaimer at the top.
