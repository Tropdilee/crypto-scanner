"""
End-to-end check of on/off, with the real scanner in a throwaway copy.

    ./venv/bin/python tests/smoke_background.py [--live]

Turns the scanner on in the background, opens the manager window on it, and turns
it off again, checking that it stopped cleanly. With --live it must also connect to
the exchange. Never uses your own config, credentials, service or login entry.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOLDER = os.path.join(tempfile.mkdtemp(prefix="scanner-smoke-"), "with space")
LOG = os.path.join(FOLDER, "crypto_alerts_headless_bitvavo.log")
ROLE = ["--role", "headless"]           # this role never installs a systemd user service
os.environ["CRYPTO_SCANNER_UNIT"] = "crypto-scanner-smoke-test.service"
os.environ["CRYPTO_SCANNER_LOGIN_NAME"] = "crypto-scanner-smoke-test"
os.environ["CRYPTO_SCANNER_KEY_FILE"] = os.path.join(FOLDER, "keys", "secret.key")


def admin(action):
    r = subprocess.run([sys.executable, os.path.join(FOLDER, "scanner_admin.py"), *ROLE, action],
                       capture_output=True, text=True, timeout=90)
    assert r.stdout.strip(), r.stderr
    answer = json.loads(r.stdout.strip().splitlines()[-1])
    print(action, "->", json.dumps(answer.get("service", answer)), answer.get("message", ""))
    assert answer["ok"], answer
    return answer


def log_text():
    try:
        with open(LOG, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def wait_for(text, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if text in log_text():
            return True
        time.sleep(0.5)
    return False


def check_window():
    sys.path.insert(0, FOLDER)
    import tkinter as tk
    import manager_gui as G
    G.SETTINGS_FILE = os.path.join(FOLDER, "gui-settings.json")
    G.LocalTarget.role = "headless"
    root = tk.Tk()
    failures = []
    root.report_callback_exception = lambda *e: failures.append(e)
    app = G.App(root)
    end = time.time() + 30
    while time.time() < end and not (app.state["local"] and app.txt.get("1.0", "end").strip()):
        root.update()
        time.sleep(0.05)
    status, shown = app.state["local"], app.txt.get("1.0", "end").strip()
    restart_usable = not app.btn_restart.instate(["disabled"])
    # The Follow and Ignore tabs, through the real helper and the real market list.
    shown_coins = lambda name: list(app.list_box[name].get(0, "end"))
    for name in ("follow", "ignore"):
        app.list_entry[name].set("btc")
        app.add_coins(name)
        end = time.time() + 30
        while time.time() < end and shown_coins(name) != ["BTC"]:
            root.update()
            time.sleep(0.05)
        assert shown_coins(name) == ["BTC"], (name, app.lbl_msg.cget("text"))
    assert shown_coins("follow") == [], "ignoring a followed coin must take it off the follow list"
    # Search instead of typing the whole name: BT leaves BTC out, because it is on the list already.
    def until(ready, seconds=60):
        end = time.time() + seconds
        while time.time() < end and not ready():
            root.update()
            time.sleep(0.05)
        assert ready(), (app.lbl_msg.cget("text"), app.coin_info["follow"].cget("text"))

    app.tabs.select(3)
    until(lambda: app.coin_box["follow"].size() > 100)
    app.list_entry["follow"].set("et")
    offered = app.coin_box["follow"].get(0, "end")
    assert "ETH" in offered and all("ET" in c for c in offered) and offered[0].startswith("ET"), offered
    app.coin_box["follow"].selection_set(offered.index("ETH"))
    app.add_coins("follow")
    until(lambda: shown_coins("follow") == ["ETH"])
    until(lambda: "ETH" not in app.coin_box["follow"].get(0, "end"))
    # Settings: the quote assets come from the exchange, and the volume follows the choice.
    app.tabs.select(1)
    combos = lambda: [w for w in app.form_frame.winfo_children() if w.winfo_class() == "TCombobox"]
    until(lambda: app.form and "USDC" in combos()[1].cget("values"))
    field = lambda key: app.form[key][1]
    assert field("quote_asset").get() == "EUR" and field("min_quote_volume_24h").get() == "100000.0"
    assert str(combos()[1].cget("state")) == "readonly"
    field("quote_asset").set("USDC")
    combos()[1].event_generate("<<ComboboxSelected>>")
    until(lambda: field("min_quote_volume_24h").get() != "100000.0")
    assert 80_000 < float(field("min_quote_volume_24h").get()) < 200_000, field("min_quote_volume_24h").get()
    field("quote_asset").set("EUR")
    combos()[1].event_generate("<<ComboboxSelected>>")
    until(lambda: field("min_quote_volume_24h").get() == "100000.0")
    # A device without the list says why, and typing still works.
    app.markets.clear()
    app.local.admin, real_admin = (lambda action, payload=None, timeout=90: {
        "ok": False, "message": "usage: scanner_admin.py"} if action == "markets" else real_admin(action, payload, timeout)
    ), app.local.admin
    app.load_settings_form()
    until(lambda: any("older version" in str(w.cget("text")) for w in app.form_frame.winfo_children()
                      if w.winfo_class() == "TLabel"))
    assert str(combos()[1].cget("state")) == "normal"
    app.tabs.select(3)
    until(lambda: "older version" in app.coin_info["follow"].cget("text"))
    del app.local.admin
    # The View menu: every combination, remembered for next time, and back again.
    size = lambda: abs(app.fonts[0].cget("size"))
    normal, grey, message = size(), G.GREY, str(app.lbl_host.cget("foreground"))
    app.v_theme.set("dark")
    app.v_size.set("large")
    app.change_looks()
    root.update()
    assert abs(app.alert_font.metrics("linespace") - G.tkfont.nametofont("TkFixedFont").metrics("linespace")) <= 3
    assert size() > normal and G.GREY != grey and str(app.lbl_host.cget("foreground")) == G.GREY != message
    assert (G.load_settings()["theme"], G.load_settings()["text_size"]) == ("dark", "large")
    app.settings.update(theme="purple", text_size="huge")       # an edited settings file
    app.use_text_size()
    app.use_theme()
    root.update()
    assert size() == normal and G.GREY == grey and str(app.lbl_host.cget("foreground")) == grey
    # About: one window however often it is asked for; the button opens Ko-fi, Escape closes it.
    opened, real_open = [], G.webbrowser.open
    G.webbrowser.open = opened.append
    app.show_about()
    about = app.about
    app.show_about()
    root.update()
    assert app.about is about and about.winfo_viewable()
    widgets = [about]
    for w in widgets:
        widgets.extend(w.winfo_children())
    buttons = {w.cget("text"): w for w in widgets if w.winfo_class() == "TButton"}
    buttons["Buy me a coffee (Ko-fi)"].invoke()
    assert opened == [G.DONATE_URL] and about.winfo_exists(), opened
    G.webbrowser.open = real_open
    about.focus_force()
    root.update()
    about.event_generate("<Escape>")
    root.update()
    assert not about.winfo_exists()
    app.show_about()
    app.about.destroy()
    root.destroy()
    assert not failures, failures
    assert status and status["ok"] and status["service"]["running"], status
    assert shown, "the window shows no log"
    assert restart_usable, "Restart must be usable while the scanner runs"
    assert "about an hour" in status["warmup"], status.get("warmup")
    assert not status["service"]["login_missing"], status
    print("manager window: sees the running scanner and its log")


def main():
    shutil.copytree(PROJECT, FOLDER, ignore=lambda d, names: [
        n for n in names if os.path.isdir(os.path.join(d, n))       # all of the scanner's code is in the top folder
        or n in (".env", "config.json") or n.startswith(".git") or n.endswith((".db", ".log", ".docx", ".pid"))])
    with open(os.path.join(FOLDER, "config.json"), "w") as f:
        json.dump({"enable_telegram_alert": False, "log_to_console": False}, f)
    auto = sys.platform in ("win32", "darwin")
    try:
        s = admin("on")["service"]
        assert s["running"] and s["scope"] == "process" and s["enabled"] == auto, s
        again = admin("start")["service"]
        assert again["pid"] == s["pid"], "a second start must not start a second copy"
        if "--live" in sys.argv:
            assert wait_for("Subscribed to", 60), log_text()
            print("connected to the exchange")
        if "--no-window" not in sys.argv:
            check_window()
        new = admin("restart")["service"]
        assert new["running"] and new["pid"] != s["pid"], new
        time.sleep(3)
        began = time.time()
        s = admin("off")["service"]
        assert not s["running"] and not s["enabled"], s
        # A forced kill would take 30 s and leave no 'Scanner stopped' line.
        assert time.time() - began < 25 and log_text().count("Scanner stopped") == 2, log_text()
        left = [n for n in os.listdir(FOLDER) if n.endswith((".pid", ".stop"))]
        assert not left, left
        with open(os.path.join(FOLDER, "scanner-admin.log"), encoding="utf-8") as f:
            history = [line.split()[3] for line in f]
        assert history == ["on", "start", "restart", "off"], history
        print("\nBACKGROUND CHECK PASSED")
    except BaseException:
        print("--- scanner log ---\n" + log_text())
        raise
    finally:
        subprocess.run([sys.executable, os.path.join(FOLDER, "scanner_admin.py"), *ROLE, "off"],
                       capture_output=True)
        shutil.rmtree(os.path.dirname(FOLDER), ignore_errors=True)


if __name__ == "__main__":
    main()
