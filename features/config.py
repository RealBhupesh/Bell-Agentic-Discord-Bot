"""`&config` dashboard and `&featurehelp` for all feature cogs.

Any loaded cog that defines ``FEATURE_NAME`` and ``config_summary(guild)``
shows up here automatically, so new features need no changes in this file.
"""

from __future__ import annotations

import discord
from discord.ext import commands

from .common import truncate
from .services import get_services


def feature_cogs(bot: commands.Bot) -> list[commands.Cog]:
    cogs = [cog for cog in bot.cogs.values() if getattr(cog, "FEATURE_NAME", None)]
    return sorted(cogs, key=lambda cog: str(cog.FEATURE_NAME).lower())


def find_feature(bot: commands.Bot, name: str) -> commands.Cog | None:
    wanted = (name or "").strip().lower()
    for cog in feature_cogs(bot):
        names = {str(cog.FEATURE_NAME).lower(), cog.qualified_name.lower(), type(cog).__module__.rsplit(".", 1)[-1]}
        if wanted in names or any(n.replace(" ", "") == wanted.replace(" ", "") for n in names):
            return cog
    return None


def summarize(cog: commands.Cog, guild: discord.Guild) -> str:
    try:
        text = cog.config_summary(guild)  # type: ignore[attr-defined]
    except Exception as error:  # a broken summary must not break the dashboard
        text = f"(status unavailable: {error.__class__.__name__})"
    return truncate(str(text or "—"), 1000)


def command_lines(cog: commands.Cog, prefix: str) -> list[str]:
    lines: list[str] = []
    for command in cog.walk_commands():
        if command.hidden:
            continue
        signature = f" {command.signature}" if command.signature else ""
        description = (command.short_doc or "").strip()
        line = f"`{prefix}{command.qualified_name}{signature}`"
        if description:
            line += f" — {description}"
        lines.append(line)
    if not lines:
        for app_command in cog.get_app_commands():
            lines.append(f"`/{app_command.name}` — {app_command.description}")
    return lines


class FeatureSelect(discord.ui.Select):
    def __init__(self, cogs: list[commands.Cog]) -> None:
        options = [
            discord.SelectOption(label=truncate(str(cog.FEATURE_NAME), 100), value=str(index))
            for index, cog in enumerate(cogs[:25])
        ]
        super().__init__(placeholder="Pick a module for details…", options=options)
        self.cogs = cogs

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = self.cogs[int(self.values[0])]
        svc = get_services(interaction.client)
        embed = discord.Embed(
            title=f"⚙️ {cog.FEATURE_NAME}",
            description=summarize(cog, interaction.guild),
            color=discord.Color.blurple(),
        )
        lines = command_lines(cog, svc.prefix)
        if lines:
            embed.add_field(name="Commands", value=truncate("\n".join(lines), 1024), inline=False)
        await interaction.response.edit_message(embed=embed, view=self.view)


class ConfigView(discord.ui.View):
    def __init__(self, author_id: int, cogs: list[commands.Cog]) -> None:
        super().__init__(timeout=300)
        self.author_id = author_id
        self.add_item(FeatureSelect(cogs))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This dashboard belongs to someone else.", ephemeral=True)
            return False
        return True


class ConfigCog(commands.Cog, name="Config"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def overview_embed(self, guild: discord.Guild) -> discord.Embed:
        embed = discord.Embed(
            title=f"⚙️ Bell modules — {guild.name}",
            description="Status of every server module. Use the menu for details and commands.",
            color=discord.Color.blurple(),
        )
        for cog in feature_cogs(self.bot)[:25]:
            embed.add_field(name=str(cog.FEATURE_NAME), value=summarize(cog, guild)[:1024], inline=True)
        return embed

    @commands.hybrid_command(name="config", description="Show every Bell module's status for this server.")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def config_command(self, ctx: commands.Context) -> None:
        """Dashboard of every module's settings."""
        cogs = feature_cogs(self.bot)
        if not cogs:
            await ctx.send("No feature modules are loaded.")
            return
        await ctx.send(embed=self.overview_embed(ctx.guild), view=ConfigView(ctx.author.id, cogs))

    @commands.hybrid_command(name="featurehelp", description="List the commands of Bell's server modules.")
    @commands.guild_only()
    async def featurehelp_command(self, ctx: commands.Context, *, module: str | None = None) -> None:
        """Commands for one module, or a list of modules."""
        svc = get_services(self.bot)
        if module:
            cog = find_feature(self.bot, module)
            if cog is None:
                await ctx.send(f"Unknown module `{truncate(module, 40)}`. Try `{svc.prefix}featurehelp`.")
                return
            lines = command_lines(cog, svc.prefix)
            embed = discord.Embed(
                title=f"📖 {cog.FEATURE_NAME}",
                description=truncate("\n".join(lines) or "No commands.", 4000),
                color=discord.Color.blurple(),
            )
            await ctx.send(embed=embed)
            return
        embed = discord.Embed(
            title="📖 Bell server modules",
            description=f"Use `{svc.prefix}featurehelp <module>` for a module's commands.",
            color=discord.Color.blurple(),
        )
        for cog in feature_cogs(self.bot)[:25]:
            names = sorted({f"{svc.prefix}{c.name}" for c in cog.get_commands()})
            embed.add_field(
                name=str(cog.FEATURE_NAME),
                value=truncate(", ".join(f"`{n}`" for n in names) or "slash commands only", 1024),
                inline=False,
            )
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ConfigCog(bot))
