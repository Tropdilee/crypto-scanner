"""
Crypto scanner installer.

    double-click install.bat (Windows) or install.command (macOS), or run ./install.sh
    python3 install.py          the same, without the Python check
    python3 install.py --update copy the latest code to your remote device


Asks where the scanner should run - this computer, a remote device over SSH
(a Raspberry Pi or any Debian/Ubuntu machine), or both - and sets that up:

  - a Python environment with the packages it needs,
  - your Telegram details, stored encrypted,
  - on a remote device: copies the files, installs it there as a service that
    starts at boot, using your SSH key,
  - which device actually runs it, so you never get every alert twice.

Afterwards, the manager window does everything day to day:
    ./run_manager.sh            (Windows: run_manager.bat)

Uses only the Python standard library, so it runs before anything is installed.
Nothing is sent anywhere except to the remote device you name.
"""
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WINDOWS = os.name == "nt"
VENV_PY = os.path.join(HERE, "venv", "Scripts" if IS_WINDOWS else "bin", "python.exe" if IS_WINDOWS else "python")
GUI_SETTINGS = os.path.expanduser("~/.config/crypto-scanner-gui/settings.json")
# ssh -t gives the remote side a terminal (for sudo prompts). Without a real
# terminal here, -t would swallow answers piped into this installer, so use -n.
TTY = "-t" if sys.stdin.isatty() else "-n"

# What a remote device needs.
REMOTE_FILES = ["scanner_core.py", "secrets_store.py", "scanner_admin.py", "scanner_headless.py",
                "platform_support.py", "telegram_commands.py", "trend.py", "results.py", "config_editor.py", "calibrate_threshold.py", "test_telegram.py",
                "crypto-scanner.service.template", "install_headless.sh", "README.md"]


# ------------------------------------------------------------------ helpers

def say(text=""):
    print(text, flush=True)


def step(text):
    say(f"\n== {text} ==")


def ask(prompt, default=""):
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def ask_yes(prompt, default=True):
    while True:
        a = ask(f"{prompt} (y/n)", "y" if default else "n").lower()
        if a in ("y", "yes", "j", "ja"):
            return True
        if a in ("n", "no", "nee"):
            return False


def ask_choice(prompt, options):
    for i, text in enumerate(options, 1):
        say(f"  {i}) {text}")
    while True:
        a = ask(prompt, "1")
        if a.isdigit() and 1 <= int(a) <= len(options):
            return int(a)


def run(cmd, check=True, interactive=False, **kw):
    """Shows the command, then runs it. Interactive commands keep the terminal."""
    say("  $ " + " ".join(shlex.quote(c) for c in cmd))
    if interactive:
        code = subprocess.call(cmd, **kw)
    else:
        r = subprocess.run(cmd, capture_output=True, text=True, **kw)
        code = r.returncode
        if code != 0:
            say((r.stderr or r.stdout).strip()[-1500:])
    if check and code != 0:
        raise SystemExit(f"\nStopped: that command failed (exit {code}). Fix the problem above and run "
                         f"install.py again; it picks up where it left off.")
    return code


def admin(args, payload=None, remote=None):
    """Run scanner_admin.py here or on the remote device; returns its JSON answer."""
    if remote:
        host, folder = remote
        cmd = ["ssh", "-o", "BatchMode=yes", host,
               f"cd {shlex.quote(folder)} && ./venv/bin/python scanner_admin.py {args}"]
    else:
        cmd = [VENV_PY, os.path.join(HERE, "scanner_admin.py")] + args.split()
    r = subprocess.run(cmd, input=json.dumps(payload) if payload is not None else None,
                       capture_output=True, text=True)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {"ok": False, "message": (r.stderr or r.stdout).strip()[-300:]}


# --------------------------------------------------------------- this computer

def check_python():
    step("Checking Python")
    if sys.version_info < (3, 9):
        raise SystemExit(f"Python 3.9 or newer is needed; this is {platform.python_version()}.")
    say(f"  Python {platform.python_version()} on {platform.system()}: OK")
    missing = []
    try:
        import venv  # noqa: F401
        import ensurepip  # noqa: F401
    except ImportError:
        missing.append("python3-venv")
    try:
        import tkinter  # noqa: F401
    except ImportError:
        missing.append("python3-tk")
    if missing and shutil.which("apt-get"):
        say(f"  Missing: {', '.join(missing)} (needed for the environment / the manager window)")
        if ask_yes("  Install them now with sudo apt-get?"):
            run(["sudo", "apt-get", "install", "-y"] + missing, interactive=True)
        else:
            raise SystemExit(f"Install them with: sudo apt-get install {' '.join(missing)}")
    elif missing:
        hint = " With Homebrew: brew install python-tk." if platform.system() == "Darwin" else ""
        raise SystemExit(f"Missing Python parts: {', '.join(missing)}. Install a full Python from python.org.{hint}")
    if platform.system() == "Linux" and not shutil.which("notify-send"):
        say("  Note: notify-send is missing, so desktop popups won't show. "
            "Install it with: sudo apt-get install libnotify-bin")


def setup_local_env():
    step("Python environment on this computer")
    if not os.path.exists(VENV_PY):
        run([sys.executable, "-m", "venv", os.path.join(HERE, "venv")])
    else:
        say("  venv already exists")
    run([VENV_PY, "-m", "pip", "install", "-q", "--upgrade", "pip"])
    run([VENV_PY, "-m", "pip", "install", "-q", "-r", os.path.join(HERE, "requirements.txt")])
    say("  packages installed")


def setup_local_telegram():
    step("Telegram on this computer")
    store = [VENV_PY, os.path.join(HERE, "secrets_store.py")]
    if os.path.exists(os.path.join(HERE, ".env")):
        run(store + ["encrypt"], cwd=HERE)        # encryption is the standard
    status = subprocess.run(store + ["status"], capture_output=True, text=True, cwd=HERE).stdout.strip()
    say(f"  {status}")
    if "No Telegram details" in status and ask_yes("  Enter your Telegram bot details now?"):
        say("  Get a token from @BotFather, and send your bot one message first.")
        run(store + ["set"], interactive=True, check=False, cwd=HERE)


# ------------------------------------------------------------- remote device

def setup_ssh():
    step("Remote device")
    say("  A Raspberry Pi or any Debian/Ubuntu machine with SSH and systemd.")
    if not shutil.which("ssh"):
        raise SystemExit("No ssh command found. On Windows, enable 'OpenSSH Client' in Optional features.")
    address = ask("  Its address (IP or hostname)")
    user = ask("  Your user name on it")
    folder = ask("  Folder on it", "crypto-scanner")
    if not address or not user:
        raise SystemExit("An address and user are needed.")
    host = f"{user}@{address}"
    ok = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                         "-o", "StrictHostKeyChecking=accept-new", host, "true"],
                        capture_output=True).returncode == 0
    if ok:
        say("  SSH with your key works.")
    else:
        say("  Can't log in with an SSH key yet. Setting one up means typing that device's password once.")
        key = os.path.expanduser("~/.ssh/id_ed25519")
        if not os.path.exists(key) and ask_yes("  Create an SSH key on this computer?"):
            run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key, "-C", "crypto-scanner"], interactive=True)
        if shutil.which("ssh-copy-id"):
            run(["ssh-copy-id", host], interactive=True)
        else:
            # Windows has no ssh-copy-id; this does the same. ssh asks for the password itself.
            if not os.path.exists(key + ".pub"):
                raise SystemExit(f"No SSH key found ({key}.pub). Run install.py again and let it create one.")
            with open(key + ".pub", "rb") as f:
                pub = f.read().strip() + b"\n"
            say("  Adding your key to the device; type its password when asked.")
            subprocess.run(["ssh", host, "umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"], input=pub)
        if subprocess.run(["ssh", "-o", "BatchMode=yes", host, "true"], capture_output=True).returncode != 0:
            raise SystemExit("Still can't log in with the key. Check the address, user and password.")
    return host, folder


def install_remote(host, folder):
    step(f"Copying the scanner to {host}:{folder}")
    run(["ssh", "-o", "BatchMode=yes", host, f"mkdir -p {shlex.quote(folder)}"])
    files = [os.path.join(HERE, f) for f in REMOTE_FILES]
    missing = [f for f in files if not os.path.exists(f)]
    if missing:
        raise SystemExit(f"Missing here: {', '.join(os.path.basename(m) for m in missing)}")
    run(["scp", "-q", "-o", "BatchMode=yes"] + files + [f"{host}:{folder}/"])
    say(f"  {len(files)} files copied (its config.json, .env and database are never overwritten)")

    step(f"Installing on {host}")
    service = ask_yes("  Install it as a service that starts at boot (recommended)?")
    say("  This may ask for your password on that device (for sudo).")
    run(["ssh", TTY, host, f"cd {shlex.quote(folder)} && chmod +x install_headless.sh && "
                            f"./install_headless.sh{'' if service else ' --no-service'}"], interactive=True)
    return service


def setup_remote_telegram(host, folder):
    step(f"Telegram on {host}")
    remote = (host, folder)
    st = admin("--role headless status", remote=remote).get("telegram", {})
    if st.get("configured") and not st.get("error"):
        say(f"  Already stored there (token ...{st['token_last4']}, "
            f"{'encrypted' if st['encrypted'] else 'NOT encrypted'})")
        if not st["encrypted"]:
            say("  " + admin("--role headless encrypt-existing", remote=remote).get("message", ""))
        return
    local_ok = os.path.exists(VENV_PY) and subprocess.run(
        [VENV_PY, "-c", "import secrets_store as s,sys; t,c=s.load_credentials(); sys.exit(0 if t and c else 1)"],
        cwd=HERE, capture_output=True).returncode == 0
    if local_ok and ask_yes("  Use the same Telegram details as on this computer?"):
        # Decrypted here, sent over SSH on stdin, encrypted again there with its own key.
        creds = subprocess.run([VENV_PY, "-c", "import secrets_store as s,json; t,c=s.load_credentials(); "
                                               "print(json.dumps({'token':t,'chat_id':c}))"],
                               cwd=HERE, capture_output=True, text=True).stdout
        r = admin("--role headless set-telegram", payload=json.loads(creds), remote=remote)
        say(f"  {r.get('message')}")
        return
    if ask_yes("  Enter Telegram details for that device now?"):
        run(["ssh", TTY, host, f"cd {shlex.quote(folder)} && ./venv/bin/python secrets_store.py set"],
            interactive=True, check=False)


def remember_remote(host, folder):
    user, address = host.split("@", 1)
    s = {}
    try:
        with open(GUI_SETTINGS, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        pass
    s.update(host=address, user=user, folder=folder)
    os.makedirs(os.path.dirname(GUI_SETTINGS), exist_ok=True)
    with open(GUI_SETTINGS, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    say(f"  The manager window will connect to {host} by itself.")


# ------------------------------------------------------------------- update

def update():
    """Copies the latest code to the remote device; its settings and data stay as they are."""
    say("Crypto scanner: update the remote device\n")
    s = {}
    try:
        with open(GUI_SETTINGS, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        pass
    address = ask("Remote device address", s.get("host", ""))
    user = ask("User", s.get("user", ""))
    folder = ask("Folder", s.get("folder", "crypto-scanner"))
    if not address or not user:
        raise SystemExit("An address and user are needed.")
    host = f"{user}@{address}"
    step(f"Copying to {host}:{folder}")
    files = [os.path.join(HERE, f) for f in REMOTE_FILES]
    run(["scp", "-q", "-o", "BatchMode=yes"] + files + [f"{host}:{folder}/"])
    say(f"  {len(files)} files copied; config.json, .env and the database were left alone")
    st = admin("--role headless status", remote=(host, folder))
    if not st.get("ok"):
        raise SystemExit(f"The device did not answer properly: {st.get('message')}")
    if st["service"]["running"]:
        warmup = st.get("warmup") or "No alerts for a while after it."
        if ask_yes(f"  The scanner is running there. Restart it so it uses the new code? ({warmup})"):
            say("  " + admin("--role headless restart", remote=(host, folder)).get("message", ""))
        else:
            say("  Not restarted: it keeps running the old code until its next restart.")
    else:
        say("  The scanner is off there; it will use the new code when you turn it on.")
    return 0


# --------------------------------------------------------------------- main

DISCLAIMER = ("This tool only sends notifications. It does not trade and it is not financial advice:\n"
              "  measured over weeks of data, a fast price rise is often followed by a fall.")


def main():
    say("Crypto scanner installer\n")
    say(DISCLAIMER + "\n")
    choice = ask_choice("Where should the scanner be installed?", [
        "This computer only",
        "A remote device over SSH only (Raspberry Pi or other Debian/Ubuntu)",
        "Both: this computer and a remote device (you pick which one runs)"])
    local, remote = choice in (1, 3), choice in (2, 3)

    check_python()
    setup_local_env()          # always: the manager window and the tools run from here
    if local:
        setup_local_telegram()

    host = folder = None
    remote_service = False
    if remote:
        host, folder = setup_ssh()
        remote_service = install_remote(host, folder)
        setup_remote_telegram(host, folder)
        if ask_yes("  Let the manager window manage this device?"):
            remember_remote(host, folder)

    step("Which device runs the scanner")
    if local and remote:
        pick = ask_choice("Run it on", [f"the remote device ({host}) - best for 24/7",
                                        "this computer - only while it is on and awake",
                                        "neither for now"])
        if pick == 1:
            say("  this computer: " + admin("--role desktop off").get("message", ""))
            if not remote_service:
                say("  remote: " + admin("--role headless on", remote=(host, folder)).get("message", ""))
            else:
                say("  remote: already running as a service.")
        elif pick == 2:
            say("  remote: " + admin("--role headless off", remote=(host, folder)).get("message", ""))
            say("  this computer: " + admin("--role desktop on").get("message", ""))
        else:
            say("  remote: " + admin("--role headless off", remote=(host, folder)).get("message", ""))
    elif local:
        if ask_yes("  Start the scanner on this computer now?", default=False):
            say("  " + admin("--role desktop on").get("message", ""))
        else:
            say("  Not started. Use the manager window to turn it on.")
    else:
        say("  The remote device runs it" + (" as a service." if remote_service else
                                             ". Turn it on from the manager window."))

    step("Done")
    gui = ("run_manager.bat  (double-click it)" if IS_WINDOWS else
           "run_manager.command  (double-click it)" if platform.system() == "Darwin" else "./run_manager.sh")
    say(f"  Open the manager window:  {gui}")
    say("  Settings, Telegram, on/off and the log are all there.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(update() if "--update" in sys.argv[1:] else main())
    except KeyboardInterrupt:
        say("\nStopped. Run install.py again whenever you like; it is safe to repeat.")
        sys.exit(1)
