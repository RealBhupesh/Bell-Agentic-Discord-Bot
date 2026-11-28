"""Verification gate: members press a button (or solve a captcha) to get a role.

Settings:
  verification.enabled   bool
  verification.role      role id granted on success
  verification.mode      "button" | "captcha"   (anti-raid switches this to
                         "captcha" during a raid and restores it afterwards)
  verification.min_age_days  int, 0 = off
"""

from __future__ import annotations

import random
import time

import discord
from discord.ext import commands

from .services import get_services

CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
CAPTCHA_LENGTH = 5
MAX_FAILURES = 3
COOLDOWN_SECONDS = 300
CODE_TTL_SECONDS = 300


def generate_code(rng: random.Random | None = None, length: int = CAPTCHA_LENGTH) -> str:
    rng = rng or random.SystemRandom()
    return "".join(rng.choice(CAPTCHA_ALPHABET) for _ in range(length))


def account_too_new(account_age_days: float, min_age_days: int) -> bool:
    return min_age_days > 0 and account_age_days < min_age_days


class CaptchaTracker:
    """Pending codes and failure cooldowns per (guild, user)."""

    def __init__(self, max_failures: int = MAX_FAILURES, cooldown: int = COOLDOWN_SECONDS, ttl: int = CODE_TTL_SECONDS):
        self.max_failures = max_failures
        self.cooldown = cooldown
        self.ttl = ttl
        self.codes: dict[tuple[int, int], tuple[str, float]] = {}
        self.failures: dict[tuple[int, int], int] = {}
        self.locked_until: dict[tuple[int, int], float] = {}

    def cooldown_left(self, key: tuple[int, int], now: float) -> float:
        return max(0.0, self.locked_until.get(key, 0.0) - now)

    def issue(self, key: tuple[int, int], code: str, now: float) -> None:
        self.codes[key] = (code, now + self.ttl)

    def check(self, key: tuple[int, int], answer: str, now: float) -> str:
        """Returns 'ok', 'wrong', 'locked', or 'expired'."""
        if self.cooldown_left(key, now) > 0:
            return "locked"
        pending = self.codes.get(key)
        if pending is None or pending[1] < now:
            self.codes.pop(key, None)
            return "expired"
        if answer.strip().upper() == pending[0]:
            self.codes.pop(key, None)
            self.failures.pop(key, None)
            return "ok"
        count = self.failures.get(key, 0) + 1
        self.failures[key] = count
        if count >= self.max_failures:
            self.failures.pop(key, None)
            self.codes.pop(key, None)
            self.locked_until[key] = now + self.cooldown
            return "locked"
        return "wrong"


class CaptchaModal(discord.ui.Modal, title="Verification"):
    answer = discord.ui.TextInput(label="Enter the code", min_length=CAPTCHA_LENGTH, max_length=CAPTCHA_LENGTH)

    def __init__(self, cog: "VerificationCog") -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        key = (interaction.guild_id or 0, interaction.user.id)
        result = self.cog.tracker.check(key, str(self.answer.value), time.time())
        if result == "ok":
            await self.cog.grant(interaction)
        elif result == "wrong":
            left = MAX_FAILURES - self.cog.tracker.failures.get(key, 0)
            await interaction.response.send_message(f"Wrong code. {left} attempt(s) left.", ephemeral=True)
        elif result == "locked":
            await interaction.response.send_message(
                f"Too many wrong attempts. Try again in {COOLDOWN_SECONDS // 60} minutes.", ephemeral=True
            )
        else:
            await interaction.response.send_message("That code expired. Press Verify again.", ephemeral=True)


class EnterCodeView(discord.ui.View):
    def __init__(self, cog: "VerificationCog") -> None:
        super().__init__(timeout=CODE_TTL_SECONDS)
        self.cog = cog

    @discord.ui.button(label="Enter code", style=discord.ButtonStyle.primary)
    async def enter(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.send_modal(CaptchaModal(self.cog))


class VerifyPanelView(discord.ui.View):
    def __init__(self, cog: "VerificationCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Verify", emoji="✅", style=discord.ButtonStyle.success, custom_id="bell:verify:start")
    async def verify(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.cog.start(interaction)


class VerificationCog(commands.Cog, name="Verification"):
    FEATURE_NAME = "Verification"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.svc = get_services(bot)
        self.db = self.svc.db
        self.tracker = CaptchaTracker()

    async def cog_load(self) -> None:
        self.bot.add_view(VerifyPanelView(self))

    def config_summary(self, guild: discord.Guild) -> str:
        if not self.db.get_setting(guild.id, "verification.enabled", False):
            return "Off — `&verify setup @role` to enable"
        role = guild.get_role(self.db.get_setting(guild.id, "verification.role", 0) or 0)
        mode = self.db.get_setting(guild.id, "verification.mode", "button")
        age = self.db.get_setting(guild.id, "verification.min_age_days", 0)
        return f"On ({mode}) → {role.mention if role else 'missing role!'}" + (f" · min account age {age}d" if age else "")

    async def start(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return
        if not self.db.get_setting(guild.id, "verification.enabled", False):
            await interaction.response.send_message("Verification is turned off.", ephemeral=True)
            return
        role = guild.get_role(self.db.get_setting(guild.id, "verification.role", 0) or 0)
        if role is None:
            await interaction.response.send_message("The verified role is missing; tell a moderator.", ephemeral=True)
            return
        if role in member.roles:
            await interaction.response.send_message("You're already verified.", ephemeral=True)
            return
        min_age = int(self.db.get_setting(guild.id, "verification.min_age_days", 0) or 0)
        age_days = (discord.utils.utcnow() - member.created_at).total_seconds() / 86400
        if account_too_new(age_days, min_age):
            wait = max(1, int(min_age - age_days + 0.999))
            await interaction.response.send_message(
                f"Your account is too new to verify here. Please try again in about {wait} day(s).", ephemeral=True
            )
            await self.svc.send_mod_log(
                guild, "Verification blocked (account too new)", target=member,
                details=f"Account age {age_days:.1f}d < required {min_age}d",
            )
            return
        key = (guild.id, member.id)
        left = self.tracker.cooldown_left(key, time.time())
        if left > 0:
            await interaction.response.send_message(f"Please wait {int(left)}s before trying again.", ephemeral=True)
            return
        mode = self.db.get_setting(guild.id, "verification.mode", "button")
        if mode == "captcha":
            code = generate_code()
            self.tracker.issue(key, code, time.time())
            spaced = " ".join(code)
            await interaction.response.send_message(
                f"Type this code to verify: **`{spaced}`** (without spaces)", view=EnterCodeView(self), ephemeral=True
            )
            return
        await self.grant(interaction)

    async def grant(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        role = guild.get_role(self.db.get_setting(guild.id, "verification.role", 0) or 0) if guild else None
        if role is None or not isinstance(member, discord.Member):
            await interaction.response.send_message("Verification role missing.", ephemeral=True)
            return
        try:
            await member.add_roles(role, reason="Verified")
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("I can't give you the role; tell a moderator.", ephemeral=True)
            return
        await interaction.response.send_message("✅ You're verified. Welcome!", ephemeral=True)

    @commands.hybrid_group(name="verify", invoke_without_command=True)
    @commands.guild_only()
    async def verify(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            f"**Verification**\n`{p}verify setup @role [#channel] [button|captcha]` · `{p}verify mode <button|captcha>`\n"
            f"`{p}verify minage <days>` · `{p}verify status` · `{p}verify off`"
        )

    @verify.command(name="setup")
    @commands.has_guild_permissions(manage_guild=True)
    async def verify_setup(
        self, ctx: commands.Context, role: discord.Role, channel: discord.TextChannel | None = None, mode: str = "button"
    ) -> None:
        mode = mode.lower()
        if mode not in {"button", "captcha"}:
            await ctx.send("Mode must be `button` or `captcha`.")
            return
        if role.position >= ctx.guild.me.top_role.position or role.managed:
            await ctx.send("I can't assign that role (it's managed or above my highest role).")
            return
        channel = channel or ctx.channel
        gid = ctx.guild.id
        self.db.set_setting(gid, "verification.enabled", True)
        self.db.set_setting(gid, "verification.role", role.id)
        self.db.set_setting(gid, "verification.mode", mode)
        embed = discord.Embed(
            title="Verify to enter",
            description="Press **Verify** below to get access to the rest of the server.",
            color=discord.Color.green(),
        )
        try:
            await channel.send(embed=embed, view=VerifyPanelView(self))
        except discord.HTTPException as error:
            await ctx.send(f"Couldn't post the panel: {error}")
            return
        await ctx.send(
            f"Verification panel posted in {channel.mention} ({mode} mode). Tip: hide your channels from @everyone "
            f"and show them to {role.mention}.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @verify.command(name="mode")
    @commands.has_guild_permissions(manage_guild=True)
    async def verify_mode(self, ctx: commands.Context, mode: str) -> None:
        mode = mode.lower()
        if mode not in {"button", "captcha"}:
            await ctx.send("Mode must be `button` or `captcha`.")
            return
        self.db.set_setting(ctx.guild.id, "verification.mode", mode)
        await ctx.send(f"Verification mode set to **{mode}**.")

    @verify.command(name="minage")
    @commands.has_guild_permissions(manage_guild=True)
    async def verify_minage(self, ctx: commands.Context, days: int) -> None:
        days = max(0, min(365, days))
        self.db.set_setting(ctx.guild.id, "verification.min_age_days", days)
        await ctx.send("Minimum account age disabled." if days == 0 else f"Accounts must be at least **{days}** day(s) old.")

    @verify.command(name="status")
    async def verify_status(self, ctx: commands.Context) -> None:
        await ctx.send(self.config_summary(ctx.guild), allowed_mentions=discord.AllowedMentions.none())

    @verify.command(name="off")
    @commands.has_guild_permissions(manage_guild=True)
    async def verify_off(self, ctx: commands.Context) -> None:
        self.db.set_setting(ctx.guild.id, "verification.enabled", False)
        await ctx.send("Verification disabled.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VerificationCog(bot))
