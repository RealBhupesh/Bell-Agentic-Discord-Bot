"""/verdict settles a debate, /recap summarises recent chat. Run only on request."""

from __future__ import annotations

import re
from dataclasses import dataclass

import bell_persona

VERDICT_LINES = 25
RECAP_LINES = 60
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"<@[!&]?(\d+)>")

VERDICT_SYSTEM = (
    "You are Bell, judge of a friends' Discord server. Read the chat excerpt and rule on the "
    "disagreement in it (or on the topic given). Say who has the better argument in 2 to 4 "
    "sentences, with one joke at most. Judge arguments and choices only, never people, and never "
    "on race, religion, gender, health, looks, family or money. If there is no real disagreement, "
    "say so briefly. No mass mentions."
)
RECAP_SYSTEM = (
    "You write a quick catch-up of a Discord chat excerpt for someone who missed it. 3 to 6 short "
    "bullet points: topics, decisions, open questions, plus one light joke at most. Use names as "
    "given. Do not quote private details such as contact info. No mass mentions."
)


@dataclass
class Line:
    name: str
    text: str


def clean(text: str) -> str:
    text = MENTION_RE.sub("@someone", text or "")
    text = URL_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def build_messages(lines: list[Line], mode: str, topic: str = "") -> list[dict[str, str]]:
    system = VERDICT_SYSTEM if mode == "verdict" else RECAP_SYSTEM
    cap = VERDICT_LINES if mode == "verdict" else RECAP_LINES
    body = "\n".join(f"{l.name}: {clean(l.text)[:240]}" for l in lines[-cap:] if clean(l.text))
    extra = f"\nTopic to rule on: {clean(topic)[:200]}" if topic and mode == "verdict" else ""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Chat excerpt, oldest first:\n{body}{extra}"},
    ]


def vet(text: str) -> str | None:
    body = (text or "").strip()
    ok, _ = bell_persona.check_reply(body)
    if not body or not ok or "@everyone" in body or "@here" in body:
        return None
    return body[:1500]
