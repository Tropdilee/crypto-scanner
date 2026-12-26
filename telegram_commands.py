"""
Control the scanner from Telegram.

    /status        is it working, and with which settings
    /off           pause alerts;  /off 10  pauses them for 10 minutes
    /on            alerts on again
    /set 15        alert at a rise of 15%;  /set -10  at a fall of 10%
    /alerts both   alert on rises, falls or both
    /follow BTC    alert sooner, and include it in the daily overview; /unfollow BTC
    /ignore BTC    no more alerts for it; /unignore BTC
    /lists         both lists
    /results       what prices did after earlier alerts

Alerts carry Follow and Ignore buttons that do the same.

Only messages from the configured chat are obeyed; anything else is ignored
without an answer. In a group chat that means every member can use them.

/off pauses the alerts, not the scanner: a stopped scanner could not hear /on.
Prices keep coming in meanwhile, so after /on there is no hour of waiting.

Telegram allows one listener per bot. Two scanners, or another program, on the
same bot get in each other's way; give each its own bot or turn telegram_commands
off in one of them.
"""
import math
import re
import threading
import time

import requests

from trend import clean_coins

# command -> (which list, add to it or take off it)
LIST_VERBS = {"follow": ("follow", True), "unfollow": ("follow", False),
              "ignore": ("ignore", True), "unignore": ("ignore", False)}

DIRECTIONS = {"rises": "rises", "rise": "rises", "up": "rises",
              "falls": "falls", "fall": "falls", "down": "falls", "both": "both"}

POLL_SECONDS = 25
# Commands sent while the scanner was off are not carried out long afterwards.
MAX_AGE_SECONDS = 300
MAX_PAUSE_MINUTES = 7 * 24 * 60

HELP = ("/status - is it working, and with which settings\n"
        "/off - pause alerts (/off 10 = for 10 minutes)\n"
        "/on - alerts on again\n"
        "/set 15 - alert at a rise of 15% (/set -10 = at a fall of 10%)\n"
        "/alerts both - alert on rises, falls or both\n"
        "/follow BTC, /unfollow BTC - alert sooner, and a daily overview\n"
        "/ignore BTC, /unignore BTC - no alerts for this coin\n"
        "/lists - the coins you follow and ignore\n"
        "/results - what prices did after earlier alerts")


def hide_token(text):
    """Network errors quote the whole address, and Telegram's contains the bot token."""
    return re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<hidden>", str(text))


def _number(text):
    """'15', '7.5', '7,5' or '15%' -> float, else None."""
    try:
        value = float(text.rstrip("%").replace(",", "."))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


class CommandListener(threading.Thread):
    """Waits for messages on its own thread, so it can never hold up the price feed."""

    def __init__(self, scanner, token, chat_id):
        super().__init__(name="telegram-commands", daemon=True)
        self.scanner, self.logger = scanner, scanner.logger
        self.chat_id = str(chat_id)
        self.api = f"https://api.telegram.org/bot{token}"
        self.session = requests.Session()
        self.offset = None
        self.problem = None

    # ---------- network ----------

    def run(self):
        delay = 5
        while not self.scanner.stop_event.is_set():
            try:
                wait = self.poll()
            except Exception as e:
                self._report(f"no connection: {hide_token(e)}")
                wait, delay = delay, min(delay * 2, 60)
            else:
                delay = 5
            if self.scanner.pause_expired():
                self.reply("Alerts are on again: the pause is over.")
            if wait is None or self.scanner.stop_event.wait(wait):
                return

    def _report(self, problem):
        # Once per problem; an outage must not fill the log.
        if problem != self.problem:
            self.logger.warning(f"Telegram commands: {problem}")
        self.problem = problem

    def poll(self):
        """One round of waiting for messages. -> seconds to wait after it, None to give up."""
        params = {"timeout": self.poll_seconds(), "allowed_updates": '["message","callback_query"]'}
        if self.offset is not None:
            params["offset"] = self.offset
        r = self.session.get(f"{self.api}/getUpdates", params=params, timeout=POLL_SECONDS + 10)
        if r.status_code in (401, 404):
            self.logger.error("Telegram commands are off: Telegram rejects the bot token")
            return None
        if r.status_code == 409:
            self._report("another program is listening on this bot (a second scanner?). "
                         "Give each its own bot, or turn telegram_commands off in one of them")
            return 300
        if r.status_code != 200:
            self._report(f"Telegram answered HTTP {r.status_code}")
            return 30
        if self.problem:
            self.logger.info("Telegram commands work again")
            self.problem = None
        for update in r.json().get("result", []):
            self.offset = update["update_id"] + 1
            try:
                if "callback_query" in update:
                    self.handle_button(update["callback_query"])
                else:
                    self.handle(update.get("message") or {})
            except Exception as e:
                self.logger.error(f"Telegram command failed: {hide_token(e)}")
        return 0

    def poll_seconds(self):
        # Come back in time to say that a pause is over.
        left = self.scanner.pause_left()
        return POLL_SECONDS if left is None else max(1, min(POLL_SECONDS, math.ceil(left)))

    def reply(self, text):
        tag = f"[{self.scanner.alert_label}] " if self.scanner.alert_label else ""
        try:
            r = self.session.post(f"{self.api}/sendMessage", timeout=15,
                                  json={"chat_id": self.chat_id, "text": tag + text})
            if r.status_code != 200:
                self.logger.warning(f"Telegram reply refused: HTTP {r.status_code}")
        except requests.RequestException as e:
            self.logger.warning(f"Telegram reply failed: {hide_token(e)}")

    # ---------- commands ----------

    def handle(self, message):
        if str((message.get("chat") or {}).get("id")) != self.chat_id:
            return
        words = (message.get("text") or "").split()
        if not words or not words[0].startswith("/"):
            return
        if time.time() - message.get("date", 0) > MAX_AGE_SECONDS:
            self.logger.info("Ignored an old Telegram command from while the scanner was off")
            return
        command, args = words[0].split("@")[0].lower(), words[1:]
        action = {"/status": self.do_status, "/on": self.do_on,
                  "/off": self.do_off, "/set": self.do_set, "/lists": self.do_lists,
                  "/alerts": self.do_alerts,
                  "/results": lambda args: self.scanner.results_text(),
                  **{f"/{verb}": (lambda a, v=verb: self.do_list(v, a)) for verb in LIST_VERBS}}.get(command)
        self.logger.info(f"Telegram command: {command if action else 'unknown or help'}")
        self.reply(action(args) if action else HELP)

    def handle_button(self, query):
        """A press on Follow or Ignore under an alert."""
        if str(((query.get("message") or {}).get("chat") or {}).get("id")) != self.chat_id:
            return
        verb, _, coin = (query.get("data") or "").partition(" ")
        if verb not in LIST_VERBS or not coin:
            return
        self.logger.info(f"Telegram button: {verb}")
        text = self.do_list(verb, [coin])
        try:
            # Ends the waiting animation on the button.
            self.session.post(f"{self.api}/answerCallbackQuery", timeout=15,
                              json={"callback_query_id": query.get("id")})
        except requests.RequestException as e:
            self.logger.warning(f"Telegram button: {hide_token(e)}")
        self.reply(text)

    def do_lists(self, args):
        config = self.scanner.config
        return (f"Following: {', '.join(config['follow']) or 'none'}\n"
                f"Ignoring: {', '.join(config['ignore']) or 'none'}")

    def do_list(self, verb, args):
        name, adding = LIST_VERBS[verb]
        config = self.scanner.config
        coins, bad = clean_coins(args, config["quote_asset"])
        if not coins and not bad:
            return f"{self.do_lists(args)}\nFor example: /{verb} BTC"
        known = self.scanner.coins()
        if adding:
            bad += [c for c in coins if known and c not in known]
            if bad:
                return (f"Not changed: {', '.join(bad)} is not traded in {config['quote_asset']} "
                        f"on {self.scanner.exchange.name.capitalize()}.")
        else:
            coins = [c for c in coins if c in config[name]]
            if not coins:
                return f"Not on the {name} list.\n{self.do_lists(args)}"
        try:
            self.scanner.edit_list(name, add=coins if adding else (), remove=() if adding else coins)
        except (OSError, ValueError) as e:
            return f"Not changed: {e}"
        names = ", ".join(coins)
        if not adding:
            return f"{names}: off the {name} list, normal alerts again."
        if name == "ignore":
            return f"{names}: no more alerts. Undo with /unignore {coins[0]}"
        at = config["follow_summary_time"]
        return (f"{names}: alerts from {self.scanner.follow_text()}"
                + (f", and in the daily overview at {at}" if at != "off" else "")
                + f". Undo with /unfollow {coins[0]}")

    def do_status(self, args):
        return self.scanner.status_text()

    def do_on(self, args):
        was_paused = self.scanner.is_paused()
        self.scanner.resume()
        return "Alerts are on." if was_paused else "Alerts were already on."

    def do_off(self, args):
        minutes = None
        if args:
            minutes = _number(args[0])
            if minutes is None or not 1 <= minutes <= MAX_PAUSE_MINUTES:
                return "Not changed. Use /off, or /off 10 for 10 minutes (at most 7 days)."
        self.scanner.pause(minutes)
        return f"{self.scanner.pause_text()} Send /on to turn them on again."

    def do_set(self, args):
        config = self.scanner.config
        now = self.scanner.rule_text()
        value = _number(args[0]) if len(args) == 1 else None
        if value is None:
            return f"Alerts now start at {now}. Change it with, for example, /set 15 or, for falls, /set -10"
        problem = self.scanner.set_threshold(value)
        if problem:
            return f"Not changed, still {now}: {problem}"
        return f"Alerts now start at {self.scanner.rule_text()} within {config['window_minutes']} min (was {now})."

    def do_alerts(self, args):
        choice = DIRECTIONS.get(args[0].lower()) if len(args) == 1 else None
        if not choice:
            return (f"You get alerts at {self.scanner.rule_text()}. "
                    "Change it with /alerts rises, /alerts falls or /alerts both")
        problem = self.scanner.change_settings({"alert_on": choice})
        if problem:
            return f"Not changed: {problem}"
        return f"Alerts now start at {self.scanner.rule_text()} within {self.scanner.config['window_minutes']} min."
