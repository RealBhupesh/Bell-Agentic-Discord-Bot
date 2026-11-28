"""Self-assign role panels: toggle buttons or a dropdown menu."""

from __future__ import annotations

import json
import re

import discord
from discord.ext import commands

from .common import truncate
from .services import get_services


def role_block_reason(
    *,
    position: int,
    managed: bool,
    is_default: bool,
    bot_top: int,
    invoker_top: int,
    invoker_is_owner: bool,
) -> str | None:
    """Return why a role can't go on a panel, or None if it's fine."""
    if is_default:
        return "@everyone can't be self-assigned"
    if managed:
        return "it's managed by an integration"
    if position >= bot_top:
        return "it's above (or equal to) my highest role"
    if not invoker_is_owner and position >= invoker_top:
        return "it's above (or equal to) your highest role"
    return None


def menu_changes(panel_roles: list[int], selected: list[int], current: set[int]) -> tuple[list[int], list[int]]:
    """Given the panel's roles, the selection and the member's roles, return (add, remove)."""
    chosen = {r for r in selected if r in panel_roles}
    add = [r for r in panel_roles if r in chosen and r not in current]
    remove = [r for r in panel_roles if r not in chosen and r in current]
    return add, remove


def parse_max(token: str) -> int | None:
    match = re.fullmatch(r"max:(\d+)", token.strip().lower())
    return int(match.group(1)) if match else None


def _panel_roles(db, message_id: int) -> list[int]:
    row = db.fetchone("SELECT role_ids FROM role_panels WHERE message_id=?", (message_id,))
    if row is None:
        return []
    try:
        return [int(r) for r in json.loads(row["role_ids"])]
    except (TypeError, ValueError):
        return []


class RoleToggleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"bell:roles:btn:(?P<role_id>\d+)"):
    def __init__(self, role_id: int, label: str = "role", emoji: str | None = None) -> None:
        super().__init__(
            discord.ui.Button(
                label=truncate(label, 80),
                style=discord.ButtonStyle.secondary,
                custom_id=f"bell:roles:btn:{role_id}",
                emoji=emoji,
            )
        )
        self.role_id = role_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["role_id"]), label=item.label or "role")

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return
        role = guild.get_role(self.role_id)
        if role is None:
            await interaction.response.send_message("That role no longer exists.", ephemeral=True)
            return
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Self-role panel")
                msg = f"Removed {role.mention}."
            else:
                await member.add_roles(role, reason="Self-role panel")
                msg = f"Added {role.mention}."
        except (discord.Forbidden, discord.HTTPException):
            msg = "I don't have permission to change that role."
        await interaction.response.send_message(msg, ephemeral=True)


class RoleMenuSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"bell:roles:menu:(?P<panel>\d+)"):
    def __init__(self, panel_key: int, select: discord.ui.Select | None = None) -> None:
        super().__init__(select or discord.ui.Select(custom_id=f"bell:roles:menu:{panel_key}", options=[
            discord.SelectOption(label="placeholder", value="0")
        ]))
        self.panel_key = panel_key

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match: re.Match[str]):
        return cls(int(match["panel"]), item)

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member) or interaction.message is None:
            return
        db = get_services(interaction.client).db
        panel_roles = _panel_roles(db, interaction.message.id)
        values = interaction.data.get("values", []) if isinstance(interaction.data, dict) else []
        selected = [int(v) for v in values if str(v).isdigit()]
        add_ids, remove_ids = menu_changes(panel_roles, selected, {r.id for r in member.roles})
        add = [r for r in (guild.get_role(i) for i in add_ids) if r]
        remove = [r for r in (guild.get_role(i) for i in remove_ids) if r]
        try:
            if add:
                await member.add_roles(*add, reason="Self-role menu")
            if remove:
                await member.remove_roles(*remove, reason="Self-role menu")
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("I don't have permission to change those roles.", ephemeral=True)
            return
        parts = []
        if add:
            parts.append("Added " + ", ".join(r.mention for r in add))
        if remove:
            parts.append("Removed " + ", ".join(r.mention for r in remove))
        await interaction.response.send_message(". ".join(parts) or "No changes.", ephemeral=True)


def build_panel_view(style: str, roles: list[discord.Role], panel_key: int, max_choices: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if style == "menu":
        upper = len(roles) if max_choices <= 0 else min(max_choices, len(roles))
        select = discord.ui.Select(
            custom_id=f"bell:roles:menu:{panel_key}",
            placeholder="Pick your roles",
            min_values=0,
            max_values=max(1, upper),
            options=[discord.SelectOption(label=truncate(r.name, 100), value=str(r.id)) for r in roles],
        )
        view.add_item(RoleMenuSelect(panel_key, select))
    else:
        for role in roles:
            view.add_item(RoleToggleButton(role.id, label=role.name))
    return view


class SelfRolesCog(commands.Cog, name="SelfRoles"):
    FEATURE_NAME = "Self-assign roles"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.svc = get_services(bot)
        self.db = self.svc.db

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(RoleToggleButton, RoleMenuSelect)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(RoleToggleButton, RoleMenuSelect)

    def config_summary(self, guild: discord.Guild) -> str:
        n = self.db.fetchone("SELECT COUNT(*) AS n FROM role_panels WHERE guild_id=?", (guild.id,))["n"]
        return f"{n} role panel(s)" if n else "No panels — `&roles create` to add one"

    @commands.group(name="roles", aliases=["rolepanel"], invoke_without_command=True)
    @commands.guild_only()
    async def roles(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            f"**Self-assign roles**\n`{p}roles create <buttons|menu> \"Title\" @role1 @role2 … [max:N]`\n"
            f"`{p}roles list` · `{p}roles delete <message_id>`"
        )

    @roles.command(name="create")
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def roles_create(
        self, ctx: commands.Context, style: str, title: str, roles: commands.Greedy[discord.Role], *, rest: str = ""
    ) -> None:
        style = style.lower()
        if style in {"button", "btn"}:
            style = "buttons"
        if style in {"select", "dropdown"}:
            style = "menu"
        if style not in {"buttons", "menu"}:
            await ctx.send("Style must be `buttons` or `menu`.")
            return
        max_choices = 0
        for token in rest.split():
            parsed = parse_max(token)
            if parsed is not None:
                max_choices = parsed
        roles = list(dict.fromkeys(roles))
        if not roles:
            await ctx.send("Mention at least one role.")
            return
        limit = 25 if style == "menu" else 20
        if len(roles) > limit:
            await ctx.send(f"A {style} panel can hold at most {limit} roles.")
            return
        author = ctx.author
        for role in roles:
            reason = role_block_reason(
                position=role.position,
                managed=role.managed,
                is_default=role.is_default(),
                bot_top=ctx.guild.me.top_role.position,
                invoker_top=author.top_role.position,
                invoker_is_owner=author.id == ctx.guild.owner_id,
            )
            if reason:
                await ctx.send(f"Can't use {role.mention}: {reason}.", allowed_mentions=discord.AllowedMentions.none())
                return
        embed = discord.Embed(
            title=title,
            description="\n".join(f"• {r.mention}" for r in roles)
            + ("\n\nUse the buttons to toggle roles." if style == "buttons" else "\n\nPick from the menu."),
            color=discord.Color.teal(),
        )
        # Menus key their custom_id on the panel message id; post first, then attach the view.
        try:
            message = await ctx.channel.send(embed=embed)
            view = build_panel_view(style, roles, message.id, max_choices)
            await message.edit(view=view)
        except discord.HTTPException as error:
            await ctx.send(f"Couldn't post the panel: {error}")
            return
        self.db.execute(
            "INSERT OR REPLACE INTO role_panels (message_id, guild_id, channel_id, title, style, max_choices, role_ids) "
            "VALUES (?,?,?,?,?,?,?)",
            (message.id, ctx.guild.id, ctx.channel.id, title, style, max_choices, json.dumps([r.id for r in roles])),
        )
        try:
            await ctx.message.add_reaction("✅")
        except discord.HTTPException:
            pass

    @roles.command(name="list")
    async def roles_list(self, ctx: commands.Context) -> None:
        rows = self.db.fetchall("SELECT * FROM role_panels WHERE guild_id=?", (ctx.guild.id,))
        if not rows:
            await ctx.send("No role panels.")
            return
        lines = [
            f"`{r['message_id']}` **{truncate(r['title'], 40)}** in <#{r['channel_id']}> — {r['style']}, "
            f"{len(json.loads(r['role_ids']))} roles"
            for r in rows
        ]
        await ctx.send("\n".join(lines))

    @roles.command(name="delete")
    @commands.has_guild_permissions(manage_roles=True)
    async def roles_delete(self, ctx: commands.Context, message_id: int) -> None:
        row = self.db.fetchone(
            "SELECT * FROM role_panels WHERE message_id=? AND guild_id=?", (message_id, ctx.guild.id)
        )
        if row is None:
            await ctx.send("No panel with that message id.")
            return
        self.db.execute("DELETE FROM role_panels WHERE message_id=?", (message_id,))
        channel = ctx.guild.get_channel(row["channel_id"])
        if isinstance(channel, discord.TextChannel):
            try:
                msg = await channel.fetch_message(message_id)
                await msg.delete()
            except discord.HTTPException:
                pass
        await ctx.send("Panel deleted.")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        self.db.execute("DELETE FROM role_panels WHERE message_id=?", (payload.message_id,))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SelfRolesCog(bot))
