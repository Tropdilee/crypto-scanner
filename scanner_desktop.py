"""
Desktop launcher for Ubuntu, Windows and macOS.

The same scanner as on the Raspberry Pi, with popups and sound added.
Stop it with Ctrl+C.

Starting it:
  Ubuntu/macOS   ./venv/bin/python scanner_desktop.py
  Windows        venv\\Scripts\\python scanner_desktop.py
"""
from scanner_core import Scanner, load_config
from desktop_notify import DesktopNotifier

# One database per exchange, so switching source never mixes EUR prices with
# USDC ones and your old history stays readable.
_EXCHANGE = load_config()["exchange"]
DB_FILE = f"crypto_alerts_desktop_{_EXCHANGE}.db"
LOG_FILE = f"crypto_alerts_desktop_{_EXCHANGE}.log"


def main():
    scanner = Scanner(
        db_file=DB_FILE,
        log_file=LOG_FILE,
        logger_name="DesktopScanner",
        label="Desktop scanner",
        default_alert_label="DESKTOP",
        sink_factories=[DesktopNotifier],
    )

    if scanner.config["popup_test_on_start"]:
        for sink in scanner.sinks:
            if isinstance(sink, DesktopNotifier):
                sink.test()

    print("Scanner running. Stop with Ctrl+C.\n")
    scanner.run()


if __name__ == "__main__":
    main()
