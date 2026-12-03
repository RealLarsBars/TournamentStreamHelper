"""Twitch chat commands that put TSH back on the start.gg stream queue.

When TSH stops following the stream queue, anyone in Twitch chat can type
!retrack to fix it, without someone at the venue touching the computer.

    !retrack       anyone (with a cooldown): follow the stream queue again
    !tsh           anyone: say what TSH is showing and whether it follows the queue
    !retrack off   mods: turn !retrack off (for nights sets are picked by hand)
    !retrack on    mods: turn it back on
    !score 2-1     mods: set the score, left side first (!score reset for 0-0)
    !swap          mods: swap the players, characters and scores between sides

Settings live under "twitch_bot" (Settings > Twitch Chat). The bot signs in
with Twitch's device code flow: TSH shows a code, you approve it on
twitch.tv/activate once, and the token refreshes itself after that.

The chat logic (TwitchChatBot) has no Qt dependency so it can be tested on its own.
"""
from __future__ import annotations

import socket
import ssl
import threading
import time
from typing import Callable, Optional

import requests
from loguru import logger

IRC_HOST = "irc.chat.twitch.tv"
IRC_PORT = 6697
SCOPES = "chat:read chat:edit"
DEVICE_URL = "https://id.twitch.tv/oauth2/device"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"


# ---------------------------------------------------------------- parsing ----
def parse_irc(line: str) -> dict:
    """Parse one IRCv3 line from Twitch into tags, prefix, command, params and trailing text."""
    tags: dict = {}
    prefix = ""
    if line.startswith("@"):
        raw, _, line = line[1:].partition(" ")
        for part in raw.split(";"):
            k, _, v = part.partition("=")
            tags[k] = v
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
    trailing = None
    if " :" in line:
        line, _, trailing = line.partition(" :")
    parts = line.split()
    return {
        "tags": tags,
        "prefix": prefix,
        "command": parts[0] if parts else "",
        "params": parts[1:],
        "text": trailing,
        "nick": prefix.split("!", 1)[0] if "!" in prefix else "",
    }


def is_mod(tags: dict) -> bool:
    badges = tags.get("badges", "") or ""
    names = {b.split("/", 1)[0] for b in badges.split(",") if b}
    return tags.get("mod") == "1" or bool(names & {"broadcaster", "moderator"})


def showing(status: dict) -> str:
    """'Alice 2 - 1 Bob' for the set on screen."""
    teams = status.get("teams") or [{}, {}]
    n1 = (teams[0].get("name") or "").strip() or "Left"
    n2 = (teams[1].get("name") or "").strip() or "Right"
    return f"{n1} {teams[0].get('score', 0)} - {teams[1].get('score', 0)} {n2}"


def parse_score(words: list) -> Optional[tuple]:
    """'2-1', '2 - 1', '2 1' or 'reset' -> (left, right), else None."""
    text = " ".join(words).lower().strip()
    if text in ("reset", "0", "clear"):
        return (0, 0)
    parts = text.replace("-", " ").replace(":", " ").split()
    if len(parts) == 2 and all(p.isdigit() and len(p) <= 2 for p in parts):
        return (int(parts[0]), int(parts[1]))
    return None


def describe(status: dict) -> str:
    """One chat line describing a TSH tracking status (see TSHScoreboardWidget.GetTrackingStatus)."""
    if not status.get("tournament"):
        return "TSH has no tournament loaded, so there's nothing to follow yet."
    teams = status.get("teams") or [{}, {}]
    n1 = (teams[0].get("name") or "").strip()
    n2 = (teams[1].get("name") or "").strip()
    if n1 or n2:
        showing = f"{n1 or '?'} {teams[0].get('score', 0)}-{teams[1].get('score', 0)} {n2 or '?'}"
        rnd = " ".join(x for x in (status.get("phase"), status.get("match")) if x)
        if rnd:
            showing += f" ({rnd})"
    else:
        showing = "no set"
    if status.get("tracking_stream"):
        st = status.get("station") or {}
        kind = "station" if st.get("type") == "station" else "stream"
        return f"TSH is following the {st.get('identifier', '')} {kind} queue. Showing {showing}.".replace("  ", " ")
    return f"TSH is NOT following the stream queue. Showing {showing}. Type !retrack to fix it."


# --------------------------------------------------------------- chat bot ----
class TwitchChatBot:
    """Command handling, separate from the network so it can be tested.

    track(stream_name_or_None) -> station dict or None, puts TSH back on a queue.
    status() -> dict from GetTrackingStatus().
    say(text) sends a chat message.
    set_score(left, right) and swap() change the scoreboard (mod-only commands).
    """

    def __init__(self, track: Callable[[Optional[str]], Optional[dict]], status: Callable[[], dict],
                 say: Callable[[str], None], channel: str, stream_name: str = "",
                 set_score: Callable[[int, int], None] = None, swap: Callable[[], None] = None,
                 cooldown: int = 30, locked: bool = False,
                 on_lock: Callable[[bool], None] = lambda locked: None,
                 settle: float = 4.0, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.track = track
        self.status = status
        self.set_score = set_score
        self.swap = swap
        self.say = say
        self.channel = channel.lower().lstrip("#")
        self.stream_name = stream_name.strip()
        self.cooldown = max(0, int(cooldown))
        self.locked = locked
        self.on_lock = on_lock
        self.settle = settle
        self.clock = clock
        self.sleep = sleep
        self.last_retrack = None

    def handle(self, msg: dict) -> None:
        if msg.get("command") != "PRIVMSG" or not msg.get("text"):
            return
        words = msg["text"].strip().split()
        if not words:
            return
        cmd = words[0].lower()
        arg = words[1].lower() if len(words) > 1 else ""
        mod = is_mod(msg.get("tags", {}))
        who = msg.get("tags", {}).get("display-name") or msg.get("nick") or "someone"

        try:
            if cmd == "!tsh":
                self.say(describe(self.status()))
            elif cmd == "!retrack" and arg in ("off", "on"):
                if not mod:
                    return
                self.locked = arg == "off"
                self.on_lock(self.locked)
                self.say("!retrack is off until a mod types !retrack on." if self.locked
                         else "!retrack is on again.")
            elif cmd == "!retrack":
                self.retrack(who, mod)
            elif cmd == "!score" and mod and self.set_score:
                score = parse_score(words[1:])
                if score is None:
                    self.say("Use !score 2-1 (left side first) or !score reset.")
                    return
                self.set_score(*score)
                logger.info(f"[Twitch] {who} set the score to {score[0]}-{score[1]}")
                self.say("Now showing: " + showing(self.status()))
            elif cmd == "!swap" and mod and self.swap:
                self.swap()
                logger.info(f"[Twitch] {who} swapped sides")
                self.say("Swapped. Now showing: " + showing(self.status()))
        except Exception as e:  # never let one command kill the bot
            logger.error(f"[Twitch] {cmd} failed: {e}")
            self.say("Sorry, that didn't work. Someone at the venue may need to check TSH.")

    def retrack(self, who: str, mod: bool) -> None:
        if self.locked and not mod:
            self.say("!retrack is off right now, the TO is picking sets by hand.")
            return
        now = self.clock()
        if not mod and self.last_retrack is not None and now - self.last_retrack < self.cooldown:
            left = int(self.cooldown - (now - self.last_retrack)) + 1
            self.say(f"Already fixed a moment ago, try again in {left}s if it's still wrong.")
            return
        self.last_retrack = now

        # The stream TSH followed last (what the TO picked), then the configured
        # start.gg stream name, then the Twitch channel name.
        station = self.track(None)
        if not station:
            station = self.track(self.stream_name or self.channel)
        if not station:
            self.say("I couldn't find a stream to follow. Someone at the venue needs to load "
                     "the stream once in TSH (Load set > stream).")
            return
        logger.info(f"[Twitch] {who} re-tracked {station.get('identifier')}")
        self.sleep(self.settle)  # give TSH a moment to load the set from start.gg
        self.say("Fixed! " + describe(self.status()))


# ------------------------------------------------------------------ OAuth ----
class TwitchAuth:
    """Device code sign-in plus token refresh. get/set persist values (SettingsManager in TSH)."""

    def __init__(self, get: Callable[[str], str], set: Callable[[str, str], None],
                 show_code: Callable[[str, str], None] = lambda uri, code: None,
                 http=requests):
        self.get = get
        self.set = set
        self.show_code = show_code
        self.http = http

    @property
    def client_id(self) -> str:
        return (self.get("client_id") or "").strip()

    def validate(self) -> Optional[str]:
        """Returns the bot's login if the stored access token works."""
        token = self.get("access_token")
        if not token:
            return None
        r = self.http.get(VALIDATE_URL, headers={"Authorization": f"OAuth {token}"}, timeout=15)
        if r.status_code != 200:
            return None
        return r.json().get("login")

    def refresh(self) -> bool:
        rt = self.get("refresh_token")
        if not rt or not self.client_id:
            return False
        r = self.http.post(TOKEN_URL, data={"client_id": self.client_id, "grant_type": "refresh_token",
                                            "refresh_token": rt}, timeout=15)
        if r.status_code != 200:
            logger.warning(f"[Twitch] token refresh failed: {r.status_code} {r.text[:200]}")
            return False
        d = r.json()
        self.set("access_token", d["access_token"])
        self.set("refresh_token", d.get("refresh_token", rt))
        return True

    def device_sign_in(self, stop: threading.Event) -> bool:
        if not self.client_id:
            return False
        r = self.http.post(DEVICE_URL, data={"client_id": self.client_id, "scopes": SCOPES}, timeout=15)
        r.raise_for_status()
        d = r.json()
        self.show_code(d["verification_uri"], d["user_code"])
        interval = int(d.get("interval", 5))
        deadline = time.monotonic() + int(d.get("expires_in", 1800))
        while not stop.is_set() and time.monotonic() < deadline:
            stop.wait(interval)
            t = self.http.post(TOKEN_URL, data={
                "client_id": self.client_id, "scopes": SCOPES, "device_code": d["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}, timeout=15)
            if t.status_code == 200:
                tok = t.json()
                self.set("access_token", tok["access_token"])
                self.set("refresh_token", tok.get("refresh_token", ""))
                return True
            msg = (t.json() or {}).get("message", "") if t.headers.get("content-type", "").startswith(
                "application/json") else ""
            if "pending" not in msg:
                logger.warning(f"[Twitch] sign-in failed: {t.status_code} {msg}")
                return False
        return False

    def login(self, stop: threading.Event) -> Optional[str]:
        """Make sure there is a working token. Returns the bot's login, or None."""
        login = self.validate()
        if login:
            return login
        if self.refresh():
            login = self.validate()
            if login:
                return login
        if self.device_sign_in(stop):
            return self.validate()
        return None


# ------------------------------------------------------------ IRC runner ----
class TwitchIRC:
    """Keeps one connection to a channel's chat and feeds lines to a TwitchChatBot."""

    def __init__(self, auth: TwitchAuth, make_bot: Callable[[Callable[[str], None]], TwitchChatBot],
                 channel: str, stop: threading.Event):
        self.auth = auth
        self.make_bot = make_bot
        self.channel = channel.lower().lstrip("#")
        self.stop = stop
        self.sock = None
        self.lock = threading.Lock()

    def send(self, line: str) -> None:
        with self.lock:
            if self.sock:
                self.sock.sendall((line + "\r\n").encode("utf-8"))

    def say(self, text: str) -> None:
        self.send(f"PRIVMSG #{self.channel} :{text[:450]}")

    def run(self) -> None:
        backoff = 2
        while not self.stop.is_set():
            try:
                login = self.auth.login(self.stop)
                if not login:
                    logger.warning("[Twitch] not signed in; check Settings > Twitch Chat")
                    self.stop.wait(60)
                    continue
                self.session(login)
                backoff = 2
            except Exception as e:
                logger.warning(f"[Twitch] connection problem: {e}")
            finally:
                self.close()
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 120)

    def session(self, login: str) -> None:
        raw = socket.create_connection((IRC_HOST, IRC_PORT), timeout=30)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=IRC_HOST)
        self.sock.settimeout(1.0)
        self.send("CAP REQ :twitch.tv/tags twitch.tv/commands")
        self.send(f"PASS oauth:{self.auth.get('access_token')}")
        self.send(f"NICK {login}")
        self.send(f"JOIN #{self.channel}")
        bot = self.make_bot(self.say)
        logger.info(f"[Twitch] connected to #{self.channel} as {login}")

        buf = b""
        last_validate = time.monotonic()
        while not self.stop.is_set():
            if time.monotonic() - last_validate > 3600:  # Twitch asks for hourly validation
                last_validate = time.monotonic()
                if not self.auth.validate() and not self.auth.refresh():
                    return
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                return
            buf += chunk
            *lines, buf = buf.split(b"\r\n")
            for raw_line in lines:
                line = raw_line.decode("utf-8", "replace")
                if line.startswith("PING"):
                    self.send("PONG" + line[4:])
                    continue
                msg = parse_irc(line)
                if msg["command"] == "NOTICE" and "authentication failed" in (msg["text"] or "").lower():
                    self.auth.refresh()
                    return
                if msg["command"] == "RECONNECT":
                    return
                if msg["command"] == "PRIVMSG":
                    # Commands can wait a few seconds, so keep reading chat meanwhile
                    threading.Thread(target=bot.handle, args=(msg,), daemon=True).start()

    def close(self) -> None:
        with self.lock:
            if self.sock:
                try:
                    self.sock.close()
                except OSError:
                    pass
                self.sock = None


# ------------------------------------------------------------- TSH glue ----
class TSHTwitchBot:
    """Starts and restarts the chat bot when its settings change. Lives inside TSH."""
    instance: "TSHTwitchBot" = None
    KEYS = ("enabled", "channel", "client_id", "stream_name", "cooldown")

    def __init__(self):
        self.stop = None
        self.thread = None
        self.config = None
        self.lock = threading.Lock()
        self.lock_flag = threading.Lock()
        self.watch = threading.Thread(target=self._watch, daemon=True, name="TwitchBotWatch")
        self.watch.start()

    @staticmethod
    def _setting(key, default=None):
        from .SettingsManager import SettingsManager
        return SettingsManager.Get(f"twitch_bot.{key}", default)

    @staticmethod
    def _set(key, value):
        from .SettingsManager import SettingsManager
        SettingsManager.Set(f"twitch_bot.{key}", value)

    def _current(self):
        return tuple(self._setting(k) for k in self.KEYS)

    def _watch(self):
        while True:
            try:
                cfg = self._current()
                if cfg != self.config:
                    self.config = cfg
                    self.restart()
            except Exception as e:
                logger.error(f"[Twitch] {e}")
            time.sleep(5)

    def restart(self):
        with self.lock:
            if self.stop:
                self.stop.set()
            self.stop = None
            enabled, channel, client_id, stream_name, cooldown = self.config
            channel = (channel or "").strip().lower().lstrip("#")
            if not enabled or not channel or not (client_id or "").strip():
                return
            stop = threading.Event()
            auth = TwitchAuth(lambda k: self._setting(k, ""), self._set, show_code=self._show_code)

            def make_bot(say):
                return TwitchChatBot(
                    track=self._track, status=self._status, say=say, channel=channel,
                    stream_name=stream_name or "", cooldown=int(cooldown or 30),
                    set_score=self._set_score, swap=self._swap,
                    locked=bool(self._setting("locked", False)),
                    on_lock=lambda v: self._set("locked", v))

            irc = TwitchIRC(auth, make_bot, channel, stop)
            self.stop = stop
            self.thread = threading.Thread(target=irc.run, daemon=True, name="TwitchBot")
            self.thread.start()

    @staticmethod
    def _scoreboard():
        from .TSHScoreboardManager import TSHScoreboardManager
        return TSHScoreboardManager.instance.GetScoreboard(1)

    def _track(self, stream):
        from .Helpers.TSHQtHelper import gui_thread_sync
        return gui_thread_sync(lambda: self._scoreboard().TrackStream(stream))()

    def _set_score(self, left, right):
        from .Helpers.TSHQtHelper import gui_thread_sync
        gui_thread_sync(lambda: self._scoreboard().SetScore(left, right))()

    def _swap(self):
        from .Helpers.TSHQtHelper import gui_thread_sync
        gui_thread_sync(lambda: self._scoreboard().SwapTeams())()

    def _status(self):
        from .Helpers.TSHQtHelper import gui_thread_sync
        return gui_thread_sync(lambda: self._scoreboard().GetTrackingStatus())()

    @staticmethod
    def _show_code(uri, code):
        from .Helpers.TSHQtHelper import gui_thread_async
        logger.info(f"[Twitch] sign in at {uri} with code {code}")

        @gui_thread_async
        def show():
            from qtpy.QtWidgets import QApplication, QMessageBox
            box = QMessageBox()
            box.setWindowTitle(QApplication.translate("settings.twitch_bot", "Connect the Twitch chat bot"))
            box.setText(QApplication.translate(
                "settings.twitch_bot",
                "Sign in on Twitch with the account the bot should chat as, then enter this code:") +
                f"\n\n{code}\n\n{uri}")
            box.setModal(False)
            box.show()
            TSHTwitchBot._box = box  # keep a reference so it stays open
        show()
