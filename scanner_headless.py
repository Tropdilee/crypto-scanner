"""
Headless launcher: for a Raspberry Pi or any always-on machine, run under systemd.

No popups and no sound; alerts go to the log file, journald and Telegram.
All the logic lives in scanner_core.py, so the headless and desktop versions
can never drift apart.
"""
from scanner_core import Scanner, load_config

# One database per exchange, so switching source never mixes EUR prices with
# USDC ones and your old history stays readable.
_EXCHANGE = load_config()["exchange"]
DB_FILE = f"crypto_alerts_headless_{_EXCHANGE}.db"
LOG_FILE = f"crypto_alerts_headless_{_EXCHANGE}.log"


def main():
    Scanner(
        db_file=DB_FILE,
        log_file=LOG_FILE,
        logger_name="HeadlessScanner",
        label="Headless scanner",
        default_alert_label="REMOTE",
    ).run()


if __name__ == "__main__":
    main()
