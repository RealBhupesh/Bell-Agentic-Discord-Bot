"""Anti-raid: join-spike detection with automatic lockdown, plus a manual &lockdown."""

from __future__ import annotations

import time
from collections import deque
from datetime import timedelta

import discord
from discord.ext import commands, tasks

from .common import truncate
from .services import get_services

DEFAULT_THRESHOLD = 8
DEFAULT_WINDOW = 15
DEFAULT_DURATION_MIN = 10
DEFAULT_NEW_ACCOUNT_DAYS = 7
ACTIONS = ("none", "timeout", "kick")


class JoinRateDetector:
    """Fires once when `threshold` joins land within `window` seconds."""

    def __init__(self, threshold: int = DEFAULT_THRESHOLD, window: float = DEFAULT_WINDOW) -> None:
        self.threshold = max(2, int(threshold))
        self.window = max(1.0, float(window))
        self.joins: deque[float] = deque()

    def record(self, ts: float) -> bool:
        self.joins.append(ts)
        while self.joins and ts - self.joins[0] > self.window:
            self.joins.popleft()
        if len(self.joins) >= self.threshold:
            self.joins.clear()
            return True
        return False


def plan_lockdown(channels: list[tuple[int, bool | None, bool | None]]) -> list[list]:
    """channels: (id, current @everyone send_messages, current send_messages_in_threads).

    Returns [[id, prev_send, prev_threads], ...] for channels we should lock —
    skipping ones already explicitly denied, so `end` restores only our changes.
    """
    return [[cid, send, threads] for cid, send, threads in channels if send is not False]


def should_punish(action: str, raid_active: bool, account_age_days: float, new_account_days: int) -> bool:
    return raid_active and action in ("timeout", "kick") and account_age_days < new_account_days


class AntiRaidCog(commands.Cog, name="AntiRaid"):
    FEATURE_NAME = "Anti-raid"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.svc = get_services(bot)
        self.db = self.svc.db
        self.detectors: dict[int, JoinRateDetector] = {}

    async def cog_load(self) -> None:
        self.expiry_loop.start()

    async def cog_unload(self) -> None:
        self.expiry_loop.cancel()

    def config_summary(self, guild: discord.Guild) -> str:
        g = guild.id
        lines = []
        if self.db.get_setting(g, "antiraid.enabled", False):
            t = self.db.get_setting(g, "antiraid.threshold", DEFAULT_THRESHOLD)
            w = self.db.get_setting(g, "antiraid.window", DEFAULT_WINDOW)
            a = self.db.get_setting(g, "antiraid.action", "none")
            lines.append(f"On: {t} joins / {w}s · action `{a}`")
        else:
            lines.append("Off — `&antiraid on` to enable")
        if self.db.get_setting(g, "antiraid.raid"):
            lines.append("🚨 Raid mode ACTIVE")
        if self.db.get_setting(g, "antiraid.lockdown"):
            lines.append("🔒 Server lockdown active")
        return "\n".join(lines)

    def detector(self, guild_id: int) -> JoinRateDetector:
        t = int(self.db.get_setting(guild_id, "antiraid.threshold", DEFAULT_THRESHOLD))
        w = float(self.db.get_setting(guild_id, "antiraid.window", DEFAULT_WINDOW))
        det = self.detectors.get(guild_id)
        if det is None or det.threshold != max(2, t) or det.window != max(1.0, w):
            det = JoinRateDetector(t, w)
            self.detectors[guild_id] = det
        return det

    # -- raid mode ---------------------------------------------------------
    async def start_raid(self, guild: discord.Guild, *, trigger: str) -> None:
        if self.db.get_setting(guild.id, "antiraid.raid"):
            return
        minutes = int(self.db.get_setting(guild.id, "antiraid.duration", DEFAULT_DURATION_MIN))
        state: dict = {"until": time.time() + minutes * 60, "prev_mode": None, "invites_paused": False}
        if self.db.get_setting(guild.id, "verification.enabled", False):
            state["prev_mode"] = self.db.get_setting(guild.id, "verification.mode", "button")
            self.db.set_setting(guild.id, "verification.mode", "captcha")
        if not guild.invites_paused():
            try:
                await guild.edit(invites_disabled=True, reason="Anti-raid: join spike")
                state["invites_paused"] = True
            except (discord.Forbidden, discord.HTTPException):
                pass
        self.db.set_setting(guild.id, "antiraid.raid", state)
        details = (
            f"Trigger: {trigger}\nVerification → captcha: {'yes' if state['prev_mode'] else 'n/a'}\n"
            f"Invites paused: {'yes' if state['invites_paused'] else 'no'}\nEnds in {minutes} min (or `&antiraid end`)."
        )
        await self.svc.send_mod_log(guild, "🚨 Raid mode started", details=details)

    async def end_raid(self, guild: discord.Guild, *, by: discord.abc.User | None = None) -> bool:
        state = self.db.get_setting(guild.id, "antiraid.raid")
        if not state:
            return False
        self.db.delete_setting(guild.id, "antiraid.raid")
        if state.get("prev_mode"):
            self.db.set_setting(guild.id, "verification.mode", state["prev_mode"])
        if state.get("invites_paused"):
            try:
                await guild.edit(invites_disabled=False, reason="Anti-raid: raid ended")
            except (discord.Forbidden, discord.HTTPException):
                pass
        await self.svc.send_mod_log(guild, "Raid mode ended", moderator=by)
        return True

    @tasks.loop(seconds=30)
    async def expiry_loop(self) -> None:
        now = time.time()
        for guild in list(self.bot.guilds):
            state = self.db.get_setting(guild.id, "antiraid.raid")
            if state and state.get("until", 0) <= now:
                await self.end_raid(guild)

    @expiry_loop.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        guild = member.guild
        if not self.db.get_setting(guild.id, "antiraid.enabled", False):
            return
        if self.detector(guild.id).record(time.time()):
            await self.start_raid(guild, trigger=f"join spike (latest: {member})")
        raid = bool(self.db.get_setting(guild.id, "antiraid.raid"))
        action = self.db.get_setting(guild.id, "antiraid.action", "none")
        new_days = int(self.db.get_setting(guild.id, "antiraid.new_account_days", DEFAULT_NEW_ACCOUNT_DAYS))
        age_days = (discord.utils.utcnow() - member.created_at).total_seconds() / 86400
        if not should_punish(action, raid, age_days, new_days):
            return
        try:
            if action == "kick":
                await member.kick(reason="Anti-raid: new account during raid")
            else:
                await member.timeout(timedelta(hours=1), reason="Anti-raid: new account during raid")
        except (discord.Forbidden, discord.HTTPException):
            return
        await self.svc.send_mod_log(
            guild, f"Anti-raid {action}", target=member, details=f"Account age {age_days:.1f}d"
        )

    # -- commands ----------------------------------------------------------
    @commands.hybrid_group(name="antiraid", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def antiraid(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            f"**Anti-raid**\n`{p}antiraid on|off|status|end` · `{p}antiraid threshold <joins> <seconds>` · "
            f"`{p}antiraid duration <minutes>` · `{p}antiraid action <none|timeout|kick> [new_account_days]`\n"
            f"`{p}lockdown [reason]` · `{p}lockdown end`"
        )

    @antiraid.command(name="on")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_on(self, ctx: commands.Context) -> None:
        self.db.set_setting(ctx.guild.id, "antiraid.enabled", True)
        await ctx.send("Anti-raid enabled.\n" + self.config_summary(ctx.guild))

    @antiraid.command(name="off")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_off(self, ctx: commands.Context) -> None:
        self.db.set_setting(ctx.guild.id, "antiraid.enabled", False)
        await self.end_raid(ctx.guild, by=ctx.author)
        await ctx.send("Anti-raid disabled.")

    @antiraid.command(name="status")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_status(self, ctx: commands.Context) -> None:
        text = self.config_summary(ctx.guild)
        state = self.db.get_setting(ctx.guild.id, "antiraid.raid")
        if state:
            text += f"\nRaid mode ends <t:{int(state['until'])}:R>"
        await ctx.send(text)

    @antiraid.command(name="threshold")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_threshold(self, ctx: commands.Context, joins: int, seconds: int) -> None:
        joins, seconds = max(2, min(100, joins)), max(1, min(600, seconds))
        self.db.set_setting(ctx.guild.id, "antiraid.threshold", joins)
        self.db.set_setting(ctx.guild.id, "antiraid.window", seconds)
        await ctx.send(f"Raid mode triggers at **{joins}** joins within **{seconds}s**.")

    @antiraid.command(name="duration")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_duration(self, ctx: commands.Context, minutes: int) -> None:
        minutes = max(1, min(1440, minutes))
        self.db.set_setting(ctx.guild.id, "antiraid.duration", minutes)
        await ctx.send(f"Raid mode lasts **{minutes}** minute(s).")

    @antiraid.command(name="action")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_action(self, ctx: commands.Context, action: str, new_account_days: int | None = None) -> None:
        action = action.lower()
        if action not in ACTIONS:
            await ctx.send(f"Action must be one of: {', '.join(ACTIONS)}")
            return
        self.db.set_setting(ctx.guild.id, "antiraid.action", action)
        if new_account_days is not None:
            self.db.set_setting(ctx.guild.id, "antiraid.new_account_days", max(0, min(365, new_account_days)))
        days = self.db.get_setting(ctx.guild.id, "antiraid.new_account_days", DEFAULT_NEW_ACCOUNT_DAYS)
        await ctx.send(
            f"During a raid, accounts younger than **{days}** day(s) get: **{action}**."
            if action != "none" else "During a raid, new joiners are left alone."
        )

    @antiraid.command(name="end")
    @commands.has_guild_permissions(manage_guild=True)
    async def ar_end(self, ctx: commands.Context) -> None:
        ended = await self.end_raid(ctx.guild, by=ctx.author)
        await ctx.send("Raid mode ended." if ended else "Raid mode isn't active.")

    @commands.hybrid_group(name="lockdown", invoke_without_command=True, fallback="start")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True)
    async def lockdown(self, ctx: commands.Context, *, reason: str | None = None) -> None:
        guild = ctx.guild
        if self.db.get_setting(guild.id, "antiraid.lockdown"):
            await ctx.send("The server is already locked down. Use `lockdown end` to lift it.")
            return
        everyone = guild.default_role
        candidates = []
        for ch in guild.text_channels:
            ow = ch.overwrites_for(everyone)
            candidates.append((ch.id, ow.send_messages, ow.send_messages_in_threads))
        plan = plan_lockdown(candidates)
        # Save the plan first so a crash midway can still be undone.
        self.db.set_setting(guild.id, "antiraid.lockdown", plan)
        if ctx.interaction:
            await ctx.defer()
        locked, failed = 0, 0
        for cid, _prev_send, _prev_threads in plan:
            ch = guild.get_channel(cid)
            if not isinstance(ch, discord.TextChannel):
                continue
            ow = ch.overwrites_for(everyone)
            ow.send_messages = False
            ow.send_messages_in_threads = False
            try:
                await ch.set_permissions(everyone, overwrite=ow, reason=f"Lockdown by {ctx.author}")
                locked += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1
        await self.svc.send_mod_log(
            guild, "🔒 Server lockdown", moderator=ctx.author, reason=reason,
            details=f"{locked} channel(s) locked" + (f", {failed} failed" if failed else ""),
        )
        await ctx.send(
            f"🔒 Locked **{locked}** channel(s)" + (f" ({failed} failed)" if failed else "")
            + (f". Reason: {truncate(reason, 300)}" if reason else ".")
        )

    @lockdown.command(name="end")
    @commands.has_guild_permissions(manage_guild=True)
    async def lockdown_end(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        plan = self.db.get_setting(guild.id, "antiraid.lockdown")
        if not plan:
            await ctx.send("There's no active lockdown.")
            return
        if ctx.interaction:
            await ctx.defer()
        everyone = guild.default_role
        restored = 0
        for cid, prev_send, prev_threads in plan:
            ch = guild.get_channel(cid)
            if not isinstance(ch, discord.TextChannel):
                continue
            ow = ch.overwrites_for(everyone)
            ow.send_messages = prev_send
            ow.send_messages_in_threads = prev_threads
            try:
                await ch.set_permissions(
                    everyone, overwrite=None if ow.is_empty() else ow, reason=f"Lockdown lifted by {ctx.author}"
                )
                restored += 1
            except (discord.Forbidden, discord.HTTPException):
                pass
        self.db.delete_setting(guild.id, "antiraid.lockdown")
        await self.svc.send_mod_log(guild, "🔓 Lockdown lifted", moderator=ctx.author,
                                    details=f"{restored} channel(s) restored")
        await ctx.send(f"🔓 Lockdown lifted; restored **{restored}** channel(s).")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AntiRaidCog(bot))
