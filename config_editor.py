"""
Interactive editor for config.json.

Reads its definitions from scanner_core.py, so the editor and the scanner can
never drift apart: one place holds the defaults and the allowed ranges.
"""
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from scanner_core import (ALERT_ON, CONFIG_FILE, DEFAULT_CONFIG, CONFIG_BOUNDS,
                           EXCHANGES, sanitize_config)
except ImportError:
    print("ERROR: scanner_core.py must sit in the same folder as this editor.")
    sys.exit(1)

FIELDS = [
    ("exchange", "Exchange to read prices from", "choice"),
    ("quote_asset", "Quote asset (EUR on Bitvavo, USDC on Binance)", "text"),
    ("alert_label", "Label in front of alerts, eg PI or DESKTOP ('-' to clear)", "label"),
    ("alert_on", "Alert on 'rises', 'falls' or 'both'", "choice"),
    ("alert_threshold_percent", "Rise in % that triggers an alert", "float"),
    ("fall_threshold_percent", "Fall in % that triggers an alert", "float"),
    ("follow_threshold_percent", "Rise or fall in % that triggers an alert for coins you follow", "float"),
    ("window_minutes", "Time window in minutes", "int"),
    ("baseline_mode", "Compare against 'lowest' in the window (for falls: the highest) or 'oldest'", "choice"),
    ("require_full_window", "Only alert once the window is full? yes/no", "bool"),
    ("require_new_high", "Only alert at a new window high, or low for falls? (blocks bounces) yes/no", "bool"),
    ("min_quote_volume_24h", "Minimum 24h volume in the quote asset (0 = off)", "float"),
    ("max_alerts_per_minute", "Maximum alerts per minute (all coins together)", "int"),
    ("min_alert_interval_seconds", "Minimum seconds between alerts for one coin", "int"),
    ("store_snapshots", "Save price snapshots to the database? (nothing reads them) yes/no", "bool"),
    ("store_every_seconds", "Store a snapshot every X seconds", "int"),
    ("snapshot_retention_days", "Keep snapshots for X days (0 = never prune)", "int"),
    ("notify_on_start", "Send a message when the scanner starts? yes/no", "bool"),
    ("enable_telegram_alert", "Telegram alerts on? yes/no", "bool"),
    ("telegram_commands", "Listen to commands and buttons in Telegram? yes/no", "bool"),
    ("alert_trend", "Add the coin's 7-day trend to each alert? yes/no", "bool"),
    ("measure_results", "Measure what the price did a day after each alert? yes/no", "bool"),
    ("follow_summary_time", "Daily overview of coins you follow at (HH:MM, or off)", "time"),
    ("enable_popup", "Desktop popups on? (desktop version only) yes/no", "bool"),
    ("enable_sound", "Sound on alert? (desktop version only) yes/no", "bool"),
    ("popup_test_on_start", "Test popup at startup? yes/no", "bool"),
    ("max_popups_per_batch", "Max popups at once before it becomes one summary", "int"),
    ("telegram_batch_seconds", "Group alerts together for X seconds", "float"),
    ("telegram_max_retries", "Telegram attempts on failure", "int"),
    ("telegram_timeout_seconds", "Telegram timeout in seconds", "int"),
    ("symbol_refresh_minutes", "Refresh the symbol list every X minutes (0 = off)", "int"),
    ("preemptive_reconnect_hours", "Pre-emptive reconnect after X hours", "int"),
    ("rest_timeout", "REST timeout in seconds", "int"),
    ("reconnect_delay_seconds", "Reconnect delay in seconds", "int"),
    ("log_to_console", "Also log to console? (off under systemd) yes/no", "bool"),
    ("log_max_mb", "Max log size per file in MB", "int"),
    ("log_backup_count", "Number of old log files to keep", "int"),
]

CHOICES = {"baseline_mode": ("lowest", "oldest"),
           "alert_on": ALERT_ON,
           "exchange": tuple(sorted(EXCHANGES))}
SERVICE_NAME = "crypto-scanner.service"

# Dutch answers still work, since that is what earlier versions asked for.
YES = ("yes", "y", "true", "1", "ja", "j")
NO = ("no", "n", "false", "0", "nee")


def find_service():
    """
    Locates the systemd service and returns 'system', 'user' or None.

    'systemctl list-unit-files' also exits 0 for a unit that does not exist, so
    that is no use as a test. 'systemctl cat' does return 1 properly. A user
    service (Ubuntu desktop) is only visible with --user.
    """
    if not shutil.which("systemctl"):
        return None
    if os.path.exists(f"/etc/systemd/system/{SERVICE_NAME}"):
        return "system"
    if os.path.exists(os.path.expanduser(f"~/.config/systemd/user/{SERVICE_NAME}")):
        return "user"
    for scope, extra in (("system", []), ("user", ["--user"])):
        try:
            if subprocess.run(["systemctl", *extra, "cat", SERVICE_NAME],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=5).returncode == 0:
                return scope
        except Exception:
            pass
    return None


def restart_hint():
    """
    How you restart depends on how the scanner runs, not on which script you used.

    On the Pi it is a system service, on an Ubuntu desktop it can be a user
    service, and otherwise it just runs in a terminal. Blindly suggesting
    'sudo systemctl restart' only produces 'Unit not found'.
    """
    scope = find_service()
    if scope == "system":
        return [f"sudo systemctl restart {SERVICE_NAME}"]
    if scope == "user":
        return [f"systemctl --user restart {SERVICE_NAME}"]
    if sys.platform.startswith("win"):
        return ["Close the scanner window and double-click start_scanner.bat again"]
    return ["Stop the scanner with Ctrl+C and start it again:", "./run_scanner.sh"]


def bounds_hint(key):
    if key in CONFIG_BOUNDS:
        low, high = CONFIG_BOUNDS[key]
        return f" ({low}-{high})"
    return ""


def ask(key, prompt, kind, current):
    hint = bounds_hint(key)
    while True:
        try:
            raw = input(f"{prompt}{hint} [{current}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted; nothing was saved.")
            sys.exit(1)

        if raw == "":
            return current

        if kind == "bool":
            low = raw.lower()
            if low in YES:
                return True
            if low in NO:
                return False
            print("  Please answer yes or no.")
            continue

        if kind == "choice":
            low = raw.lower()
            if low in CHOICES[key]:
                return low
            print(f"  Choose one of: {', '.join(CHOICES[key])}")
            continue

        if kind == "label":
            if raw in ("-", "none", "NONE"):
                return ""          # fall back to the launcher's own name
            value = raw.upper()
            if len(value) > 12 or not value.replace(" ", "").replace("-", "").isalnum():
                print("  Use up to 12 letters, digits, spaces or dashes, or '-' to clear.")
                continue
            return value

        if kind == "time":
            value = sanitize_config({key: raw})[key]
            # An invalid time falls back to the default, so compare what was typed.
            if value != "off" and value.replace(":", "") != raw.replace(":", "").replace(".", "").zfill(4):
                print("  Use hours and minutes, for example 09:00, or off.")
                continue
            return value

        if kind == "text":
            value = raw.upper()
            if not value.isalnum():
                print("  Use letters and digits only, for example USDC.")
                continue
            return value

        try:
            value = float(raw) if kind == "float" else int(raw)
        except ValueError:
            print("  Invalid input, please enter a number." if kind == "float"
                  else "  Invalid input, please enter a whole number.")
            continue

        if key in CONFIG_BOUNDS:
            low, high = CONFIG_BOUNDS[key]
            if not (low <= value <= high):
                print(f"  Must be between {low} and {high}.")
                continue
        return value


def main():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print(f"Note: config.json is unreadable ({e}); starting from the defaults.\n")
            raw = {}
    else:
        raw = {}

    config = sanitize_config(raw)

    print("Current configuration:\n")
    for key, _, _ in FIELDS:
        print(f"  {key}: {config[key]}")
    print("\nEnter = keep the current value. Ctrl+C = quit without saving.\n")

    for key, prompt, kind in FIELDS:
        config[key] = ask(key, prompt, kind, config[key])

    # Last safety net: never write anything the scanner would reject.
    config = sanitize_config(config)

    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CONFIG_FILE)

    print(f"\nSaved to {CONFIG_FILE}. Now restart the scanner:")
    for line in restart_hint():
        print(f"  {line}")


if __name__ == "__main__":
    main()
