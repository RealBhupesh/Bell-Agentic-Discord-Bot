"""Scheduled AI catch-up digests posted automatically to a channel."""

from __future__ import annotations

import time

import discord
from discord.ext import commands, tasks

from .common import format_duration, parse_duration
from .services import get_services

FEATURE_NAME = "digests"
MAX_CATCHUP_HOURS = 72
MIN_EVERY_HOURS = 1
MAX_EVERY_HOURS = 24 * 30


def parse_every(text: str) -> int | None:
    """Parse an interval like ``12h``, ``1d``, ``1w`` into whole hours (>=1)."""
    seconds = parse_duration(text)
    if seconds is None:
        return None
    hours = round(seconds / 3600)
    if hours < MIN_EVERY_HOURS or hours > MAX_EVERY_HOURS:
        return None
    return hours


def is_due(last_run: float, every_hours: int, now: float) -> bool:
    return now - (last_run or 0.0) >= every_hours * 3600


def catchup_window(every_hours: int) -> int:
    return max(1, min(int(every_hours), MAX_CATCHUP_HOURS))


class DigestsCog(commands.Cog, name="Digests"):
    FEATURE_NAME = FEATURE_NAME

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def svc(self):
        return get_services(self.bot)

    def config_summary(self, guild: discord.Guild) -> str:
        rows = self.svc.db.fetchall("SELECT * FROM digests WHERE guild_id=?", (guild.id,))
        if not rows:
            return "No scheduled digests."
        parts = [f"<#{r['channel_id']}> every {format_duration(r['every_hours'] * 3600)}" for r in rows[:5]]
        return "Digests: " + ", ".join(parts)

    async def cog_load(self) -> None:
        self.digest_loop.start()

    async def cog_unload(self) -> None:
        self.digest_loop.cancel()

    async def _post(self, row) -> None:
        guild = self.bot.get_guild(row["guild_id"])
        if guild is None:
            return
        source = guild.get_channel(row["channel_id"])
        target = guild.get_channel(row["target_channel_id"]) or source
        if not isinstance(source, discord.TextChannel) or not isinstance(target, discord.TextChannel):
            return
        if self.svc.run_catchup is None:
            await target.send("📰 Scheduled digest skipped: AI catch-up isn't available on this bot.")
            return
        await self.svc.run_catchup(target, source, catchup_window(row["every_hours"]))

    @tasks.loop(minutes=5)
    async def digest_loop(self) -> None:
        now = time.time()
        rows = self.svc.db.fetchall("SELECT * FROM digests")
        for row in rows:
            if not is_due(row["last_run"], row["every_hours"], now):
                continue
            self.svc.db.execute("UPDATE digests SET last_run=? WHERE channel_id=?", (now, row["channel_id"]))
            try:
                await self._post(row)
            except Exception as error:
                print(f"[DIGEST ERROR] channel={row['channel_id']} error={error}")

    @digest_loop.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    @commands.hybrid_group(name="digest", invoke_without_command=True, fallback="help")
    @commands.guild_only()
    async def digest(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            "**Scheduled digests** — automatic AI catch-ups\n"
            f"`{p}digest add #source <12h|1d|1w> [#target]` · `{p}digest list` · "
            f"`{p}digest remove #source` · `{p}digest now #source`"
        )

    @digest.command(name="add")
    @commands.has_permissions(manage_guild=True)
    async def digest_add(
        self,
        ctx: commands.Context,
        source: discord.TextChannel,
        every: str,
        target: discord.TextChannel | None = None,
    ) -> None:
        hours = parse_every(every)
        if hours is None:
            await ctx.send("Interval must be between `1h` and `30d`, e.g. `12h`, `1d`, `1w`.")
            return
        target = target or source
        me = ctx.guild.me
        if not source.permissions_for(me).read_message_history:
            await ctx.send(f"I can't read history in {source.mention}.")
            return
        if not target.permissions_for(me).send_messages:
            await ctx.send(f"I can't post in {target.mention}.")
            return
        self.svc.db.execute(
            "INSERT INTO digests (channel_id, guild_id, target_channel_id, every_hours, last_run) "
            "VALUES (?,?,?,?,?) ON CONFLICT(channel_id) DO UPDATE SET "
            "target_channel_id=excluded.target_channel_id, every_hours=excluded.every_hours",
            (source.id, ctx.guild.id, target.id, hours, time.time()),
        )
        self.svc.db.set_setting(ctx.guild.id, "digests.enabled", True)
        await ctx.send(
            f"📰 Digest of {source.mention} will be posted to {target.mention} every "
            f"**{format_duration(hours * 3600)}** (covering the last {catchup_window(hours)}h)."
        )

    @digest.command(name="list")
    async def digest_list(self, ctx: commands.Context) -> None:
        rows = self.svc.db.fetchall("SELECT * FROM digests WHERE guild_id=?", (ctx.guild.id,))
        if not rows:
            await ctx.send("No digests scheduled.")
            return
        now = time.time()
        lines = []
        for r in rows:
            next_in = max(0, r["every_hours"] * 3600 - (now - r["last_run"]))
            lines.append(
                f"<#{r['channel_id']}> → <#{r['target_channel_id']}> every "
                f"{format_duration(r['every_hours'] * 3600)} · next in {format_duration(next_in)}"
            )
        await ctx.send(embed=discord.Embed(title="Scheduled digests", description="\n".join(lines)))

    @digest.command(name="remove")
    @commands.has_permissions(manage_guild=True)
    async def digest_remove(self, ctx: commands.Context, source: discord.TextChannel) -> None:
        removed = self.svc.db.execute(
            "DELETE FROM digests WHERE guild_id=? AND channel_id=?", (ctx.guild.id, source.id)
        )
        remaining = self.svc.db.fetchone("SELECT COUNT(*) AS c FROM digests WHERE guild_id=?", (ctx.guild.id,))
        if not remaining["c"]:
            self.svc.db.set_setting(ctx.guild.id, "digests.enabled", False)
        await ctx.send("Digest removed." if removed else "No digest for that channel.")

    @digest.command(name="now")
    @commands.has_permissions(manage_guild=True)
    async def digest_now(self, ctx: commands.Context, source: discord.TextChannel) -> None:
        row = self.svc.db.fetchone(
            "SELECT * FROM digests WHERE guild_id=? AND channel_id=?", (ctx.guild.id, source.id)
        )
        if row is None:
            await ctx.send("No digest for that channel. Add one first.")
            return
        await ctx.send(f"Posting the digest for {source.mention} now…")
        self.svc.db.execute("UPDATE digests SET last_run=? WHERE channel_id=?", (time.time(), source.id))
        try:
            await self._post(row)
        except Exception as error:
            await ctx.send(f"Digest failed: {error}")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DigestsCog(bot))
