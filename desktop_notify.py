"""
Desktop notifications for Ubuntu, Windows and macOS.

Runs on its own thread (see Notifier in scanner_core), because plyer,
notify-send and the sound players all block. In v2 those calls sat inside the
WebSocket callback, which is what killed the connection to Binance.
"""
import os
import shutil
import subprocess
import sys

from scanner_core import Notifier

IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = not IS_WINDOWS and not IS_MAC

# Only Windows needs plyer. Linux uses notify-send and macOS osascript, both part of
# the system; plyer would need extra packages there.
_plyer_notification = None
if IS_WINDOWS:
    try:
        from plyer import notification as _plyer_notification
    except Exception:
        _plyer_notification = None

if IS_WINDOWS:
    try:
        import winsound
    except Exception:
        winsound = None
else:
    winsound = None

_OGG_SOUNDS = (
    "/usr/share/sounds/freedesktop/stereo/message-new-instant.oga",
    "/usr/share/sounds/freedesktop/stereo/complete.oga",
    "/usr/share/sounds/freedesktop/stereo/bell.oga",
)
# The texts are passed as arguments, so quotes in them cannot break the script.
MAC_POPUP = ("on run argv\n"
             "display notification (item 2 of argv) with title (item 1 of argv)\n"
             "end run")
_WAV_SOUNDS = (
    "/usr/share/sounds/alsa/Front_Center.wav",
    "/usr/share/sounds/sound-icons/prompt.wav",
)


def _pick_linux_sound():
    """
    Returns the command to play a notification sound, or None.

    Each player wants its own arguments: canberra-gtk-play needs -f (without it
    it plays nothing and only prints "No event id or file specified"), paplay
    takes a bare path, and aplay only handles WAV.
    """
    if shutil.which("paplay"):
        for path in _OGG_SOUNDS:
            if os.path.exists(path):
                return ["paplay", path]
    if shutil.which("canberra-gtk-play"):
        for path in _OGG_SOUNDS:
            if os.path.exists(path):
                return ["canberra-gtk-play", "-f", path]
        return ["canberra-gtk-play", "-i", "message-new-instant"]
    if shutil.which("aplay"):
        for path in _WAV_SOUNDS:
            if os.path.exists(path):
                return ["aplay", "-q", path]
    return None


class DesktopNotifier(Notifier):
    """Shows popups and plays a sound. Never fails hard: a notification is not a core function."""

    name = "desktop"

    def __init__(self, config, logger):
        super().__init__(config, logger)
        self.batch_seconds = 2.0
        self.popup_enabled = bool(config["enable_popup"])
        self.sound_enabled = bool(config["enable_sound"])
        self.enabled = self.popup_enabled or self.sound_enabled
        self.max_popups = config["max_popups_per_batch"]

        self.notify_send = shutil.which("notify-send") if IS_LINUX else None
        self.sound_cmd = _pick_linux_sound() if IS_LINUX else None

        if self.popup_enabled and IS_LINUX and not self.notify_send:
            logger.warning("notify-send is missing; install it with: sudo apt install libnotify-bin")
        if self.sound_enabled and IS_LINUX and not self.sound_cmd:
            logger.warning("No sound player found; install one with: sudo apt install pulseaudio-utils")

    # ---------- individual actions ----------

    def popup(self, title, body):
        if not self.popup_enabled:
            return
        try:
            if self.notify_send:
                subprocess.run([self.notify_send, "-a", "Crypto Scanner", title, body],
                               timeout=10, check=False)
                return
            if IS_MAC:
                r = subprocess.run(["osascript", "-e", MAC_POPUP, title, body],
                                   capture_output=True, text=True, timeout=10, check=False)
                if r.returncode != 0:
                    self.logger.warning(f"Popup failed: {r.stderr.strip()}")
                return
            if _plyer_notification is not None:
                # Windows refuses longer texts: 64 and 256 characters including the end mark.
                _plyer_notification.notify(title=title[:63], message=body[:255],
                                           app_name="Crypto Scanner", timeout=10)
        except Exception as e:
            self.logger.warning(f"Popup failed: {e}")

    def beep(self):
        if not self.sound_enabled:
            return
        try:
            if winsound is not None:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
                return
            if IS_MAC:
                subprocess.run(["afplay", "/System/Library/Sounds/Glass.aiff"], timeout=5, check=False)
                return
            if self.sound_cmd:
                subprocess.run(self.sound_cmd, timeout=5, check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception as e:
            self.logger.warning(f"Sound failed: {e}")

    def test(self):
        """One-off check at startup, so you know straight away whether notifications arrive."""
        self.popup("Crypto Scanner started", "If you can see this, popups work.")
        self.beep()

    # ---------- batch handling ----------

    def deliver(self, batch):
        self.beep()
        if not self.popup_enabled:
            return
        if len(batch) <= self.max_popups:
            for alert in batch:
                self.popup(alert["title"], alert["body"])
            return
        # During a wave of pumps, show one summary instead of stacking thirty popups.
        top = sorted(batch, key=lambda a: abs(a["change_percent"]), reverse=True)[:self.max_popups]
        summary = ", ".join(f"{a['symbol']} {a['change_percent']:+.1f}%" for a in top)
        self.popup(f"{len(batch)} alerts", f"{summary} ... and {len(batch) - len(top)} more")
