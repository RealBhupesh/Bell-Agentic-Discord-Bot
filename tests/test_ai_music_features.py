import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from features import digests, imagemod, knowledge, music_extras  # noqa: E402


# -- knowledge -------------------------------------------------------------
def test_chunk_text_splits_long_text():
    text = ("This is a sentence about the rules. " * 80).strip()
    chunks = knowledge.chunk_text(text, size=200)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)
    assert knowledge.chunk_text("") == []
    assert knowledge.chunk_text("short") == ["short"]


def test_chunk_text_hard_splits_giant_word():
    chunks = knowledge.chunk_text("x" * 1000, size=300)
    assert all(len(c) <= 300 for c in chunks)
    assert "".join(chunks) == "x" * 1000


def test_rank_entries_prefers_relevant_entry():
    entries = [
        {"id": 1, "title": "Server rules", "content": "No spamming. No NSFW content. Be respectful."},
        {"id": 2, "title": "Minecraft server", "content": "The Minecraft server IP is play.example.net on version 1.21."},
        {"id": 3, "title": "Roles", "content": "Get roles in the roles channel using buttons."},
    ]
    ranked = knowledge.rank_entries("what is the minecraft server ip?", entries, k=2)
    assert ranked and ranked[0][1]["id"] == 2
    assert ranked[0][0] > 0
    assert knowledge.rank_entries("???", entries) == []
    assert knowledge.rank_entries("completely unrelated zebra", entries) == []


def test_looks_like_question():
    assert knowledge.looks_like_question("how do I get the artist role")
    assert knowledge.looks_like_question("anyone know the server ip?")
    assert not knowledge.looks_like_question("lol")
    assert not knowledge.looks_like_question("I love this server so much")
    assert not knowledge.looks_like_question("https://example.com/?a=1")


def test_build_prompt_numbers_sources():
    msgs = knowledge.build_prompt("q?", [{"id": 1, "title": "A", "text": "aaa"}, {"id": 2, "title": "B", "text": "bbb"}])
    assert msgs[0]["role"] == "system"
    assert "[1] A" in msgs[1]["content"] and "[2] B" in msgs[1]["content"]


# -- digests ---------------------------------------------------------------
def test_parse_every():
    assert digests.parse_every("12h") == 12
    assert digests.parse_every("1d") == 24
    assert digests.parse_every("1w") == 168
    assert digests.parse_every("10m") is None  # under an hour
    assert digests.parse_every("60d") is None
    assert digests.parse_every("nope") is None


def test_is_due_and_window():
    assert digests.is_due(0, 24, 100000)
    assert not digests.is_due(1000, 24, 1000 + 3600)
    assert digests.catchup_window(168) == 72
    assert digests.catchup_window(12) == 12


# -- imagemod --------------------------------------------------------------
def test_parse_verdict_json_and_fences():
    v = imagemod.parse_verdict('```json\n{"verdict": "NSFW", "confidence": 0.92, "reason": "nudity"}\n```')
    assert v == {"verdict": "nsfw", "confidence": 0.92, "reason": "nudity"}
    v = imagemod.parse_verdict('Sure! {"verdict":"gore","confidence":85,"reason":"blood"} hope that helps')
    assert v["verdict"] == "gore" and abs(v["confidence"] - 0.85) < 1e-9


def test_parse_verdict_fallbacks():
    assert imagemod.parse_verdict("")["verdict"] == "unsure"
    assert imagemod.parse_verdict('{"verdict":"weird","confidence":"x"}') == {
        "verdict": "unsure", "confidence": 0.0, "reason": ""}
    assert imagemod.parse_verdict("This image is safe.")["verdict"] == "safe"


def test_should_act():
    assert imagemod.should_act({"verdict": "nsfw", "confidence": 0.8}, 0.7)
    assert not imagemod.should_act({"verdict": "nsfw", "confidence": 0.6}, 0.7)
    assert not imagemod.should_act({"verdict": "safe", "confidence": 1.0}, 0.7)


# -- music -----------------------------------------------------------------
def test_clean_track_title():
    assert music_extras.clean_track_title("Rick Astley - Never Gonna Give You Up (Official Video)") == (
        "Rick Astley - Never Gonna Give You Up")
    assert music_extras.clean_track_title("Song Name [Lyrics] ft. Someone") == "Song Name"
    assert music_extras.clean_track_title("Artist - Track (feat. Other) [Official Audio]") == "Artist - Track"
    assert music_extras.clean_track_title("Track | Some Channel") == "Track"


def test_next_loop_mode_cycles():
    assert music_extras.next_loop_mode(None) == "track"
    assert music_extras.next_loop_mode("track") == "queue"
    assert music_extras.next_loop_mode("queue") == "off"


def test_parse_volume():
    assert music_extras.parse_volume("50") == 0.5
    assert music_extras.parse_volume("150%") == 1.5
    assert music_extras.parse_volume(250) is None
    assert music_extras.parse_volume("loud") is None


def test_paginate_limits_pages():
    text = "\n".join(f"line {i} " + "la " * 30 for i in range(400))
    pages = music_extras.paginate(text, size=1000, max_pages=3)
    assert len(pages) == 3
    assert all(len(p) <= 1000 for p in pages)
    assert pages[-1].endswith("(lyrics truncated)")
    assert music_extras.paginate("short lyric") == ["short lyric"]
    assert music_extras.paginate("") == []


def test_serialize_tracks():
    class T:
        def __init__(self, title, url):
            self.title, self.webpage_url = title, url

    out = music_extras.serialize_tracks([T("a", "u1"), T("b", ""), T("", "u3")])
    assert out == [{"title": "a", "url": "u1"}, {"title": "u3", "url": "u3"}]
