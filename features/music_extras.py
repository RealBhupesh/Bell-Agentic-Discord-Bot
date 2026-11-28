"""Music upgrades: loop, shuffle, volume, lyrics, saved playlists, 24/7 mode,
idle auto-leave and a slash search with autocomplete.

Works on top of bot.py's player through ``bot.bell.music`` (see services.py).
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from collections import deque
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from .common import truncate
from .services import get_services

FEATURE_NAME = "music"
LOOP_MODES = ("off", "track", "queue")
MAX_PLAYLIST_TRACKS = 100
MAX_PLAYLISTS_PER_USER = 25
LYRICS_PAGE_CHARS = 4000
LYRICS_MAX_PAGES = 3
IDLE_LEAVE_MINUTES = float(os.getenv("MUSIC_IDLE_LEAVE_MINUTES", "10") or 10)
LRCLIB_URL = "https://lrclib.net/api/search"
SUGGEST_URL = "https://suggestqueries.google.com/complete/search"

_TITLE_NOISE = re.compile(
    r"[\(\[][^\)\]]*(official|video|audio|lyric|lyrics|visualizer|hd|hq|4k|mv|m/v|remaster|live|explicit|clean)"
    r"[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_FEAT = re.compile(r"\s*[\(\[]?\b(ft\.?|feat\.?|featuring)\s+[^\)\]\-|]*[\)\]]?", re.IGNORECASE)


def next_loop_mode(current: str | None) -> str:
    current = current if current in LOOP_MODES else "off"
    return LOOP_MODES[(LOOP_MODES.index(current) + 1) % len(LOOP_MODES)]


def clean_track_title(title: str) -> str:
    """Strip video noise like '(Official Video)', '[Lyrics]', 'ft. X', '| Topic'."""
    text = title or ""
    text = _TITLE_NOISE.sub("", text)
    text = _FEAT.sub("", text)
    text = re.sub(r"\s*\|.*$", "", text)  # "Song | Artist Channel"
    text = re.sub(r"\s*-\s*topic\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"[\"“”]", "", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip(" -–—")


def paginate(text: str, size: int = LYRICS_PAGE_CHARS, max_pages: int = LYRICS_MAX_PAGES) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    pages: list[str] = []
    current = ""
    for line in text.splitlines():
        if len(current) + len(line) + 1 > size:
            pages.append(current.rstrip())
            current = ""
            if len(pages) >= max_pages:
                break
        current += line[:size] + "\n"
    else:
        if current.strip():
            pages.append(current.rstrip())
    if len(pages) >= max_pages and len(text) > sum(len(p) for p in pages) + len(pages):
        pages[-1] = pages[-1][: size - 40].rstrip() + "\n\n…(lyrics truncated)"
    return pages[:max_pages]


def parse_volume(value: str | int | None) -> float | None:
    """Percent 0-200 → float 0.0-2.0."""
    try:
        pct = int(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None
    if pct < 0 or pct > 200:
        return None
    return pct / 100.0


def serialize_tracks(tracks: list[Any]) -> list[dict[str, str]]:
    out = []
    for track in tracks[:MAX_PLAYLIST_TRACKS]:
        url = getattr(track, "webpage_url", "") or ""
        title = getattr(track, "title", "") or url
        if url:
            out.append({"title": title[:200], "url": url})
    return out


class MusicExtrasCog(commands.Cog, name="MusicExtras"):
    FEATURE_NAME = FEATURE_NAME

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._empty_since: dict[int, float] = {}

    @property
    def svc(self):
        return get_services(self.bot)

    @property
    def music(self) -> dict[str, Any]:
        return self.svc.music

    def _state(self, key: str, default: Any) -> Any:
        value = self.music.get(key)
        if value is None:
            value = default
            self.music[key] = value
        return value

    def config_summary(self, guild: discord.Guild) -> str:
        loop = self._state("loop", {}).get(guild.id, "off")
        volume = int(self._state("volume", {}).get(guild.id, 1.0) * 100)
        stay = self.svc.db.get_setting(guild.id, "music.stay247", False)
        return f"loop: {loop} · volume: {volume}% · 24/7: {'on' if stay else 'off'} · idle leave: {IDLE_LEAVE_MINUTES:g}m"

    async def cog_load(self) -> None:
        self.idle_loop.start()

    async def cog_unload(self) -> None:
        self.idle_loop.cancel()

    # -- checks ------------------------------------------------------------
    async def _require_same_vc(self, ctx: commands.Context, *, need_connected: bool = True) -> discord.VoiceClient | None:
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            if need_connected:
                await ctx.send("I am not in a voice channel.")
            return None
        author = ctx.author
        if not (isinstance(author, discord.Member) and author.voice and author.voice.channel == vc.channel):
            await ctx.send("You must be in my voice channel to use this command.")
            return None
        return vc

    # -- loop / shuffle / volume ------------------------------------------
    @commands.hybrid_command(name="loop")
    @commands.guild_only()
    async def loop_cmd(self, ctx: commands.Context, mode: str | None = None) -> None:
        """Loop off / the current track / the whole queue."""
        if await self._require_same_vc(ctx) is None:
            return
        loops = self._state("loop", {})
        if mode is None:
            new = next_loop_mode(loops.get(ctx.guild.id))
        else:
            new = mode.lower()
            if new not in LOOP_MODES:
                await ctx.send("Loop mode must be `off`, `track` or `queue`.")
                return
        loops[ctx.guild.id] = new
        icon = {"off": "➡️", "track": "🔂", "queue": "🔁"}[new]
        await ctx.send(f"{icon} Loop mode: **{new}**")

    @commands.hybrid_command(name="shuffle")
    @commands.guild_only()
    async def shuffle_cmd(self, ctx: commands.Context) -> None:
        """Shuffle the upcoming queue."""
        if await self._require_same_vc(ctx) is None:
            return
        queue = self._state("queues", {}).get(ctx.guild.id)
        if not queue or len(queue) < 2:
            await ctx.send("Need at least two queued tracks to shuffle.")
            return
        items = list(queue)
        random.shuffle(items)
        queue.clear()
        queue.extend(items)
        await ctx.send(f"🔀 Shuffled **{len(items)}** tracks.")

    @commands.hybrid_command(name="volume", aliases=["vol"])
    @commands.guild_only()
    async def volume_cmd(self, ctx: commands.Context, percent: str | None = None) -> None:
        """Show or set volume (0-200%)."""
        volumes = self._state("volume", {})
        if percent is None:
            await ctx.send(f"🔊 Volume: **{int(volumes.get(ctx.guild.id, 1.0) * 100)}%**")
            return
        vc = await self._require_same_vc(ctx)
        if vc is None:
            return
        value = parse_volume(percent)
        if value is None:
            await ctx.send("Volume must be a number from 0 to 200.")
            return
        volumes[ctx.guild.id] = value
        if isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = value
        await ctx.send(f"🔊 Volume set to **{int(value * 100)}%**")

    # -- lyrics ------------------------------------------------------------
    async def fetch_lyrics(self, query: str) -> tuple[str, str] | None:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(LRCLIB_URL, params={"q": query}, headers={"User-Agent": "BellDiscordBot"}) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        if not isinstance(data, list):
            return None
        for item in data:
            lyrics = (item or {}).get("plainLyrics")
            if lyrics:
                name = f"{item.get('artistName', '')} — {item.get('trackName', '')}".strip(" —")
                return name or query, lyrics
        return None

    @commands.hybrid_command(name="lyrics")
    @commands.guild_only()
    async def lyrics_cmd(self, ctx: commands.Context, *, query: str | None = None) -> None:
        """Lyrics for the current song or a search."""
        if not query:
            current = self._state("now_playing", {}).get(ctx.guild.id)
            if current is None:
                await ctx.send("Nothing is playing. Use `lyrics <song name>`.")
                return
            query = clean_track_title(current.title)
        else:
            query = clean_track_title(query) or query
        async with ctx.typing():
            try:
                found = await self.fetch_lyrics(query)
            except Exception as error:
                await ctx.send(f"Lyrics lookup failed: {error}")
                return
        if not found:
            await ctx.send(f"No lyrics found for **{truncate(query, 100)}**.")
            return
        name, lyrics = found
        pages = paginate(lyrics)
        for i, page in enumerate(pages, start=1):
            embed = discord.Embed(title=truncate(f"🎤 {name}", 250), description=page, color=discord.Color.purple())
            if len(pages) > 1:
                embed.set_footer(text=f"Page {i}/{len(pages)} · lyrics from lrclib.net")
            else:
                embed.set_footer(text="Lyrics from lrclib.net")
            await ctx.send(embed=embed)

    # -- playlists ---------------------------------------------------------
    @commands.hybrid_group(name="playlist", invoke_without_command=True, fallback="mine")
    @commands.guild_only()
    async def playlist(self, ctx: commands.Context) -> None:
        await self._list_playlists(ctx)

    async def _list_playlists(self, ctx: commands.Context) -> None:
        rows = self.svc.db.fetchall(
            "SELECT name, tracks FROM music_playlists WHERE guild_id=? AND user_id=? ORDER BY name",
            (ctx.guild.id, ctx.author.id),
        )
        if not rows:
            p = self.svc.prefix
            await ctx.send(f"You have no saved playlists. Save the current queue with `{p}playlist save <name>`.")
            return
        lines = [f"**{r['name']}** — {len(json.loads(r['tracks']))} tracks" for r in rows]
        await ctx.send(embed=discord.Embed(title="Your playlists", description="\n".join(lines)))

    @playlist.command(name="save")
    async def playlist_save(self, ctx: commands.Context, *, name: str) -> None:
        name = name.strip().lower()[:40]
        current = self._state("now_playing", {}).get(ctx.guild.id)
        queue = list(self._state("queues", {}).get(ctx.guild.id, deque()))
        tracks = serialize_tracks(([current] if current else []) + queue)
        if not tracks:
            await ctx.send("Nothing is playing or queued to save.")
            return
        count = self.svc.db.fetchone(
            "SELECT COUNT(*) AS c FROM music_playlists WHERE guild_id=? AND user_id=? AND name!=?",
            (ctx.guild.id, ctx.author.id, name),
        )["c"]
        if count >= MAX_PLAYLISTS_PER_USER:
            await ctx.send(f"You can save up to {MAX_PLAYLISTS_PER_USER} playlists. Delete one first.")
            return
        self.svc.db.execute(
            "INSERT INTO music_playlists (guild_id, user_id, name, tracks) VALUES (?,?,?,?) "
            "ON CONFLICT(guild_id, user_id, name) DO UPDATE SET tracks=excluded.tracks",
            (ctx.guild.id, ctx.author.id, name, json.dumps(tracks)),
        )
        await ctx.send(f"💾 Saved playlist **{name}** ({len(tracks)} tracks).")

    @playlist.command(name="load")
    async def playlist_load(self, ctx: commands.Context, *, name: str) -> None:
        name = name.strip().lower()[:40]
        row = self.svc.db.fetchone(
            "SELECT tracks FROM music_playlists WHERE guild_id=? AND user_id=? AND name=?",
            (ctx.guild.id, ctx.author.id, name),
        )
        if row is None:
            await ctx.send("No playlist with that name.")
            return
        ensure_voice = self.music.get("ensure_voice")
        track_cls = self.music.get("track_cls")
        if ensure_voice is None or track_cls is None:
            await ctx.send("Music playback isn't available on this bot.")
            return
        vc = await ensure_voice(ctx)
        if vc is None:
            return
        text_channels = self.music.get("text_channels")
        if isinstance(text_channels, dict):
            text_channels[ctx.guild.id] = ctx.channel.id
        queue = self._state("queues", {}).setdefault(ctx.guild.id, deque())
        items = json.loads(row["tracks"])
        for item in items:
            queue.append(track_cls(title=item["title"], webpage_url=item["url"], requested_by=ctx.author.id))
        self._state("idle_since", {}).pop(ctx.guild.id, None)
        await ctx.send(f"📂 Queued **{len(items)}** tracks from playlist **{name}**.")
        play_next = self.music.get("play_next")
        if play_next is not None and not vc.is_playing() and not vc.is_paused():
            await play_next(ctx.guild)

    @playlist.command(name="list")
    async def playlist_list(self, ctx: commands.Context) -> None:
        await self._list_playlists(ctx)

    @playlist.command(name="delete")
    async def playlist_delete(self, ctx: commands.Context, *, name: str) -> None:
        removed = self.svc.db.execute(
            "DELETE FROM music_playlists WHERE guild_id=? AND user_id=? AND name=?",
            (ctx.guild.id, ctx.author.id, name.strip().lower()[:40]),
        )
        await ctx.send("Playlist deleted." if removed else "No playlist with that name.")

    # -- 24/7 --------------------------------------------------------------
    @commands.hybrid_command(name="247", aliases=["stay"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def stay_cmd(self, ctx: commands.Context, mode: str | None = None) -> None:
        """Keep Bell in voice even when idle (on/off)."""
        current = bool(self.svc.db.get_setting(ctx.guild.id, "music.stay247", False))
        if mode is None:
            new = not current
        elif mode.lower() in ("on", "true", "yes", "enable"):
            new = True
        elif mode.lower() in ("off", "false", "no", "disable"):
            new = False
        else:
            await ctx.send("Use `on` or `off`.")
            return
        self.svc.db.set_setting(ctx.guild.id, "music.stay247", new)
        await ctx.send(
            "🌙 24/7 mode **on** — I'll stay in voice when idle." if new
            else f"24/7 mode **off** — I'll leave after {IDLE_LEAVE_MINUTES:g} idle minutes."
        )

    # -- idle auto-leave ---------------------------------------------------
    @tasks.loop(seconds=60)
    async def idle_loop(self) -> None:
        now = time.monotonic()
        idle_since = self._state("idle_since", {})
        limit = IDLE_LEAVE_MINUTES * 60
        for guild in list(self.bot.guilds):
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                idle_since.pop(guild.id, None)
                self._empty_since.pop(guild.id, None)
                continue
            if self.svc.db.get_setting(guild.id, "music.stay247", False):
                continue
            queue = self._state("queues", {}).get(guild.id)
            idle = not vc.is_playing() and not vc.is_paused() and not queue
            if idle:
                idle_since.setdefault(guild.id, now)
            else:
                idle_since.pop(guild.id, None)
            listeners = [m for m in getattr(vc.channel, "members", []) if not m.bot]
            if listeners:
                self._empty_since.pop(guild.id, None)
            else:
                self._empty_since.setdefault(guild.id, now)
            idle_too_long = guild.id in idle_since and now - idle_since[guild.id] >= limit
            empty_too_long = guild.id in self._empty_since and now - self._empty_since[guild.id] >= limit
            if not (idle_too_long or empty_too_long):
                continue
            try:
                if queue:
                    queue.clear()
                self._state("now_playing", {}).pop(guild.id, None)
                await vc.disconnect(force=True)
            except Exception as error:
                print(f"[MUSIC IDLE LEAVE ERROR] {error}")
                continue
            idle_since.pop(guild.id, None)
            self._empty_since.pop(guild.id, None)
            text_channels = self.music.get("text_channels")
            channel_id = text_channels.get(guild.id) if isinstance(text_channels, dict) else None
            channel = guild.get_channel(channel_id) if channel_id else None
            if isinstance(channel, discord.TextChannel):
                why = "nobody was listening" if empty_too_long else "nothing was playing"
                try:
                    await channel.send(
                        f"👋 Left voice because {why} for {IDLE_LEAVE_MINUTES:g} minutes. "
                        f"Use `{self.svc.prefix}247 on` to keep me connected."
                    )
                except discord.HTTPException:
                    pass

    @idle_loop.before_loop
    async def _before_idle(self) -> None:
        await self.bot.wait_until_ready()

    # -- slash search with autocomplete -----------------------------------
    @app_commands.command(name="musicsearch", description="Search YouTube and play a song")
    @app_commands.guild_only()
    @app_commands.describe(query="Song name or link")
    async def musicsearch(self, interaction: discord.Interaction, query: str) -> None:
        play = self.bot.get_command("play")
        if play is None:
            await interaction.response.send_message("Music playback isn't available.", ephemeral=True)
            return
        ctx = await commands.Context.from_interaction(interaction)
        await ctx.invoke(play, source=query)

    @musicsearch.autocomplete("query")
    async def musicsearch_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = (current or "").strip()
        if len(current) < 2 or current.startswith("http"):
            return [app_commands.Choice(name=truncate(current, 100), value=current[:100])] if current else []
        try:
            timeout = aiohttp.ClientTimeout(total=2)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(SUGGEST_URL, params={"client": "firefox", "ds": "yt", "q": current}) as resp:
                    data = await resp.json(content_type=None)
            suggestions = data[1] if isinstance(data, list) and len(data) > 1 else []
        except Exception:
            suggestions = []
        values = [current] + [s for s in suggestions if isinstance(s, str) and s != current]
        return [app_commands.Choice(name=truncate(v, 100), value=v[:100]) for v in values[:10]]


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicExtrasCog(bot))
