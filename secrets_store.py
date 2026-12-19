"""
Encrypted storage for the Telegram credentials.

The token and chat id are kept in .env as TELEGRAM_BOT_TOKEN_ENC and
TELEGRAM_CHAT_ID_ENC, encrypted with a key that lives outside the project:

    ~/.config/crypto-scanner/secret.key     (readable only by you)

so copying, backing up or publishing the project folder carries only data that
is useless without that key.

What this does and does not protect against: the scanner must be able to start
on its own after a reboot, so the key has to sit on the same machine. Anyone
who can log in as you there can read both. This protects against the token
leaking through copies of the project, not against someone already inside.

Encryption is the standard: every tool that writes credentials writes them
encrypted. A plain .env (TELEGRAM_BOT_TOKEN=...) is still read, so an old setup
keeps working, but the scanner warns until you convert it.

Command line:
    ./venv/bin/python secrets_store.py set        enter token and chat id, stored encrypted
    ./venv/bin/python secrets_store.py encrypt    convert an existing plain .env
    ./venv/bin/python secrets_store.py status     show what is stored (last 4 characters only)
"""
import os
import re
import stat
import tempfile

from platform_support import PY_HINT

FIELDS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
ENV_FILE = ".env"

TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,64}$")
CHAT_RE = re.compile(r"^-?\d{3,20}$")


def key_file():
    return os.environ.get("CRYPTO_SCANNER_KEY_FILE",
                          os.path.expanduser("~/.config/crypto-scanner/secret.key"))


def _fernet(create=False):
    try:
        from cryptography.fernet import Fernet
    except ImportError as e:
        raise RuntimeError("the 'cryptography' package is missing; "
                           f"install it with: {PY_HINT} -m pip install cryptography") from e
    path = key_file()
    if not os.path.exists(path):
        if not create:
            raise RuntimeError(f"encrypted credentials found but the key {path} is missing")
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        os.chmod(os.path.dirname(path), 0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    with open(path, "rb") as f:
        return Fernet(f.read().strip())


def read_env(path=ENV_FILE):
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return values


def write_env(values, path=ENV_FILE):
    """Atomic, and the file is never readable by anyone else, not even briefly."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".env.")
    try:
        # mkstemp already creates the file readable only by you.
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for k, v in values.items():
                f.write(f"{k}={v}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_credentials(path=ENV_FILE):
    """-> (token, chat_id). Encrypted values win; plain ones are the fallback."""
    values = read_env(path)
    out = []
    for field in FIELDS:
        enc = values.get(f"{field}_ENC")
        if enc:
            try:
                out.append(_fernet().decrypt(enc.encode()).decode())
            except RuntimeError:
                raise
            except Exception as e:
                # Fernet's InvalidToken carries no message at all, which would
                # leave the log saying nothing useful.
                raise RuntimeError(
                    f"could not decrypt {field} with {key_file()}: the key does not match "
                    f"(was .env copied from another machine, or the key replaced?)") from e
        else:
            out.append(values.get(field) or os.environ.get(field, ""))
    return out[0], out[1]


def validate(token, chat_id):
    problems = []
    if not TOKEN_RE.match(token or ""):
        problems.append("the bot token should look like 123456789:AAH... (digits, a colon, a long code)")
    if not CHAT_RE.match(chat_id or ""):
        problems.append("the chat id should be a number, like 987654321 (groups start with -)")
    return problems


def save_credentials(token, chat_id, path=ENV_FILE):
    """Encrypts and stores both, removing any plain copies from .env."""
    token, chat_id = token.strip(), chat_id.strip()
    problems = validate(token, chat_id)
    if problems:
        raise ValueError("; ".join(problems))
    f = _fernet(create=True)
    values = read_env(path)
    for field in FIELDS:
        values.pop(field, None)
    values["TELEGRAM_BOT_TOKEN_ENC"] = f.encrypt(token.encode()).decode()
    values["TELEGRAM_CHAT_ID_ENC"] = f.encrypt(chat_id.encode()).decode()
    write_env(values, path)
    # Prove the stored copy decrypts to what we were given before reporting success.
    if load_credentials(path) != (token, chat_id):
        raise RuntimeError("verification after saving failed")


def encrypt_existing(path=ENV_FILE):
    """Converts a plain .env in place. Returns False if there was nothing to convert."""
    values = read_env(path)
    if not all(values.get(f) for f in FIELDS):
        return False
    save_credentials(values["TELEGRAM_BOT_TOKEN"], values["TELEGRAM_CHAT_ID"], path)
    return True


def mask(value, keep=4):
    value = value or ""
    if not value:
        return ""
    return "•" * 8 + value[-keep:]


def describe(path=ENV_FILE):
    """Safe-to-show summary: never contains more than the last 4 characters."""
    values = read_env(path)
    encrypted = all(values.get(f"{f}_ENC") for f in FIELDS)
    plain = all(values.get(f) for f in FIELDS)
    info = {"encrypted": encrypted, "plain": plain and not encrypted,
            "configured": encrypted or plain, "token_last4": "", "chat_last4": "",
            "key_file": key_file(), "key_present": os.path.exists(key_file()), "error": ""}
    try:
        token, chat = load_credentials(path)
        info["token_last4"], info["chat_last4"] = token[-4:], chat[-4:]
    except Exception as e:
        info["error"] = str(e)
    return info


def _cli():
    import getpass
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")      # consoles without a bullet character
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "set":
        # getpass hides the token while typing; it needs a terminal, so fall back
        # to plain input when the installer pipes answers in.
        ask_secret = getpass.getpass if sys.stdin.isatty() else input
        token = ask_secret("Telegram bot token (from @BotFather, hidden while typing): ").strip()
        chat = input("Telegram chat id (run test_telegram.py to find it, Enter to skip): ").strip()
        if not chat:
            print("A chat id is needed too. Message your bot, then run: "
                  f"{PY_HINT} test_telegram.py")
            return 1
        try:
            save_credentials(token, chat)
        except ValueError as e:
            print(f"Not saved: {e}")
            return 1
        d = describe()
        print(f"Saved encrypted: token {mask(d['token_last4'])}, chat {mask(d['chat_last4'])}")
        print(f"Key: {d['key_file']} (keep it private; .env is useless without it)")
        return 0
    if cmd == "encrypt":
        try:
            changed = encrypt_existing()
        except Exception as e:
            print(f"Could not encrypt: {e}")
            return 1
        print("Encrypted the existing credentials." if changed
              else "Nothing to convert: no plain credentials in .env.")
        return 0
    if cmd == "status":
        d = describe()
        if d["error"]:
            print(f"Problem: {d['error']}")
        elif not d["configured"]:
            print(f"No Telegram details stored. Run: {PY_HINT} secrets_store.py set")
        else:
            state = "encrypted" if d["encrypted"] else "NOT encrypted (run: secrets_store.py encrypt)"
            print(f"token {mask(d['token_last4'])}, chat {mask(d['chat_last4'])}: {state}")
        return 0
    print("usage: secrets_store.py set | encrypt | status")
    return 2


if __name__ == "__main__":
    import sys
    sys.exit(_cli())
