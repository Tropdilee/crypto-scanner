"""
The few things that differ per operating system: processes, starting at login
and uptime. Standard library only.

Linux with systemd does not use the process or login parts: there the scanner is
a systemd service (see scanner_admin.py).
"""
import os
import plistlib
import subprocess
import sys
import time

IS_WINDOWS = os.name == "nt"
IS_MAC = sys.platform == "darwin"

# How to call the project's Python, for messages shown to the user.
PY_HINT = "venv\\Scripts\\python" if IS_WINDOWS else "./venv/bin/python"

# Extra subprocess arguments that stop Windows opening a console window per command.
NO_WINDOW = {"creationflags": 0x08000000} if IS_WINDOWS else {}

# Login entry name; overridable so the tests never touch a real one.
LOGIN_NAME = os.environ.get("CRYPTO_SCANNER_LOGIN_NAME", "crypto-scanner")
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def python_exe():
    """This Python, but never pythonw.exe: that one has no output to read."""
    folder, name = os.path.split(sys.executable)
    if IS_WINDOWS and name.lower() == "pythonw.exe":
        return os.path.join(folder, "python.exe")
    return sys.executable


# --------------------------------------------------------------- processes

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    _k32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    _k32.GetTickCount64.restype = ctypes.c_ulonglong
    _QUERY_LIMITED, _STILL_ACTIVE = 0x1000, 259


def process_identity(pid):
    """
    A text that identifies a running process, or None when it is not running.

    Linux and macOS give the command line. Windows gives the start time, because
    the command line is not readable there without extra packages. Windows also
    has no harmless os.kill(pid, 0): signal 0 is Ctrl+C there.
    """
    if IS_WINDOWS:
        handle = _k32.OpenProcess(_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if not _k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return None
            return f"started:{(times[0].dwHighDateTime << 32) | times[0].dwLowDateTime}"
        finally:
            _k32.CloseHandle(handle)
    if os.path.isdir("/proc/self"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip() or None
        except OSError:
            return None
    return _ps("-ww", "-p", str(pid), "-o", "command=") or None


def _ps(*args):
    try:
        return subprocess.run(["ps", *args], capture_output=True, text=True,
                              errors="replace", timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def mac_processes():
    """[(pid, command line)] on macOS, which has no /proc."""
    out = []
    for line in _ps("-axww", "-o", "pid=,command=").splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            out.append((int(pid), command.strip()))
    return out


def mac_rss_mb(pid):
    value = _ps("-p", str(pid), "-o", "rss=")
    return round(int(value) / 1024) if value.isdigit() else None


def uptime_seconds():
    """Seconds since the machine booted, or None if unknown."""
    try:
        if IS_WINDOWS:
            return _k32.GetTickCount64() / 1000
        if IS_MAC:
            # Prints: { sec = 1790000000, usec = 0 } Mon Sep 21 ...
            out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"],
                                 capture_output=True, text=True, timeout=5).stdout
            return max(0.0, time.time() - int(out.split("sec =")[1].split(",")[0]))
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


# ----------------------------------------------------------- start at login

def login_supported():
    return IS_WINDOWS or IS_MAC


def _plist_path():
    return os.path.expanduser(f"~/Library/LaunchAgents/{LOGIN_NAME}.plist")


def login_command():
    """The command started at login, as a list, or None when there is none."""
    try:
        if IS_WINDOWS:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
                return _split_windows(winreg.QueryValueEx(key, LOGIN_NAME)[0])
        if IS_MAC:
            with open(_plist_path(), "rb") as f:
                return plistlib.load(f)["ProgramArguments"]
    except (OSError, KeyError, ValueError, plistlib.InvalidFileException):
        pass
    return None


def _split_windows(line):
    # Enough for what login_enable writes: quoted or bare words, no embedded quotes.
    import re
    return [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', line)]


def _is_ours(command, script):
    return any(os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(script))
               for a in command if a.endswith(os.path.basename(script)))


def login_enabled(script):
    """True only if the login entry runs THIS script, not another install's."""
    return _is_ours(login_command() or [], script)


def login_enable(script, *args):
    """Run 'script args' at every login of this user. -> (ok, message)"""
    current = login_command()
    if current and not _is_ours(current, script):
        return False, "another install of the scanner already starts at login"
    exe = python_exe()
    try:
        if IS_WINDOWS:
            import winreg
            windowless = os.path.join(os.path.dirname(exe), "pythonw.exe")
            exe = windowless if os.path.exists(windowless) else exe
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
                winreg.SetValueEx(key, LOGIN_NAME, 0, winreg.REG_SZ,
                                  subprocess.list2cmdline([exe, script, *args]))
        else:
            os.makedirs(os.path.dirname(_plist_path()), exist_ok=True)
            with open(_plist_path(), "wb") as f:
                # AbandonProcessGroup: launchd must leave the scanner running
                # when the short start command itself finishes.
                plistlib.dump({"Label": LOGIN_NAME, "ProgramArguments": [exe, script, *args],
                               "RunAtLoad": True, "AbandonProcessGroup": True}, f)
    except OSError as e:
        return False, str(e)
    return True, ""


def login_disable(script):
    if not login_enabled(script):
        return
    if IS_WINDOWS:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, LOGIN_NAME)
    else:
        os.remove(_plist_path())
