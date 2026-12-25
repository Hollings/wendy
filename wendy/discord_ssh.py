"""Private delivery for SSH requests. Nothing from the DM is returned to wtask."""
from __future__ import annotations

import asyncio
import os

import discord

from . import remote_enrollment
from .ssh_pairing import TIMEOUT, Pairing


class ShareLogin(discord.ui.View):
    def __init__(self, runner, notify, owner, channel, record, command):
        super().__init__(timeout=TIMEOUT)
        self.runner, self.notify = runner, notify
        self.owner, self.channel = owner, channel
        self.record, self.command = record, command
        self.message = None
        self.lock = asyncio.Lock()

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner and not interaction.user.bot and interaction.guild_id is None:
            return True
        await interaction.response.send_message('Only the original owner can decide this request.', ephemeral=True)
        return False

    async def on_timeout(self):
        async with self.lock:
            if not self.runner._ssh_requests.pending.pop(self.command, None):
                return
            if self.message:
                try:
                    await self.message.edit(content='SSH request expired. Ask Wendy for a new request.', view=None)
                except discord.HTTPException:
                    pass

    @discord.ui.button(label='Approve', style=discord.ButtonStyle.success)
    async def approve(self, interaction, button):
        await self.decide(interaction, True)

    @discord.ui.button(label='Decline', style=discord.ButtonStyle.secondary)
    async def decline(self, interaction, button):
        await self.decide(interaction, False)

    async def decide(self, interaction, approved):
        if not await self.interaction_check(interaction):
            return
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            pending = self.runner._ssh_requests.pending
            if approved:
                try:
                    result = await self.runner.approve_ssh(self.record['queue'], self.channel,
                                                           interaction.user.id, self.command)
                except ValueError as exc:
                    pending.pop(self.command, None)
                    text = str(exc)
                else:
                    self.notify(self.channel, result['session'], result['alias'], 'Existing SSH login shared')
                    text = f"Shared `{result['alias']}` with project `{result['session']}`."
            elif request := pending.pop(self.command, None):
                self.notify(self.channel, request[1], self.record['alias'], 'Owner declined SSH access', False)
                text = 'Declined. No SSH access granted.'
            else:
                text = 'This request is no longer active.'
            self.stop()
            await interaction.edit_original_response(content=text, view=None)


async def install(bot):
    runner = bot.runtime.task_runner
    path = os.getenv('WENDY_PAIRING_SOCKET')
    if not runner or not path or not remote_enrollment.enabled():
        return

    def notify(channel, sid, alias, status, approved=True):
        action = (f'Use wssh run {sid} for requested operations or wtask send {sid} --remote {alias} for coding.'
                  if approved else 'Stop. Do not request access again unless asked.')
        bot.runtime.synthetic(channel, 'SSH registration', f'[{status} for {sid} --remote {alias}. {action}]')
        bot.runtime.trigger(channel)

    async def deliver(channel, owner, project, *, record=None, command=None, invite=None, platform=None, setup=None):
        location = bot.get_channel(channel)
        if channel not in bot.whitelist_channels or location is None:
            raise ValueError('SSH requests require an active project channel.')
        try:
            member = location.guild.get_member(owner) or await location.guild.fetch_member(owner)
            if member.bot or not location.permissions_for(member).view_channel:
                raise ValueError('The account owner must have access to this channel.')
            name = project['name'] or project['id']
            scope = (f"**SSH access for `{name}`** in <#{channel}>\n"
                     "Wendy can use this account directly for administration and deployments. "
                     "Workers on this project can also use it. Anyone in the channel can steer Wendy. "
                     "This request expires in 10 minutes.\n\n")
            if record:
                port = f":{record['port']}" if record['port'] != 22 else ''
                text = (scope + f"Share `{record['user']}@{record['hostname']}{port}` from "
                        f"`{record['source']}` as `{record['alias']}` via `{record['via'] or 'public'}`?")
                view = ShareLogin(runner, notify, owner, channel, record, command)
                view.message = await member.send(text, view=view, allowed_mentions=discord.AllowedMentions.none())
            else:
                target = invite.host or 'this computer’s Tailscale address'
                route = invite.via or ('public' if invite.host else 'automatic Tailscale')
                windows = platform == 'windows'
                shell = 'PowerShell' if windows else 'Terminal'
                warning = (" Windows administrator accounts require elevated PowerShell and use the shared "
                           "administrators key file. This can grant access to all administrator accounts."
                           if windows else " Run as the intended user, without sudo.")
                text = (scope + f"To grant access as `{invite.alias}`, copy the next message and run it once in **{shell}** on "
                        f"`{target}` (port {invite.port}, {route}). "
                        "It installs the project's public key for your current account and checks the login."
                        + warning + "\nKeep the command private. Ignore these messages to decline.")
                await member.send(text, allowed_mentions=discord.AllowedMentions.none())
                # A whole-message copy on mobile must include only runnable text, even in raw Markdown.
                await member.send(setup, silent=True, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            raise ValueError('Could not DM the owner. Check Discord privacy settings or use manual setup.') from None

    pairing = Pairing(runner, deliver, notify)
    await pairing.start(path)
    runner.ssh_pairing = pairing
