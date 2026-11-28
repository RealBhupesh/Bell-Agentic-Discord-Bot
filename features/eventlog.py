"""Server event log: edits, joins/leaves, nickname/role changes, voice, invites."""

from __future__ import annotations

import time

import discord
from discord.ext import commands

from .common import truncate
from .services import get_services

EVENT_TYPES = ("edits", "bulkdeletes", "joins", "leaves", "nicknames", "roles", "voice", "invites")


def find_used_invite(before: dict[str, int], after: dict[str, int]) -> str | None:
    """Return the invite code whose use count went up (or vanished at max uses)."""
    bumped = [code for code, uses in after.items() if uses > before.get(code, 0)]
    if len(bumped) == 1:
        return bumped[0]
    if bumped:
        return None  # ambiguous: several invites used between snapshots
    gone = [code for code in before if code not in after]
    return gone[0] if len(gone) == 1 else None


def enabled_events(stored: list[str] | None) -> set[str]:
    if stored is None:
        return set(EVENT_TYPES)
    return {e for e in stored if e in EVENT_TYPES}


def toggle_event(stored: list[str] | None, name: str) -> tuple[list[str], bool]:
    """Toggle one event type; returns (new list, now_enabled)."""
    current = enabled_events(stored)
    if name in current:
        current.discard(name)
        now = False
    else:
        current.add(name)
        now = True
    return sorted(current), now


class EventLogCog(commands.Cog, name="EventLog"):
    FEATURE_NAME = "Event log"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.svc = get_services(bot)
        self.db = self.svc.db
        self.invite_cache: dict[int, dict[str, tuple[int, int | None]]] = {}

    async def cog_load(self) -> None:
        if self.bot.is_ready():
            for guild in self.bot.guilds:
                await self.refresh_invites(guild)

    def config_summary(self, guild: discord.Guild) -> str:
        ch = self.db.get_setting(guild.id, "eventlog.channel")
        if not ch:
            return "Off — `&logs channel #ch` to enable"
        events = enabled_events(self.db.get_setting(guild.id, "eventlog.events"))
        return f"On → <#{ch}> · {len(events)}/{len(EVENT_TYPES)} events"

    # -- plumbing ---------------------------------------------------------
    def wants(self, guild: discord.Guild | None, event: str) -> discord.TextChannel | None:
        if guild is None:
            return None
        ch_id = self.db.get_setting(guild.id, "eventlog.channel")
        if not ch_id or event not in enabled_events(self.db.get_setting(guild.id, "eventlog.events")):
            return None
        ch = guild.get_channel(ch_id)
        return ch if isinstance(ch, discord.TextChannel) else None

    async def emit(self, channel: discord.TextChannel, embed: discord.Embed) -> None:
        embed.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def refresh_invites(self, guild: discord.Guild) -> None:
        if not guild.me or not guild.me.guild_permissions.manage_guild:
            return
        try:
            invites = await guild.invites()
        except discord.HTTPException:
            return
        self.invite_cache[guild.id] = {
            inv.code: (inv.uses or 0, inv.inviter.id if inv.inviter else None) for inv in invites
        }
        if "VANITY" not in self.invite_cache[guild.id] and "VANITY_URL" in guild.features:
            try:
                vanity = await guild.vanity_invite()
                if vanity:
                    self.invite_cache[guild.id]["VANITY"] = (vanity.uses or 0, None)
            except discord.HTTPException:
                pass

    # -- commands ---------------------------------------------------------
    @commands.hybrid_group(name="logs", invoke_without_command=True)
    @commands.guild_only()
    async def logs(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            f"**Event log**\n`{p}logs channel #ch` · `{p}logs off` · `{p}logs events` · "
            f"`{p}logs events <name>` (toggle)\nEvents: {', '.join(EVENT_TYPES)}"
        )

    @logs.command(name="channel")
    @commands.has_guild_permissions(manage_guild=True)
    async def logs_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        self.db.set_setting(ctx.guild.id, "eventlog.channel", channel.id)
        self.db.set_setting(ctx.guild.id, "eventlog.enabled", True)
        await self.refresh_invites(ctx.guild)
        await ctx.send(f"Event log → {channel.mention}.")

    @logs.command(name="off")
    @commands.has_guild_permissions(manage_guild=True)
    async def logs_off(self, ctx: commands.Context) -> None:
        self.db.delete_setting(ctx.guild.id, "eventlog.channel")
        self.db.set_setting(ctx.guild.id, "eventlog.enabled", False)
        await ctx.send("Event log disabled.")

    @logs.command(name="events")
    @commands.has_guild_permissions(manage_guild=True)
    async def logs_events(self, ctx: commands.Context, name: str | None = None) -> None:
        stored = self.db.get_setting(ctx.guild.id, "eventlog.events")
        if name is None or name.lower() == "list":
            on = enabled_events(stored)
            await ctx.send("\n".join(f"{'✅' if e in on else '❌'} `{e}`" for e in EVENT_TYPES))
            return
        name = name.lower()
        if name not in EVENT_TYPES:
            await ctx.send(f"Unknown event. Choose from: {', '.join(EVENT_TYPES)}")
            return
        new, now = toggle_event(stored, name)
        self.db.set_setting(ctx.guild.id, "eventlog.events", new)
        await ctx.send(f"`{name}` logging {'enabled' if now else 'disabled'}.")

    @commands.hybrid_command(name="invites")
    @commands.guild_only()
    async def invites(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        member = member or ctx.author
        row = self.db.fetchone(
            "SELECT COUNT(*) AS n FROM invite_joins WHERE guild_id=? AND inviter_id=?", (ctx.guild.id, member.id)
        )
        still = sum(
            1
            for r in self.db.fetchall(
                "SELECT user_id FROM invite_joins WHERE guild_id=? AND inviter_id=?", (ctx.guild.id, member.id)
            )
            if ctx.guild.get_member(r["user_id"])
        )
        joined = self.db.fetchone(
            "SELECT inviter_id, code FROM invite_joins WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id)
        )
        text = f"**{member.display_name}** has invited **{row['n']}** member(s) ({still} still here)."
        if joined and joined["inviter_id"]:
            text += f"\nThey joined via <@{joined['inviter_id']}>'s invite `{joined['code']}`."
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())

    # -- listeners --------------------------------------------------------
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            await self.refresh_invites(guild)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite) -> None:
        if invite.guild is None:
            return
        self.invite_cache.setdefault(invite.guild.id, {})[invite.code] = (
            invite.uses or 0,
            invite.inviter.id if invite.inviter else None,
        )
        ch = self.wants(invite.guild if isinstance(invite.guild, discord.Guild) else None, "invites")
        if ch:
            await self.emit(ch, discord.Embed(
                title="Invite created",
                description=f"`{invite.code}` by {invite.inviter.mention if invite.inviter else 'unknown'}"
                f" · max uses {invite.max_uses or '∞'}",
                color=discord.Color.green(),
            ))

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite) -> None:
        if invite.guild is not None:
            self.invite_cache.get(invite.guild.id, {}).pop(invite.code, None)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        before = self.invite_cache.get(guild.id, {})
        code = inviter_id = None
        if guild.me and guild.me.guild_permissions.manage_guild:
            await self.refresh_invites(guild)
            after = self.invite_cache.get(guild.id, {})
            code = find_used_invite({c: u for c, (u, _) in before.items()}, {c: u for c, (u, _) in after.items()})
            if code:
                inviter_id = (after.get(code) or before.get(code) or (0, None))[1]
                self.db.execute(
                    "INSERT OR REPLACE INTO invite_joins (guild_id, user_id, inviter_id, code, joined_at) "
                    "VALUES (?,?,?,?,?)",
                    (guild.id, member.id, inviter_id, code, time.time()),
                )
        ch = self.wants(guild, "joins")
        if ch:
            age = discord.utils.utcnow() - member.created_at
            embed = discord.Embed(
                title="Member joined",
                description=f"{member.mention} ({member}) · `{member.id}`",
                color=discord.Color.green(),
            )
            embed.add_field(name="Account age", value=f"{age.days} day(s)")
            if code:
                embed.add_field(name="Invite", value=f"`{code}`" + (f" by <@{inviter_id}>" if inviter_id else ""))
            embed.set_thumbnail(url=member.display_avatar.url)
            await self.emit(ch, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        ch = self.wants(member.guild, "leaves")
        if not ch:
            return
        roles = [r.mention for r in member.roles if not r.is_default()]
        embed = discord.Embed(
            title="Member left",
            description=f"{member.mention} ({member}) · `{member.id}`",
            color=discord.Color.red(),
        )
        if member.joined_at:
            embed.add_field(name="Joined", value=discord.utils.format_dt(member.joined_at, "R"))
        if roles:
            embed.add_field(name="Roles", value=truncate(" ".join(roles), 1000), inline=False)
        await self.emit(ch, embed)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        if not after.content and not before.content:
            return
        ch = self.wants(after.guild, "edits")
        if not ch or ch.id == after.channel.id:
            return
        embed = discord.Embed(
            title="Message edited",
            description=f"{after.author.mention} in {after.channel.mention} · [jump]({after.jump_url})",
            color=discord.Color.gold(),
        )
        embed.add_field(name="Before", value=truncate(before.content, 1000) or "(empty)", inline=False)
        embed.add_field(name="After", value=truncate(after.content, 1000) or "(empty)", inline=False)
        await self.emit(ch, embed)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        ch = self.wants(guild, "bulkdeletes")
        if ch:
            await self.emit(ch, discord.Embed(
                title="Bulk delete",
                description=f"{len(payload.message_ids)} message(s) deleted in <#{payload.channel_id}>",
                color=discord.Color.dark_red(),
            ))

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.nick != after.nick:
            ch = self.wants(after.guild, "nicknames")
            if ch:
                await self.emit(ch, discord.Embed(
                    title="Nickname changed",
                    description=f"{after.mention}: `{before.nick or before.name}` → `{after.nick or after.name}`",
                    color=discord.Color.blue(),
                ))
        if before.roles != after.roles:
            ch = self.wants(after.guild, "roles")
            if ch:
                added = [r.mention for r in after.roles if r not in before.roles]
                removed = [r.mention for r in before.roles if r not in after.roles]
                embed = discord.Embed(title="Roles updated", description=after.mention, color=discord.Color.blue())
                if added:
                    embed.add_field(name="Added", value=truncate(" ".join(added), 1000))
                if removed:
                    embed.add_field(name="Removed", value=truncate(" ".join(removed), 1000))
                await self.emit(ch, embed)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        if before.channel == after.channel:
            return
        ch = self.wants(member.guild, "voice")
        if not ch:
            return
        if before.channel is None:
            desc, color = f"{member.mention} joined 🔊 {after.channel.mention}", discord.Color.green()
        elif after.channel is None:
            desc, color = f"{member.mention} left 🔊 {before.channel.mention}", discord.Color.red()
        else:
            desc = f"{member.mention} moved {before.channel.mention} → {after.channel.mention}"
            color = discord.Color.blurple()
        await self.emit(ch, discord.Embed(title="Voice", description=desc, color=color))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventLogCog(bot))
