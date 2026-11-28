"""Support tickets: a panel button opens a private channel (or thread) with staff."""

from __future__ import annotations

import io
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands

from .common import slugify, truncate
from .services import get_services


def format_transcript_line(
    author: str, created_at: datetime, content: str, attachments: list[str]
) -> str:
    stamp = created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    body = content or ""
    if attachments:
        body = (body + " " if body else "") + " ".join(f"[attachment: {url}]" for url in attachments)
    return f"[{stamp}] {author}: {body}".rstrip()


def build_transcript(header: str, lines: list[str]) -> str:
    return header.rstrip() + "\n" + "-" * 60 + "\n" + ("\n".join(lines) if lines else "(no messages)") + "\n"


def ticket_channel_name(username: str, ticket_id: int) -> str:
    return f"ticket-{ticket_id:04d}-{slugify(username, 20)}"


class TicketPanelView(discord.ui.View):
    def __init__(self, cog: "TicketsCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Open ticket", emoji="🎫", style=discord.ButtonStyle.primary, custom_id="bell:tickets:open"
    )
    async def open_ticket(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.cog.open_ticket(interaction)


class TicketControlView(discord.ui.View):
    def __init__(self, cog: "TicketsCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Claim", emoji="🙋", style=discord.ButtonStyle.success, custom_id="bell:tickets:claim"
    )
    async def claim(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await self.cog.claim_ticket(interaction)

    @discord.ui.button(
        label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="bell:tickets:close"
    )
    async def close(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        row = self.cog.ticket_for_channel(interaction.channel_id)
        if row is None or interaction.guild is None:
            await interaction.response.send_message("This isn't an open ticket.", ephemeral=True)
            return
        if not self.cog.can_manage(interaction.user, row):
            await interaction.response.send_message("Only the opener or staff can close this.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Close this ticket? A transcript will be saved.", view=ConfirmCloseView(self.cog), ephemeral=True
        )


class ConfirmCloseView(discord.ui.View):
    def __init__(self, cog: "TicketsCog") -> None:
        super().__init__(timeout=60)
        self.cog = cog

    @discord.ui.button(label="Yes, close", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Closing…", view=None)
        await self.cog.close_ticket(interaction.channel, interaction.user, reason=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Cancelled.", view=None)


class TicketsCog(commands.Cog, name="Tickets"):
    FEATURE_NAME = "Tickets"

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.svc = get_services(bot)
        self.db = self.svc.db

    async def cog_load(self) -> None:
        self.bot.add_view(TicketPanelView(self))
        self.bot.add_view(TicketControlView(self))

    def config_summary(self, guild: discord.Guild) -> str:
        db = self.db
        if not db.get_setting(guild.id, "tickets.enabled", False):
            return "Off — `&ticket setup` to enable"
        role = guild.get_role(db.get_setting(guild.id, "tickets.staff_role", 0) or 0)
        open_count = db.fetchone(
            "SELECT COUNT(*) AS n FROM tickets WHERE guild_id=? AND status='open'", (guild.id,)
        )["n"]
        mode = db.get_setting(guild.id, "tickets.mode", "channel")
        return f"On ({mode} mode) · staff: {role.mention if role else 'none'} · {open_count} open"

    # -- helpers -----------------------------------------------------------
    def ticket_for_channel(self, channel_id: int | None):
        if channel_id is None:
            return None
        return self.db.fetchone(
            "SELECT * FROM tickets WHERE channel_id=? AND status='open'", (channel_id,)
        )

    def staff_role(self, guild: discord.Guild) -> discord.Role | None:
        return guild.get_role(self.db.get_setting(guild.id, "tickets.staff_role", 0) or 0)

    def is_staff(self, member: discord.abc.User) -> bool:
        if not isinstance(member, discord.Member):
            return False
        if member.guild_permissions.manage_guild or member.guild_permissions.manage_channels:
            return True
        role = self.staff_role(member.guild)
        return role is not None and role in member.roles

    def can_manage(self, member: discord.abc.User, row) -> bool:
        return member.id == row["opener_id"] or self.is_staff(member)

    # -- flows -------------------------------------------------------------
    async def open_ticket(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        user = interaction.user
        if guild is None or not isinstance(user, discord.Member):
            return
        if not self.db.get_setting(guild.id, "tickets.enabled", False):
            await interaction.response.send_message("Tickets are disabled here.", ephemeral=True)
            return
        existing = self.db.fetchone(
            "SELECT channel_id FROM tickets WHERE guild_id=? AND opener_id=? AND status='open'",
            (guild.id, user.id),
        )
        if existing is not None:
            ch = guild.get_channel_or_thread(existing["channel_id"])
            if ch is not None:
                await interaction.response.send_message(
                    f"You already have an open ticket: {ch.mention}", ephemeral=True
                )
                return
            self.db.execute("UPDATE tickets SET status='closed', closed_at=? WHERE channel_id=?",
                            (time.time(), existing["channel_id"]))

        await interaction.response.defer(ephemeral=True, thinking=True)
        mode = self.db.get_setting(guild.id, "tickets.mode", "channel")
        staff = self.staff_role(guild)
        next_id = (self.db.fetchone("SELECT COALESCE(MAX(id),0)+1 AS n FROM tickets")["n"])
        name = ticket_channel_name(user.name, next_id)
        try:
            if mode == "thread":
                parent = interaction.channel
                if not isinstance(parent, discord.TextChannel):
                    await interaction.followup.send("Thread mode needs the panel in a text channel.", ephemeral=True)
                    return
                channel = await parent.create_thread(
                    name=name, type=discord.ChannelType.private_thread, invitable=False
                )
                await channel.add_user(user)
            else:
                overwrites: dict = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    user: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, attach_files=True, read_message_history=True
                    ),
                    guild.me: discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, manage_channels=True, read_message_history=True
                    ),
                }
                if staff is not None:
                    overwrites[staff] = discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True
                    )
                category = guild.get_channel(self.db.get_setting(guild.id, "tickets.category", 0) or 0)
                channel = await guild.create_text_channel(
                    name,
                    overwrites=overwrites,
                    category=category if isinstance(category, discord.CategoryChannel) else None,
                    reason=f"Ticket opened by {user}",
                )
        except (discord.Forbidden, discord.HTTPException) as error:
            await interaction.followup.send(f"I couldn't create the ticket: {error}", ephemeral=True)
            return

        self.db.execute(
            "INSERT INTO tickets (guild_id, channel_id, opener_id, status, created_at) VALUES (?,?,?,'open',?)",
            (guild.id, channel.id, user.id, time.time()),
        )
        embed = discord.Embed(
            title="Ticket opened",
            description=f"{user.mention}, describe your issue and staff will be with you shortly.",
            color=discord.Color.blurple(),
        )
        ping = staff.mention if staff else ""
        try:
            await channel.send(
                content=f"{user.mention} {ping}".strip(),
                embed=embed,
                view=TicketControlView(self),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True),
            )
        except discord.HTTPException:
            pass
        await interaction.followup.send(f"Ticket created: {channel.mention}", ephemeral=True)
        await self.svc.send_mod_log(guild, "Ticket opened", target=user, channel=channel)

    async def claim_ticket(self, interaction: discord.Interaction) -> None:
        row = self.ticket_for_channel(interaction.channel_id)
        if row is None:
            await interaction.response.send_message("This isn't an open ticket.", ephemeral=True)
            return
        if not self.is_staff(interaction.user):
            await interaction.response.send_message("Only staff can claim tickets.", ephemeral=True)
            return
        if row["claimed_by"]:
            await interaction.response.send_message(f"Already claimed by <@{row['claimed_by']}>.", ephemeral=True)
            return
        self.db.execute("UPDATE tickets SET claimed_by=? WHERE id=?", (interaction.user.id, row["id"]))
        await interaction.response.send_message(f"🙋 {interaction.user.mention} claimed this ticket.")

    async def build_transcript_file(self, channel, row) -> discord.File:
        lines: list[str] = []
        try:
            async for msg in channel.history(limit=5000, oldest_first=True):
                lines.append(
                    format_transcript_line(
                        f"{msg.author} ({msg.author.id})",
                        msg.created_at,
                        msg.clean_content,
                        [a.url for a in msg.attachments],
                    )
                )
        except discord.HTTPException:
            lines.append("(could not read full history)")
        opened = datetime.fromtimestamp(row["created_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        header = (
            f"Ticket #{row['id']} — {channel.name}\nGuild: {channel.guild.name}\n"
            f"Opened by: {row['opener_id']} at {opened}\nClaimed by: {row['claimed_by'] or '-'}"
        )
        data = build_transcript(header, lines).encode("utf-8")
        return discord.File(io.BytesIO(data), filename=f"{channel.name}-transcript.txt")

    async def close_ticket(self, channel, closer: discord.abc.User, *, reason: str | None) -> bool:
        row = self.ticket_for_channel(getattr(channel, "id", None))
        if row is None:
            return False
        guild = channel.guild
        self.db.execute(
            "UPDATE tickets SET status='closed', closed_at=? WHERE id=?", (time.time(), row["id"])
        )
        log_ch = guild.get_channel(self.db.get_setting(guild.id, "tickets.log_channel", 0) or 0)
        summary = f"Ticket #{row['id']} ({channel.name}) closed by {closer.mention}"
        if reason:
            summary += f"\nReason: {truncate(reason, 500)}"
        if isinstance(log_ch, discord.TextChannel):
            try:
                await log_ch.send(summary, file=await self.build_transcript_file(channel, row),
                                  allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass
        await self.svc.send_mod_log(
            guild, "Ticket closed", moderator=closer, reason=reason,
            details=f"Ticket #{row['id']} opened by <@{row['opener_id']}>",
        )
        opener = guild.get_member(row["opener_id"])
        if opener is not None:
            try:
                await opener.send(
                    f"Your ticket in **{guild.name}** was closed." + (f" Reason: {reason}" if reason else ""),
                    file=await self.build_transcript_file(channel, row),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        try:
            if isinstance(channel, discord.Thread):
                await channel.send("🔒 Ticket closed.")
                await channel.edit(archived=True, locked=True)
            else:
                await channel.delete(reason=f"Ticket closed by {closer}")
        except (discord.Forbidden, discord.HTTPException):
            pass
        return True

    # -- commands ----------------------------------------------------------
    @commands.hybrid_group(name="ticket", invoke_without_command=True)
    @commands.guild_only()
    async def ticket(self, ctx: commands.Context) -> None:
        p = self.svc.prefix
        await ctx.send(
            f"**Tickets**\n`{p}ticket setup [#panel] [@staff] [category]` · `{p}ticket mode <channel|thread>`\n"
            f"`{p}ticket logchannel #ch` · `{p}ticket add/remove @user` · `{p}ticket close [reason]` · "
            f"`{p}ticket list` · `{p}ticket off`"
        )

    @ticket.command(name="setup")
    @commands.has_guild_permissions(manage_guild=True)
    async def ticket_setup(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | None = None,
        staff_role: discord.Role | None = None,
        category: discord.CategoryChannel | None = None,
    ) -> None:
        channel = channel or ctx.channel
        gid = ctx.guild.id
        self.db.set_setting(gid, "tickets.enabled", True)
        if staff_role is not None:
            self.db.set_setting(gid, "tickets.staff_role", staff_role.id)
        if category is not None:
            self.db.set_setting(gid, "tickets.category", category.id)
        embed = discord.Embed(
            title="Need help?",
            description="Press the button below to open a private ticket with the staff team.",
            color=discord.Color.blurple(),
        )
        try:
            await channel.send(embed=embed, view=TicketPanelView(self))
        except discord.HTTPException as error:
            await ctx.send(f"Couldn't post the panel in {channel.mention}: {error}")
            return
        await ctx.send(f"Ticket panel posted in {channel.mention}.")

    @ticket.command(name="mode")
    @commands.has_guild_permissions(manage_guild=True)
    async def ticket_mode(self, ctx: commands.Context, mode: str) -> None:
        mode = mode.lower()
        if mode not in {"channel", "thread"}:
            await ctx.send("Mode must be `channel` or `thread`.")
            return
        self.db.set_setting(ctx.guild.id, "tickets.mode", mode)
        await ctx.send(f"New tickets will open as **{mode}s**.")

    @ticket.command(name="logchannel")
    @commands.has_guild_permissions(manage_guild=True)
    async def ticket_logchannel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        self.db.set_setting(ctx.guild.id, "tickets.log_channel", channel.id)
        await ctx.send(f"Ticket transcripts will go to {channel.mention}.")

    @ticket.command(name="off")
    @commands.has_guild_permissions(manage_guild=True)
    async def ticket_off(self, ctx: commands.Context) -> None:
        self.db.set_setting(ctx.guild.id, "tickets.enabled", False)
        await ctx.send("Tickets disabled. Existing tickets stay open until closed.")

    @ticket.command(name="add")
    async def ticket_add(self, ctx: commands.Context, member: discord.Member) -> None:
        row = self.ticket_for_channel(ctx.channel.id)
        if row is None or not self.is_staff(ctx.author):
            await ctx.send("Use this inside a ticket (staff only).")
            return
        try:
            if isinstance(ctx.channel, discord.Thread):
                await ctx.channel.add_user(member)
            else:
                await ctx.channel.set_permissions(member, view_channel=True, send_messages=True, read_message_history=True)
        except discord.HTTPException as error:
            await ctx.send(f"Couldn't add them: {error}")
            return
        await ctx.send(f"Added {member.mention} to the ticket.")

    @ticket.command(name="remove")
    async def ticket_remove(self, ctx: commands.Context, member: discord.Member) -> None:
        row = self.ticket_for_channel(ctx.channel.id)
        if row is None or not self.is_staff(ctx.author):
            await ctx.send("Use this inside a ticket (staff only).")
            return
        if member.id == row["opener_id"]:
            await ctx.send("You can't remove the ticket opener.")
            return
        try:
            if isinstance(ctx.channel, discord.Thread):
                await ctx.channel.remove_user(member)
            else:
                await ctx.channel.set_permissions(member, overwrite=None)
        except discord.HTTPException as error:
            await ctx.send(f"Couldn't remove them: {error}")
            return
        await ctx.send(f"Removed {member.mention} from the ticket.")

    @ticket.command(name="close")
    async def ticket_close(self, ctx: commands.Context, *, reason: str | None = None) -> None:
        row = self.ticket_for_channel(ctx.channel.id)
        if row is None:
            await ctx.send("This isn't an open ticket.")
            return
        if not self.can_manage(ctx.author, row):
            await ctx.send("Only the opener or staff can close this.")
            return
        await ctx.send("Closing ticket…")
        await self.close_ticket(ctx.channel, ctx.author, reason=reason)

    @ticket.command(name="list")
    async def ticket_list(self, ctx: commands.Context) -> None:
        if not self.is_staff(ctx.author):
            await ctx.send("Staff only.")
            return
        rows = self.db.fetchall(
            "SELECT * FROM tickets WHERE guild_id=? AND status='open' ORDER BY id", (ctx.guild.id,)
        )
        if not rows:
            await ctx.send("No open tickets.")
            return
        lines = [
            f"#{r['id']} <#{r['channel_id']}> — <@{r['opener_id']}>"
            + (f" (claimed by <@{r['claimed_by']}>)" if r["claimed_by"] else "")
            for r in rows[:25]
        ]
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        self.db.execute(
            "UPDATE tickets SET status='closed', closed_at=? WHERE channel_id=? AND status='open'",
            (time.time(), channel.id),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TicketsCog(bot))
