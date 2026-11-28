"""AI FAQ / knowledge base.

Admins store reference entries (rules, docs, FAQs). ``&kb ask`` retrieves the
most relevant chunks with a small BM25-style scorer and asks the AI provider
to answer only from those sources, citing them as [1], [2]...
A designated help channel can get automatic answers to questions.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from typing import Any, Iterable

import discord
from discord.ext import commands

from .common import truncate
from .services import get_services

FEATURE_NAME = "knowledge"
MAX_ENTRY_CHARS = 20000
CHUNK_CHARS = 800
DEFAULT_THRESHOLD = 1.5
AUTO_COOLDOWN_SECONDS = 30
NOT_COVERED = "I don't know — ask a moderator."

_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "to", "of", "and", "or", "in",
    "on", "for", "with", "at", "by", "it", "this", "that", "i", "you", "we", "my",
    "me", "do", "does", "did", "can", "how", "what", "why", "when", "where", "who",
    "which", "there", "here", "if", "so", "as", "from", "about", "any", "our", "your",
    "will", "would", "should", "could", "have", "has", "had", "not", "no", "yes",
}
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_QUESTION_STARTERS = (
    "how", "what", "why", "when", "where", "who", "which", "can", "could", "should",
    "is", "are", "does", "do", "did", "will", "would", "anyone", "anybody", "help",
)


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS and len(t) > 1]


def chunk_text(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split text into ~size-char chunks, preferring paragraph/sentence breaks."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    pieces = re.split(r"(?<=[.!?\n])\s+", text)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        while len(piece) > size:
            if current:
                chunks.append(current.strip())
                current = ""
            chunks.append(piece[:size].strip())
            piece = piece[size:]
        if len(current) + len(piece) + 1 > size and current:
            chunks.append(current.strip())
            current = piece
        else:
            current = f"{current} {piece}" if current else piece
    if current.strip():
        chunks.append(current.strip())
    return [c for c in chunks if c]


def rank_entries(
    question: str, entries: Iterable[dict[str, Any]], k: int = 4
) -> list[tuple[float, dict[str, Any]]]:
    """BM25-lite over entry chunks. Entries need ``title`` and ``content``.

    Returns up to ``k`` (score, chunk) pairs, best first, where chunk is
    ``{"id", "title", "text"}``. Zero-score chunks are dropped.
    """
    query = tokenize(question)
    if not query:
        return []
    docs: list[dict[str, Any]] = []
    for entry in entries:
        for piece in chunk_text(entry.get("content", "")):
            title = entry.get("title", "")
            tokens = tokenize(f"{title} {title} {piece}")  # title weighted x2
            docs.append({"id": entry.get("id"), "title": title, "text": piece, "tokens": tokens})
    if not docs:
        return []
    n = len(docs)
    avg_len = sum(len(d["tokens"]) for d in docs) / n or 1.0
    df: Counter[str] = Counter()
    for d in docs:
        df.update(set(d["tokens"]))
    k1, b = 1.4, 0.75
    scored: list[tuple[float, dict[str, Any]]] = []
    for d in docs:
        tf = Counter(d["tokens"])
        length = len(d["tokens"]) or 1
        score = 0.0
        for term in set(query):
            if term not in tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            freq = tf[term]
            score += idf * (freq * (k1 + 1)) / (freq + k1 * (1 - b + b * length / avg_len))
        if score > 0:
            scored.append((score, {"id": d["id"], "title": d["title"], "text": d["text"]}))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[:k]


def looks_like_question(text: str) -> bool:
    text = (text or "").strip().lower()
    if len(text) < 8 or len(text) > 1500:
        return False
    if text.startswith(("http://", "https://")):
        return False
    if "?" in text:
        return True
    first = text.split(maxsplit=1)[0] if text.split() else ""
    return first in _QUESTION_STARTERS and len(text.split()) >= 4


def build_prompt(question: str, chunks: list[dict[str, Any]]) -> list[dict[str, str]]:
    source_lines = []
    for i, chunk in enumerate(chunks, start=1):
        source_lines.append(f"[{i}] {chunk['title']}\n{chunk['text']}")
    system = (
        "You are a Discord server's help assistant. Answer ONLY using the numbered sources "
        "provided. Cite sources inline like [1] or [2] matching their numbers. Keep answers "
        "concise (under 180 words). If the sources do not cover the question, reply exactly: "
        f"\"{NOT_COVERED}\""
    )
    user = "Sources:\n\n" + "\n\n".join(source_lines) + f"\n\nQuestion: {question}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


class KnowledgeCog(commands.Cog, name="Knowledge"):
    FEATURE_NAME = FEATURE_NAME

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._cooldowns: dict[tuple[int, int], float] = {}

    @property
    def svc(self):
        return get_services(self.bot)

    def config_summary(self, guild: discord.Guild) -> str:
        db = self.svc.db
        count = db.fetchone("SELECT COUNT(*) AS c FROM knowledge WHERE guild_id=?", (guild.id,))["c"]
        channel_id = db.get_setting(guild.id, "knowledge.help_channel")
        threshold = db.get_setting(guild.id, "knowledge.threshold", DEFAULT_THRESHOLD)
        help_text = f"<#{channel_id}>" if channel_id else "off"
        return f"{count} entries · help channel: {help_text} · auto-answer threshold: {threshold}"

    def _entries(self, guild_id: int) -> list[dict[str, Any]]:
        rows = self.svc.db.fetchall(
            "SELECT id, title, content FROM knowledge WHERE guild_id=? ORDER BY id", (guild_id,)
        )
        return [dict(r) for r in rows]

    async def answer(self, guild_id: int, question: str, min_score: float = 0.0) -> discord.Embed | None:
        ranked = rank_entries(question, self._entries(guild_id), k=4)
        if not ranked or ranked[0][0] < min_score:
            return None
        chunks = [chunk for _, chunk in ranked]
        try:
            reply = await self.svc.ai_complete(
                build_prompt(question, chunks),
                max_tokens=380,
                temperature=0.2,
                policy_key="knowledge",
            )
        except Exception as error:  # AI must never crash the caller
            print(f"[KNOWLEDGE AI ERROR] {error}")
            return None
        reply = (reply or "").strip()
        if not reply:
            return None
        if min_score > 0 and NOT_COVERED.lower()[:14] in reply.lower():
            return None  # auto mode: stay quiet when not covered
        embed = discord.Embed(description=truncate(reply, 3900), color=discord.Color.blurple())
        embed.set_author(name="Knowledge base")
        sources = []
        for i, chunk in enumerate(chunks, start=1):
            sources.append(f"[{i}] {truncate(chunk['title'], 60)} (#{chunk['id']})")
        embed.add_field(name="Sources", value=truncate("\n".join(sources), 1000), inline=False)
        return embed

    # -- commands ----------------------------------------------------------
    @commands.hybrid_group(name="kb", invoke_without_command=True, fallback="help")
    @commands.guild_only()
    async def kb(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            "**Knowledge base**\n"
            f"`{p}kb ask <question>` — answer from the server's docs\n"
            f"`{p}kb add <title> | <content>` (or attach a .txt/.md) · `{p}kb list` · "
            f"`{p}kb show <id>` · `{p}kb remove <id>` · `{p}kb threshold <score>`\n"
            f"`{p}helpchannel #channel|off` — auto-answer questions in a channel"
        )

    @kb.command(name="add")
    @commands.has_permissions(manage_guild=True)
    async def kb_add(self, ctx: commands.Context, *, text: str = "") -> None:
        title, _, content = text.partition("|")
        title, content = title.strip(), content.strip()
        attachments = getattr(ctx.message, "attachments", []) if ctx.message else []
        for attachment in attachments:
            name = attachment.filename.lower()
            if name.endswith((".txt", ".md")) and attachment.size <= 200_000:
                raw = await attachment.read()
                content = raw.decode("utf-8", errors="replace")
                if not title:
                    title = attachment.filename.rsplit(".", 1)[0]
                break
        if not title or not content:
            await ctx.send(f"Usage: `{self.svc.prefix}kb add <title> | <content>` or attach a .txt/.md file.")
            return
        if len(content) > MAX_ENTRY_CHARS:
            await ctx.send(f"Entry is too long ({len(content)} chars, max {MAX_ENTRY_CHARS}).")
            return
        entry_id = self.svc.db.execute(
            "INSERT INTO knowledge (guild_id, title, content, author_id, created_at) VALUES (?,?,?,?,?)",
            (ctx.guild.id, truncate(title, 100), content, ctx.author.id, time.time()),
        )
        await ctx.send(f"Saved knowledge entry **#{entry_id}** — {truncate(title, 100)} ({len(content)} chars).")

    @kb.command(name="list")
    async def kb_list(self, ctx: commands.Context) -> None:
        entries = self._entries(ctx.guild.id)
        if not entries:
            await ctx.send("The knowledge base is empty.")
            return
        lines = [f"`#{e['id']}` {truncate(e['title'], 70)} — {len(e['content'])} chars" for e in entries[:40]]
        if len(entries) > 40:
            lines.append(f"...and {len(entries) - 40} more.")
        await ctx.send(embed=discord.Embed(title="Knowledge base", description="\n".join(lines)))

    @kb.command(name="show")
    async def kb_show(self, ctx: commands.Context, entry_id: int) -> None:
        row = self.svc.db.fetchone(
            "SELECT * FROM knowledge WHERE guild_id=? AND id=?", (ctx.guild.id, entry_id)
        )
        if row is None:
            await ctx.send("No entry with that id.")
            return
        embed = discord.Embed(title=f"#{row['id']} {row['title']}", description=truncate(row["content"], 4000))
        await ctx.send(embed=embed)

    @kb.command(name="remove")
    @commands.has_permissions(manage_guild=True)
    async def kb_remove(self, ctx: commands.Context, entry_id: int) -> None:
        removed = self.svc.db.execute(
            "DELETE FROM knowledge WHERE guild_id=? AND id=?", (ctx.guild.id, entry_id)
        )
        await ctx.send("Entry removed." if removed else "No entry with that id.")

    @kb.command(name="threshold")
    @commands.has_permissions(manage_guild=True)
    async def kb_threshold(self, ctx: commands.Context, score: float) -> None:
        score = max(0.1, min(20.0, score))
        self.svc.db.set_setting(ctx.guild.id, "knowledge.threshold", score)
        await ctx.send(f"Help-channel auto-answers now need a retrieval score of at least **{score}**.")

    @kb.command(name="ask")
    async def kb_ask(self, ctx: commands.Context, *, question: str) -> None:
        async with ctx.typing():
            embed = await self.answer(ctx.guild.id, question)
        if embed is None:
            await ctx.send("I couldn't find anything about that in the knowledge base. " + NOT_COVERED)
            return
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="helpchannel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def helpchannel(self, ctx: commands.Context, channel: discord.TextChannel | None = None, mode: str | None = None) -> None:
        """Set the channel where Bell auto-answers questions (or `off`)."""
        if channel is None and (mode or "").lower() != "off":
            current = self.svc.db.get_setting(ctx.guild.id, "knowledge.help_channel")
            where = f"<#{current}>" if current else "off"
            await ctx.send(f"Help channel: {where}. Usage: `{self.svc.prefix}helpchannel #channel` or `{self.svc.prefix}helpchannel off`.")
            return
        if channel is None:
            self.svc.db.delete_setting(ctx.guild.id, "knowledge.help_channel")
            self.svc.db.set_setting(ctx.guild.id, "knowledge.enabled", False)
            await ctx.send("Help-channel auto-answers are **off**.")
            return
        self.svc.db.set_setting(ctx.guild.id, "knowledge.help_channel", channel.id)
        self.svc.db.set_setting(ctx.guild.id, "knowledge.enabled", True)
        await ctx.send(f"Bell will auto-answer questions in {channel.mention} using the knowledge base.")

    @helpchannel.error
    async def helpchannel_error(self, ctx: commands.Context, error: Exception) -> None:
        # Allow `&helpchannel off` (fails channel conversion)
        if isinstance(error, commands.BadArgument) and ctx.guild is not None:
            if ctx.message and ctx.message.content.strip().lower().endswith("off"):
                self.svc.db.delete_setting(ctx.guild.id, "knowledge.help_channel")
                self.svc.db.set_setting(ctx.guild.id, "knowledge.enabled", False)
                await ctx.send("Help-channel auto-answers are **off**.")
                return
        if isinstance(error, (commands.BadArgument, commands.MissingPermissions)):
            await ctx.send(str(error))
            return
        raise error

    # -- listener ----------------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        try:
            db = self.svc.db
            channel_id = db.get_setting(message.guild.id, "knowledge.help_channel")
            if not channel_id or message.channel.id != channel_id:
                return
            if message.content.startswith(self.svc.prefix) or not looks_like_question(message.content):
                return
            key = (message.guild.id, message.author.id)
            now = time.monotonic()
            if now - self._cooldowns.get(key, 0.0) < AUTO_COOLDOWN_SECONDS:
                return
            threshold = float(db.get_setting(message.guild.id, "knowledge.threshold", DEFAULT_THRESHOLD))
            embed = await self.answer(message.guild.id, message.content, min_score=threshold)
            if embed is None:
                return
            self._cooldowns[key] = now
            embed.set_footer(text="Auto-answer from the knowledge base · ask a moderator if this is wrong")
            await message.reply(embed=embed, mention_author=False)
        except Exception as error:
            print(f"[KNOWLEDGE LISTENER ERROR] {error}")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(KnowledgeCog(bot))
