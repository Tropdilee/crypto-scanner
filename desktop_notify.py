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

# On Linux notify-send is more reliable than plyer: plyer needs python-dbus and
# complains loudly when it is missing, so we do not even import it there.
_plyer_notification = None
if not IS_LINUX:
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
                subprocess.run(["osascript", "-e",
                                f"display notification {body!r} with title {title!r}"],
                               timeout=10, check=False)
                return
            if _plyer_notification is not None:
                _plyer_notification.notify(title=title, message=body,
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
        top = sorted(batch, key=lambda a: a["change_percent"], reverse=True)[:self.max_popups]
        summary = ", ".join(f"{a['symbol']} +{a['change_percent']:.1f}%" for a in top)
        self.popup(f"{len(batch)} alerts", f"{summary} ... and {len(batch) - len(top)} more")
