return
    else:
        log.exception("Command error", exc_info=error)
        await ctx.send("❌ Đã xảy ra lỗi khi thực hiện lệnh.")

# ---------- STARTUP ----------
@bot.event
async def on_ready():
    global slash_commands_synced
    if not slash_commands_synced:
        try:
            synced = await bot.tree.sync()
            slash_commands_synced = True
            log.info("Synced %d slash commands", len(synced))
        except discord.HTTPException:
            log.exception("Slash command sync failed")

    log.info("VETENT JR V4.2 online as %s (%s)", bot.user, bot.user.id)
    log.info("Connected to %d servers", len(bot.guilds))
    await bot.change_presence(
        activity=discord.Game(name="VETENT JR V4.2 | Autonomous Security")
    )

    for guild in bot.guilds:
        try:
            async for entry in guild.bans(limit=None):
                if not is_blacklisted(guild.id, entry.user.id):
                    add_blacklist(
                        guild.id,
                        entry.user.id,
                        "Existing server ban imported at startup"
                    )
        except discord.Forbidden:
            log.error("Missing Ban Members permission in %s", guild.name)
        except discord.HTTPException:
            log.exception("Could not import bans for %s", guild.name)

    log.info("Startup security sync complete.")

if __name__ == "__main__":
    if not TOKEN or not TOKEN.strip():
        raise RuntimeError("Thiếu biến môi trường DISCORD_TOKEN. Hãy thêm DISCORD_TOKEN vào Render Environment Variables.")
    keep_alive()
    bot.run(TOKEN)
