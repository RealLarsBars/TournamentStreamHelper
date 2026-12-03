"""Tests for the Twitch chat commands (no network, no Qt)."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
spec = importlib.util.spec_from_file_location(
    "TSHTwitchBot", os.path.join(os.path.dirname(__file__), "..", "src", "TSHTwitchBot.py"))
tb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tb)

TRACKING = {"tournament": "https://start.gg/x", "tracking_stream": True,
            "station": {"identifier": "sfmelee", "type": "stream"}, "phase": "Bracket", "match": "Winners Final",
            "teams": [{"name": "Alice", "score": 1}, {"name": "Bob", "score": 0}]}
STUCK = dict(TRACKING, tracking_stream=False, station=None)


def msg(text, badges="", nick="viewer"):
    return tb.parse_irc(f"@badges={badges};display-name={nick};mod=0 :{nick}!{nick}@{nick}.tmi.twitch.tv "
                        f"PRIVMSG #sfmelee :{text}")


class Clock:
    t = 0.0
    def __call__(self):
        return self.t


def make(track_results=None, status=STUCK, locked=False):
    said, tracked, clock = [], [], Clock()
    results = list(track_results if track_results is not None else [{"identifier": "sfmelee", "type": "stream"}])

    def track(name):
        tracked.append(name)
        return results.pop(0) if results else None
    bot = tb.TwitchChatBot(track=track, status=lambda: status, say=said.append, channel="#SFMelee",
                           cooldown=30, locked=locked, clock=clock, sleep=lambda s: None)
    return bot, said, tracked, clock


def test_parse_privmsg():
    m = msg("!retrack now", badges="moderator/1,subscriber/12", nick="Mod")
    assert m["command"] == "PRIVMSG" and m["text"] == "!retrack now" and m["nick"] == "Mod"
    assert tb.is_mod(m["tags"]) and not tb.is_mod(msg("hi")["tags"])
    assert tb.is_mod(msg("hi", badges="broadcaster/1")["tags"])


def test_describe():
    assert tb.describe(TRACKING) == ("TSH is following the sfmelee stream queue. "
                                     "Showing Alice 1-0 Bob (Bracket Winners Final).")
    assert "NOT following" in tb.describe(STUCK) and "!retrack" in tb.describe(STUCK)
    assert "no tournament" in tb.describe({"tournament": None})


def test_retrack_anyone_and_cooldown():
    bot, said, tracked, clock = make(track_results=[{"identifier": "sfmelee", "type": "stream"}] * 3)
    bot.handle(msg("!retrack"))
    assert tracked == [None] and said[-1].startswith("Fixed!")
    clock.t = 10
    bot.handle(msg("!retrack"))
    assert tracked == [None] and "try again in 21s" in said[-1]
    bot.handle(msg("!retrack", badges="moderator/1"))  # mods skip the cooldown
    assert tracked == [None, None]
    clock.t = 45
    bot.handle(msg("!retrack"))
    assert tracked == [None, None, None]


def test_retrack_falls_back_to_channel_name():
    bot, said, tracked, _ = make(track_results=[None, {"identifier": "sfmelee", "type": "stream"}])
    bot.handle(msg("!RETRACK"))
    assert tracked == [None, "sfmelee"] and said[-1].startswith("Fixed!")


def test_retrack_nothing_to_follow():
    bot, said, tracked, _ = make(track_results=[None, None])
    bot.handle(msg("!retrack"))
    assert "couldn't find a stream" in said[-1]


def test_lock_is_mod_only():
    bot, said, tracked, _ = make()
    bot.handle(msg("!retrack off"))
    assert not bot.locked and said == []
    bot.handle(msg("!retrack off", badges="moderator/1"))
    assert bot.locked
    bot.handle(msg("!retrack"))
    assert tracked == [] and "off right now" in said[-1]
    bot.handle(msg("!retrack on", badges="broadcaster/1"))
    assert not bot.locked
    bot.handle(msg("!retrack"))
    assert tracked == [None]


def test_status_and_errors():
    bot, said, _, _ = make(status=TRACKING)
    bot.handle(msg("!tsh"))
    assert said[-1].startswith("TSH is following")
    bot.status = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    bot.handle(msg("!tsh"))
    assert "didn't work" in said[-1]
    bot.handle(msg("hello chat"))
    assert len(said) == 2


def test_parse_score():
    assert tb.parse_score(["2-1"]) == (2, 1)
    assert tb.parse_score(["2", "-", "1"]) == (2, 1)
    assert tb.parse_score(["0", "3"]) == (0, 3)
    assert tb.parse_score(["reset"]) == (0, 0)
    for bad in (["two-one"], ["2-1-0"], [], ["100-1"]):
        assert tb.parse_score(bad) is None


def make_mod_bot():
    board = {"score": [0, 0], "names": ["Alice", "Bob"]}
    said = []

    def status():
        return {"tournament": "x", "teams": [{"name": board["names"][i], "score": board["score"][i]} for i in (0, 1)]}

    def set_score(l, r):
        board["score"] = [l, r]

    def swap():
        board["score"].reverse(); board["names"].reverse()
    bot = tb.TwitchChatBot(track=lambda n: None, status=status, say=said.append, channel="sfmelee",
                           set_score=set_score, swap=swap, sleep=lambda s: None)
    return bot, board, said


def test_score_and_swap_are_mod_only():
    bot, board, said = make_mod_bot()
    bot.handle(msg("!score 2-1"))
    bot.handle(msg("!swap"))
    assert board["score"] == [0, 0] and said == []
    bot.handle(msg("!score 2-1", badges="moderator/1"))
    assert board["score"] == [2, 1] and said[-1] == "Now showing: Alice 2 - 1 Bob"
    bot.handle(msg("!swap", badges="moderator/1"))
    assert said[-1] == "Swapped. Now showing: Bob 1 - 2 Alice"
    bot.handle(msg("!score reset", badges="broadcaster/1"))
    assert board["score"] == [0, 0]
    bot.handle(msg("!score abc", badges="moderator/1"))
    assert "!score 2-1" in said[-1]
