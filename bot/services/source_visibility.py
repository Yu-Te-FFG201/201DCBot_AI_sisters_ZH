"""Shared visibility rules for event facts and cross-channel conversation history."""
import discord


def can_use_sources(guild, sources, *, destination=None, member=None):
    if guild.me is None or not sources:
        return False
    for source_id in sources:
        source = guild.get_channel_or_thread(source_id)
        if source is None or not source.permissions_for(guild.me).view_channel:
            return False
        if member is not None and not source.permissions_for(member).view_channel:
            return False
        if isinstance(source, discord.Thread) and source.is_private():
            for viewer in (guild.me, member):
                if viewer is None or source.permissions_for(viewer).manage_threads:
                    continue
                membership = source.me if viewer.id == guild.me.id else next(
                    (entry for entry in source.members if entry.id == viewer.id), None,
                )
                if membership is None:
                    return False
        if destination is None or source.id == destination.id:
            continue
        if isinstance(source, discord.Thread):
            if source.is_private():
                return False
            source = source.parent
        target = destination.parent if isinstance(destination, discord.Thread) else destination
        if source is None or target is None:
            return False
        source_policy = {key.id: value.view_channel for key, value in source.overwrites.items()
                         if value.view_channel is not None}
        target_policy = {key.id: value.view_channel for key, value in target.overwrites.items()
                         if value.view_channel is not None}
        public = source.permissions_for(guild.default_role).view_channel and False not in source_policy.values()
        if not public and source_policy != target_policy:
            return False
    return True
