import os
import re
import time
import random
import datetime
import asyncio
import logging
import sqlite3
from collections import defaultdict, deque
from threading import Thread
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands
from flask import Flask

# ============================================================
# VETENT JR V4.2 - AUTONOMOUS MULTI-SERVER SECURITY BOT
# discord.py 2.x
# ============================================================

# ---------- CONFIG ----------
TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DATABASE_PATH", "vetent_jr.sqlite3")

GLOBAL_WHITELIST_IDS = {
    int(x.strip())
    for x in os.getenv("GLOBAL_WHITELIST_IDS", "").split(",")
    if x.strip().isdigit()
}

SPAM_MSG_LIMIT = int(os.getenv("SPAM_MSG_LIMIT", "5"))
SPAM_TIME_WINDOW = float(os.getenv("SPAM_TIME_WINDOW", "4"))
SPAM_SIMILARITY_THRESHOLD = min(1.0, max(0.50, float(os.getenv("SPAM_SIMILARITY_THRESHOLD", "0.80"))))
SIMILAR_SPAM_COUNT = int(os.getenv("SIMILAR_SPAM_COUNT", "3"))
SIMILAR_SPAM_WINDOW = float(os.getenv("SIMILAR_SPAM_WINDOW", "8"))
PURGE_LIMIT_PER_CHANNEL = int(os.getenv("PURGE_LIMIT_PER_CHANNEL", "500"))

RAID_JOIN_LIMIT = 5
RAID_TIME_WINDOW = 10.0

AUDIT_RETRIES = 6
AUDIT_RETRY_DELAY = 0.8

# ---------- QUÉT LỆNH RAID / SPAM ----------
# Lệnh của bot khác (hoặc lệnh gõ tay dạng !nuke, ?spam...) có 1 trong các từ này sẽ bị ban.
BLOCKED_COMMAND_WORDS = {
    w.strip().lower()
    for w in os.getenv(
        "BLOCKED_COMMAND_WORDS",
        "raid,spam,nuke,nuka,spamraid,raidspam,massraid,massping,massdm,dmall,massban,masskick,flood"
    ).split(",")
    if w.strip()
}
# Lệnh chứa các từ này là lệnh phòng chống, KHÔNG ban (ví dụ /antiraid, /spam filter).
SAFE_COMMAND_WORDS = {
    "anti", "antiraid", "antispam", "antinuke", "automod", "filter", "protect", "protection",
    "config", "settings", "setup", "off", "disable", "stop", "report", "check", "status"
}

TEXT_COMMAND_TIMEOUT = datetime.timedelta(hours=24)
GAME_REPLY_INTERVAL = 2.0   # giây; gửi lệnh game nhanh hơn thì bot im lặng

# ---------- TIỀN ẢO / LEVEL / MINI GAME ----------
CURRENCY = "pacpacpac"
XP_COOLDOWN = 60          # giây giữa 2 lần nhận XP
MINE_COOLDOWN = 60        # giây giữa 2 lần pac mine
CF_COOLDOWN = 5           # giây giữa 2 lần pac cf
CF_MAX_BET = 100_000
LEVEL_REWARD = 500        # thưởng = level mới x LEVEL_REWARD

PAC_ANNOUNCEMENT = (
    "YÊU BỐ ĐƯỜNG QUANG CƯỜNG - ROLE SERVER SẼ KHÔNG CHO TỰ TIỆN , "
    "THAM GIA EVENT HÀNG TUẦN THÌ SẼ CÓ ROLE , HOẶC ĐĂNG KÍ VÀ THEO DÕI KÊNH "
    "XUANPAC - CƯƠNG QUÀNG THÌ SẼ CÓ ROLE @everyone"
)

# Chỉ đúng cú pháp game mới được miễn bộ lọc tin nhắn giống nhau.
GAME_COMMAND_RE = re.compile(
    r"^pac\s+(cf(\s+(\d{1,9}|all))?(\s+(h|t))?|mine|streamer|level|top|help)$",
    re.IGNORECASE
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("VETENT-JR")

# ---------- OPTIONAL KEEP-ALIVE WEB SERVER ----------
app = Flask(__name__)

@app.route("/")
def home():
    return "VETENT JR V4.2 - Autonomous Security is running."

def run_web():
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))

def keep_alive():
    Thread(target=run_web, daemon=True).start()

# ---------- DATABASE ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""
CREATE TABLE IF NOT EXISTS blacklist (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS lockdown_backup (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    send_messages INTEGER,
    PRIMARY KEY (guild_id, channel_id)
)
""")
columns = {
    row[1] for row in db.execute("PRAGMA table_info(lockdown_backup)").fetchall()
}
if "send_messages_in_threads" not in columns:
    db.execute(
        "ALTER TABLE lockdown_backup ADD COLUMN send_messages_in_threads INTEGER"
    )
db.execute("""
CREATE TABLE IF NOT EXISTS economy (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    balance INTEGER NOT NULL DEFAULT 0,
    xp INTEGER NOT NULL DEFAULT 0,
    level INTEGER NOT NULL DEFAULT 0,
    last_xp REAL NOT NULL DEFAULT 0,
    last_mine REAL NOT NULL DEFAULT 0,
    last_cf REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.commit()

def get_profile(guild_id: int, user_id: int) -> dict:
    db.execute(
        "INSERT OR IGNORE INTO economy (guild_id, user_id) VALUES (?, ?)",
        (guild_id, user_id)
    )
    row = db.execute(
        """SELECT balance, xp, level, last_xp, last_mine, last_cf
           FROM economy WHERE guild_id = ? AND user_id = ?""",
        (guild_id, user_id)
    ).fetchone()
    db.commit()
    return dict(zip(("balance", "xp", "level", "last_xp", "last_mine", "last_cf"), row))

def update_profile(guild_id: int, user_id: int, **values):
    # Tên cột chỉ đến từ code, không bao giờ từ người dùng.
    columns_sql = ", ".join(f"{name} = ?" for name in values)
    db.execute(
        f"UPDATE economy SET {columns_sql} WHERE guild_id = ? AND user_id = ?",
        (*values.values(), guild_id, user_id)
    )
    db.commit()

def xp_needed(level: int) -> int:
    return 100 + level * 50

def add_xp(guild_id: int, user_id: int, now: float):
    """Cộng XP cho 1 tin nhắn. Trả về (level mới, thưởng) nếu lên cấp, ngược lại None."""
    profile = get_profile(guild_id, user_id)
    if now - profile["last_xp"] < XP_COOLDOWN:
        return None
    xp = profile["xp"] + random.randint(15, 25)
    level = profile["level"]
    balance = profile["balance"]
    reward = 0
    while xp >= xp_needed(level):
        xp -= xp_needed(level)
        level += 1
        reward += level * LEVEL_REWARD
    update_profile(
        guild_id, user_id,
        xp=xp, level=level, balance=balance + reward, last_xp=now
    )
    return (level, reward) if reward else None

def play_game(guild_id: int, user_id: int, command: str, now: float) -> str:
    """Xử lý 1 lệnh đã khớp GAME_COMMAND_RE và trả về câu trả lời."""
    parts = command.lower().split()
    action = parts[1]
    profile = get_profile(guild_id, user_id)
    balance = profile["balance"]

    if action == "streamer":
        return f"💰 Bạn đang có **{balance:,} {CURRENCY}**."

    if action == "level":
        return (
            f"⭐ Level **{profile['level']}** | XP {profile['xp']}/{xp_needed(profile['level'])} "
            f"| {balance:,} {CURRENCY}"
        )

    if action == "top":
        rows = db.execute(
            """SELECT user_id, level, balance FROM economy WHERE guild_id = ?
               ORDER BY balance DESC LIMIT 10""",
            (guild_id,)
        ).fetchall()
        return "🏆 **Top " + CURRENCY + "**\n" + "\n".join(
            f"{i}. <@{uid}> — {bal:,} {CURRENCY} (level {lv})"
            for i, (uid, lv, bal) in enumerate(rows, 1)
        )

    if action == "help":
        return (
            "🎮 **Lệnh game**\n"
            "`pac cf <số tiền|all> [h|t]` — tung đồng xu\n"
            "`pac mine` — đào tiền\n"
            "`pac streamer` — xem số dư\n"
            "`pac level` — xem cấp\n"
            "`pac top` — bảng xếp hạng\n"
            f"Chat để lên cấp và nhận {CURRENCY}."
        )

    if action == "mine":
        wait = MINE_COOLDOWN - (now - profile["last_mine"])
        if wait > 0:
            return f"⏳ Chờ {int(wait) + 1} giây nữa mới đào tiếp được."
        earned = random.randint(50, 200)
        update_profile(guild_id, user_id, balance=balance + earned, last_mine=now)
        return f"⛏️ Bạn đào được **{earned} {CURRENCY}**. Số dư: {balance + earned:,}."

    # action == "cf"
    args = parts[2:]
    choice = "h"
    if args and args[-1] in ("h", "t"):
        choice = args.pop()
    if not args:
        return "Cách dùng: `pac cf <số tiền|all> [h|t]`"
    bet = min(balance, CF_MAX_BET) if args[0] == "all" else int(args[0])
    if bet <= 0 or bet > balance:
        return f"❌ Không đủ tiền. Số dư: {balance:,} {CURRENCY}."
    if bet > CF_MAX_BET:
        return f"❌ Cược tối đa {CF_MAX_BET:,} {CURRENCY}."
    wait = CF_COOLDOWN - (now - profile["last_cf"])
    if wait > 0:
        return f"⏳ Chờ {int(wait) + 1} giây nữa."

    result = random.choice(("h", "t"))
    won = result == choice
    balance += bet if won else -bet
    update_profile(guild_id, user_id, balance=balance, last_cf=now)
    face = "Ngửa (h)" if result == "h" else "Sấp (t)"
    outcome = f"🎉 Thắng **{bet:,}**" if won else f"💸 Thua **{bet:,}**"
    return f"🪙 Ra **{face}**. {outcome} {CURRENCY}. Số dư: {balance:,}."

def find_blocked_command(command_name: str):
    """Trả về từ bị cấm trong tên lệnh (so khớp nguyên từ), hoặc None."""
    words = [w for w in re.split(r"[\s_\\-]+", command_name.lower()) if w]
    if any(w in SAFE_COMMAND_WORDS for w in words):
        return None
    for word in words + ["".join(words)]:
        if word in BLOCKED_COMMAND_WORDS:
            return word
    return None

def add_blacklist(guild_id: int, user_id: int, reason: str):
    db.execute(
        "INSERT OR REPLACE INTO blacklist VALUES (?, ?, ?, ?)",
        (guild_id, user_id, reason, time.time())
    )
    db.commit()

def remove_blacklist(guild_id: int, user_id: int):
    db.execute(
        "DELETE FROM blacklist WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id)
    )
    db.commit()

def is_blacklisted(guild_id: int, user_id: int) -> bool:
    row = db.execute(
        "SELECT 1 FROM blacklist WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id)
    ).fetchone()
    return row is not None

def get_blacklist(guild_id: int):
    return db.execute(
        "SELECT user_id, reason, created_at FROM blacklist WHERE guild_id = ?",
        (guild_id,)
    ).fetchall()

# ---------- DISCORD BOT ----------
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.moderation = True
intents.invites = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

message_tracker = defaultdict(deque)
bot_message_tracker = defaultdict(deque)
join_tracker = defaultdict(deque)
action_locks = set()
defend_active = set()
raid_active = set()
slash_commands_synced = False

game_reply_times = {}

def has_management_permission(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    return any(
        getattr(perms, name) for name in (
            "administrator", "manage_guild", "manage_channels", "manage_roles",
            "manage_messages", "moderate_members", "kick_members", "ban_members"
        )
    )

def calculate_similarity(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    a, b = a.strip().lower(), b.strip().lower()
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()

def is_protected_identity(guild: discord.Guild, user_id: int) -> bool:
    return user_id == guild.owner_id or user_id in GLOBAL_WHITELIST_IDS

async def is_protected_bot_target(guild: discord.Guild, user: discord.abc.User) -> bool:
    # Chỉ bảo vệ chính con bot này và danh sách trắng toàn cục.
    # Mọi bot lạ khác (kể cả có managed role) đều bị ban vĩnh viễn nếu spam/raid.
    return user.id == getattr(bot.user, "id", None) or user.id in GLOBAL_WHITELIST_IDS

def has_required_management_role(member: discord.Member, action: str) -> bool:
    for role in member.roles:
        perms = role.permissions
        if perms.administrator:
            return True
        if action == "channel_delete" and perms.manage_channels:
            return True
        if action == "role_delete" and perms.manage_roles:
            return True
    return False

async def notify_owner(guild: discord.Guild, user: discord.abc.User, reason: str):
    try:
        owner = guild.owner or await bot.fetch_user(guild.owner_id)
        if owner:
            embed = discord.Embed(
                title="VETENT JR V4.2 | SECURITY BAN",
                description=(
                    f"**Đối tượng:** {user} (`{user.id}`)\n"
                    f"**Hình phạt:** BAN VĨNH VIỄN + BLACKLIST\n"
                    f"**Lý do:** {reason}\n"
                    f"**Server:** {guild.name}\n"
                    f"**Thời gian:** <t:{int(time.time())}:F>"
                ),
                color=discord.Color.red()
            )
            await owner.send(embed=embed)
    except Exception:
        log.exception("Could not notify server owner in guild %s", guild.id)

async def permanent_ban(
    guild: discord.Guild,
    user: discord.abc.User,
    reason: str,
    spam_content: str = None,
    spam_message_refs: list = None
):
    if user is None or bot.user is None:
        return
    if user.id == bot.user.id or is_protected_identity(guild, user.id):
        log.warning("Protected identity was not banned: %s (%s)", user, user.id)
        return

    if await is_protected_bot_target(guild, user):
        return

    lock_key = (guild.id, user.id)
    if lock_key in action_locks:
        return
    action_locks.add(lock_key)

    try:
        add_blacklist(guild.id, user.id, reason)

        try:
            await guild.ban(
                user,
                reason=f"[VETENT JR V4.2 - PERMANENT] {reason}",
                delete_message_seconds=0
            )
            log.warning(
                "[%s] PERMANENT BAN: %s (%s) | %s",
                guild.name, user, user.id, reason
            )
        except discord.NotFound:
            log.info("User %s not found in guild %s; blacklist retained", user.id, guild.id)
        except discord.Forbidden:
            log.error(
                "Missing Ban Members permission or bot role is too low in %s",
                guild.name
            )
            return
        except discord.HTTPException:
            log.exception("Discord API ban failed in guild %s", guild.id)
            return

        if spam_message_refs:
            asyncio.create_task(purge_exact_messages(guild, spam_message_refs))
        if spam_content:
            asyncio.create_task(
                purge_matching_spam_messages(guild, user.id, spam_content)
            )
        await notify_owner(guild, user, reason)
    finally:
        action_locks.discard(lock_key)

async def purge_exact_messages(guild: discord.Guild, message_refs: list):
    deleted = 0
    failed = 0

    for channel_id, message_id in message_refs:
        channel = guild.get_channel(channel_id) or guild.get_thread(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                continue
        try:
            message = await channel.fetch_message(message_id)
            if not message.pinned:
                await message.delete()
                deleted += 1
        except discord.NotFound:
            continue
        except discord.Forbidden:
            failed += 1
            log.warning("Cannot delete spam message %s in channel %s", message_id, channel_id)
        except discord.HTTPException:
            failed += 1
            log.exception("Failed deleting spam message %s", message_id)

    log.info("Spam cleanup in %s: deleted=%d failed=%d", guild.name, deleted, failed)

async def purge_matching_spam_messages(
    guild: discord.Guild,
    offender_id: int,
    target_content: str
):
    if not target_content or len(target_content.strip()) < 3:
        return

    channels = list(guild.text_channels)
    channels.extend(
        thread for thread in guild.threads
        if thread not in channels
    )

    deleted_total = 0
    failed_total = 0

    for channel in channels:
        try:
            def is_offender_spam(message: discord.Message):
                if message.pinned or message.author.id != offender_id:
                    return False
                candidate = message.content or ""
                if not candidate.strip():
                    return False
                return calculate_similarity(candidate, target_content) >= SPAM_SIMILARITY_THRESHOLD

            deleted = await channel.purge(
                limit=PURGE_LIMIT_PER_CHANNEL,
                check=is_offender_spam,
                bulk=True
            )
            deleted_total += len(deleted)
            await asyncio.sleep(0.25)
        except discord.Forbidden:
            failed_total += 1
            log.warning("Cannot purge messages in channel %s", channel.id)
        except discord.HTTPException:
            failed_total += 1
            log.exception("Similarity purge failed in channel %s", channel.id)

    log.warning(
        "V4 similarity cleanup guild=%s offender=%s threshold=%.0f%% deleted=%d failed_channels=%d",
        guild.id, offender_id, SPAM_SIMILARITY_THRESHOLD * 100,
        deleted_total, failed_total
    )

# ---------- SERVER DEFEND / LOCKDOWN ----------
async def activate_defend(guild: discord.Guild, reason: str = "Manual /deffend"):
    changed = 0
    failed = 0
    defend_active.add(guild.id)

    channels = []
    for channel in guild.channels:
        if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            channels.append(channel)

    for channel in channels:
        try:
            overwrite = channel.overwrites_for(guild.default_role)

            existing = db.execute(
                "SELECT 1 FROM lockdown_backup WHERE guild_id = ? AND channel_id = ?",
                (guild.id, channel.id)
            ).fetchone()

            if existing is None:
                old_send = overwrite.send_messages
                old_threads = overwrite.send_messages_in_threads
                db.execute(
                    """INSERT INTO lockdown_backup
                       (guild_id, channel_id, send_messages, send_messages_in_threads)
                       VALUES (?, ?, ?, ?)""",
                    (
                        guild.id,
                        channel.id,
                        None if old_send is None else int(old_send),
                        None if old_threads is None else int(old_threads)
                    )
                )

            overwrite.send_messages = False
            overwrite.send_messages_in_threads = False

            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason=f"VETENT JR DEFEND: {reason}"
            )
            changed += 1
        except discord.Forbidden:
            failed += 1
            log.warning("Missing permission to defend-lock channel %s", channel.id)
        except discord.HTTPException:
            failed += 1
            log.exception("Defend lockdown failed for channel %s", channel.id)

    db.commit()
    log.warning(
        "DEFEND LOCKDOWN in %s: %d locked, %d failed. Reason: %s",
        guild.name, changed, failed, reason
    )
    return changed, failed

# ---------- BLACKLIST ENFORCEMENT ----------
@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild

    if is_blacklisted(guild.id, member.id):
        try:
            await member.ban(
                reason="[VETENT JR V4.2] Blacklisted account attempted to rejoin",
                delete_message_seconds=0
            )
            log.warning("Re-banned blacklisted account %s in %s", member.id, guild.id)
        except discord.Forbidden:
            log.error("Cannot re-ban blacklisted account in guild %s", guild.id)
        except discord.HTTPException:
            log.exception("Re-ban failed")
        return

    now = time.time()
    arrivals = join_tracker[guild.id]
    arrivals.append((now, member.id))
    while arrivals and now - arrivals[0][0] > RAID_TIME_WINDOW:
        arrivals.popleft()

    raid_triggered_now = (
        len(arrivals) >= RAID_JOIN_LIMIT and guild.id not in raid_active
    )

    if raid_triggered_now:
        raid_active.add(guild.id)
        raid_key = (guild.id, "raid_detection")
        if raid_key not in action_locks:
            action_locks.add(raid_key)
            try:
                for _, joined_user_id in list(arrivals):
                    joined_member = guild.get_member(joined_user_id)
                    if (
                        joined_member is not None
                        and joined_member.bot
                        and joined_member.id != bot.user.id
                    ):
                        await permanent_ban(
                            guild,
                            joined_member,
                            "ANTI-BOT-RAID: bot joined during detected raid burst"
                        )

                try:
                    owner = guild.owner or await bot.fetch_user(guild.owner_id)
                    if owner:
                        await owner.send(
                            f"🛡️ **VETENT JR V4.2:** Phát hiện dấu hiệu RAID tại **{guild.name}**. "
                            "Bot không tự khóa kênh; các bot lạ tham gia trong đợt raid đã bị ban vĩnh viễn. "
                            "Quản trị viên có thể dùng `/deffend` để khóa toàn bộ kênh chat."
                        )
                except discord.HTTPException:
                    log.exception("Could not notify owner about raid detection")
            finally:
                action_locks.discard(raid_key)

    if (
        member.bot
        and member.id != bot.user.id
        and guild.id in raid_active
        and not is_blacklisted(guild.id, member.id)
    ):
        await permanent_ban(
            guild,
            member,
            "ANTI-BOT-RAID: bot joined during active raid detection"
        )
        return

@bot.event
async def on_member_unban(guild: discord.Guild, user: discord.User):
    if not is_blacklisted(guild.id, user.id):
        return

    await asyncio.sleep(1.0)
    try:
        await guild.ban(
            user,
            reason="[VETENT JR V4.2] Automatic re-ban: persistent blacklist",
            delete_message_seconds=0
        )
        log.warning("Automatically re-banned %s in %s", user.id, guild.id)
    except discord.Forbidden:
        log.error("Cannot auto-reban %s in %s", user.id, guild.id)
    except discord.HTTPException:
        log.exception("Auto-reban failed")

# ---------- ANTI-NUKE: ONE UNAUTHORIZED DELETE = PERMANENT BAN ----------
async def get_matching_audit_actor(
    guild: discord.Guild,
    action: discord.AuditLogAction,
    target_id: int
):
    for attempt in range(AUDIT_RETRIES):
        try:
            async for entry in guild.audit_logs(limit=8, action=action):
                target = entry.target
                actor = entry.user
                if (
                    target is not None
                    and actor is not None
                    and getattr(target, "id", None) == target_id
                    and (discord.utils.utcnow() - entry.created_at).total_seconds() < 20
                ):
                    return actor
        except discord.Forbidden:
            log.error("Missing View Audit Log permission in %s", guild.name)
            return None
        except discord.HTTPException:
            log.exception("Audit log query failed")
        await asyncio.sleep(AUDIT_RETRY_DELAY)
    return None

async def inspect_destructive_action(
    guild: discord.Guild,
    action: discord.AuditLogAction,
    target_id: int,
    action_name: str,
    permission_key: str
):
    actor = await get_matching_audit_actor(guild, action, target_id)
    if actor is None:
        log.error(
            "Could not identify actor for %s in %s; no automatic ban issued",
            action_name, guild.name
        )
        return

    if actor.id == bot.user.id or is_protected_identity(guild, actor.id):
        return

    try:
        member = guild.get_member(actor.id) or await guild.fetch_member(actor.id)
    except discord.NotFound:
        await permanent_ban(
            guild, actor,
            f"Phá hoại trái phép: {action_name} (người thực hiện đã rời server)"
        )
        return
    except discord.HTTPException:
        log.exception("Could not fetch audit actor %s", actor.id)
        return

    if not has_required_management_role(member, permission_key):
        await permanent_ban(
            guild,
            actor,
            f"ANTI-NUKE V3: {action_name} trái phép (chỉ 1 lần)"
        )
    else:
        log.info(
            "Authorized management action: %s by %s in %s",
            action_name, actor, guild.name
        )

@bot.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    await inspect_destructive_action(
        channel.guild,
        discord.AuditLogAction.channel_delete,
        channel.id,
        "XÓA KÊNH",
        "channel_delete"
    )

@bot.event
async def on_guild_role_delete(role: discord.Role):
    await inspect_destructive_action(
        role.guild,
        discord.AuditLogAction.role_delete,
        role.id,
        "XÓA ROLE",
        "role_delete"
    )

# ---------- QUÉT LỆNH RAID / SPAM ----------
async def delete_quietly(message: discord.Message):
    try:
        await message.delete()
    except (discord.Forbidden, discord.HTTPException):
        log.warning("Cannot delete message %s", message.id)

async def scan_commands(message: discord.Message) -> bool:
    """True nếu tin nhắn là lệnh raid/spam và đã bị xử lý."""
    guild = message.guild
    author = message.author
    if author.id in GLOBAL_WHITELIST_IDS:
        return False

    # 1) Tin nhắn do bot trả lời slash command (kể cả app cài vào tài khoản cá nhân)
    interaction = getattr(message, "interaction", None)
    if interaction is not None:
        word = find_blocked_command(interaction.name)
        if word is None or is_protected_identity(guild, interaction.user.id):
            return False
        reason = f"Dùng lệnh bị cấm /{interaction.name} (từ khóa: {word})"
        await delete_quietly(message)
        await permanent_ban(guild, interaction.user, f"ANTI-RAID-COMMAND: {reason}")
        # Ban luôn con bot đã chạy lệnh. Webhook thường không ban được.
        if author.bot:
            await permanent_ban(guild, author, f"ANTI-RAID-COMMAND: {reason}")
        return True

    # 2) Lệnh gõ bằng chữ: !nuke, ?spam, .raid ...
    match = re.match(r"^[!?.$;/\\-]([A-Za-z_-]{3,30})(?:\s|$)", (message.content or "").strip())
    if match is None or is_protected_identity(guild, author.id):
        return False
    word = find_blocked_command(match.group(1))
    if word is None:
        return False
    reason = f"ANTI-RAID-COMMAND: gõ lệnh bị cấm (từ khóa: {word})"

    # Bot không thể bị timeout nên vẫn ban như cũ.
    if author.bot:
        await delete_quietly(message)
        await permanent_ban(guild, author, reason)
        return True

    # Người có quyền quản lý (trực tiếp hoặc qua role) được bỏ qua.
    if has_management_permission(author):
        return False

    await delete_quietly(message)
    try:
        await author.timeout(TEXT_COMMAND_TIMEOUT, reason=f"[VETENT JR] {reason}")
    except (AttributeError, discord.Forbidden, discord.HTTPException):
        log.error(
            "Cannot timeout %s in %s (need Moderate Members and a higher bot role)",
            author.id, guild.name
        )
        return True
    log.warning("[%s] TIMEOUT 24h: %s (%s) | %s", guild.name, author, author.id, reason)
    try:
        await message.channel.send(
            f"⛔ {author.mention} bị hạn chế 24 giờ vì nhắn lệnh bị cấm.",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=True
            )
        )
    except discord.HTTPException:
        log.warning("Cannot announce timeout in channel %s", message.channel.id)
    return True

async def handle_game(message: discord.Message):
    key = (message.guild.id, message.author.id)
    now = time.monotonic()
    if now - game_reply_times.get(key, float("-inf")) < GAME_REPLY_INTERVAL:
        return
    game_reply_times[key] = now
    reply = play_game(
        message.guild.id, message.author.id, message.content.strip(), time.time()
    )
    try:
        await message.reply(
            reply,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none()
        )
    except discord.HTTPException:
        try:
            await message.channel.send(
                reply, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.warning("Cannot reply to game command in channel %s", message.channel.id)

async def reward_chat(message: discord.Message):
    result = add_xp(message.guild.id, message.author.id, time.time())
    if result is None:
        return
    level, reward = result
    try:
        await message.channel.send(
            f"🎉 {message.author.mention} đã lên **level {level}** và nhận "
            f"**{reward:,} {CURRENCY}**!",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=True
            )
        )
    except discord.HTTPException:
        log.warning("Cannot send level-up message in channel %s", message.channel.id)

# ---------- V4.2 AUTONOMOUS ANTI-SPAM / ANTI-BOT-SPAM ----------
@bot.event
async def on_message(message: discord.Message):
    if message.guild is None or message.author.id == getattr(bot.user, "id", None):
        return

    guild = message.guild
    author = message.author
    content = (message.content or "").strip()

    # Quét lệnh trước, vì bot được whitelist mới được bỏ qua.
    if await scan_commands(message):
        return

    # Lệnh game của bot không tính là spam hay raid.
    if not author.bot and GAME_COMMAND_RE.match(content):
        await handle_game(message)
        return

    if is_protected_identity(guild, author.id):
        if not author.bot:
            await reward_chat(message)
            await bot.process_commands(message)
        return

    # Xóa ngay tin nhắn tag hàng loạt nhưng KHÔNG return sớm,
    # để tiếp tục cộng dồn vào bộ đếm spam và ban vĩnh viễn bot/người vi phạm.
    is_mass_mention = message.mention_everyone or len(message.mentions) >= 5
    if is_mass_mention:
        try:
            await message.delete()
        except discord.Forbidden:
            log.warning("Cannot delete mass-mention message %s", message.id)
        except discord.HTTPException:
            log.exception("Could not delete mass-mention message %s", message.id)

    is_lag_text = bool(re.search(r"╳⃟{3,}", content)) or len(content) > 1200
    if is_lag_text:
        try:
            await message.delete()
        except (discord.Forbidden, discord.HTTPException):
            pass
        await permanent_ban(
            guild, author,
            "Gửi ký tự gây lag / tin nhắn quá dài",
            spam_content=content
        )
        return

    tracker = bot_message_tracker if author.bot else message_tracker
    key = (guild.id, author.id)
    history = tracker[key]
    now = time.time()

    tracked_text = content if content else "[EMBED_OR_ATTACHMENT]"
    history.append((now, tracked_text, message.id, message.channel.id))
    while history and now - history[0][0] > max(SPAM_TIME_WINDOW, SIMILAR_SPAM_WINDOW):
        history.popleft()

    recent = [
        item for item in history
        if now - item[0] <= SIMILAR_SPAM_WINDOW and item[1]
    ]

    similar_samples = []
    for item in recent:
        if not any(
            calculate_similarity(item[1], sample) >= SPAM_SIMILARITY_THRESHOLD
            for sample in similar_samples
        ):
            similar_samples.append(item[1])

    if similar_samples:
        largest_cluster = []
        for sample in similar_samples:
            cluster = [
                item for item in recent
                if calculate_similarity(item[1], sample) >= SPAM_SIMILARITY_THRESHOLD
            ]
            if len(cluster) > len(largest_cluster):
                largest_cluster = cluster
    else:
        largest_cluster = []

    rapid = [
        item for item in history
        if now - item[0] <= SPAM_TIME_WINDOW
    ]

    similarity_trigger = len(largest_cluster) >= SIMILAR_SPAM_COUNT
    flood_trigger = len(rapid) >= SPAM_MSG_LIMIT

    if similarity_trigger or flood_trigger:
        refs = list(dict.fromkeys(
            (item[3], item[2]) for item in (
                largest_cluster if similarity_trigger else rapid
            )
        ))
        sample = max(
            (item[1] for item in (largest_cluster if similarity_trigger else rapid) if item[1] != "[EMBED_OR_ATTACHMENT]"),
            key=len,
            default=""
        )
        history.clear()

        reason = (
            f"ANTI-BOT-SPAM: {len(largest_cluster)} tin nhắn tương tự "
            f"(ngưỡng {SPAM_SIMILARITY_THRESHOLD:.0%})"
            if author.bot and similarity_trigger else
            f"ANTI-SPAM: {len(largest_cluster)} tin nhắn tương tự "
            f"(ngưỡng {SPAM_SIMILARITY_THRESHOLD:.0%})"
            if similarity_trigger else
            f"ANTI-BOT-FLOOD: {len(rapid)} tin nhắn trong {SPAM_TIME_WINDOW:g} giây"
            if author.bot else
            f"FLOOD: {len(rapid)} tin nhắn trong {SPAM_TIME_WINDOW:g} giây"
        )

        await permanent_ban(
            guild,
            author,
            reason,
            spam_content=sample if sample else None,
            spam_message_refs=refs
        )
        return

    if not author.bot:
        if not is_mass_mention:
            await reward_chat(message)
        await bot.process_commands(message)

# ---------- ANTI-INVITE FLOOD (PRESERVED FROM V1) ----------
invite_tracker = defaultdict(deque)

@bot.event
async def on_invite_create(invite: discord.Invite):
    guild = invite.guild
    if guild is None or invite.inviter is None:
        return
    actor = invite.inviter
    if is_protected_identity(guild, actor.id):
        return

    now = time.time()
    key = (guild.id, actor.id)
    history = invite_tracker[key]
    history.append(now)
    while history and now - history[0] > 10.0:
        history.popleft()

    if len(history) >= 3:
        history.clear()
        log.warning(
            "Invite creation burst observed (no ban): guild=%s actor=%s",
            guild.id, actor.id
        )

# ---------- MANUAL LOCKDOWN: SLASH COMMANDS ----------
@bot.tree.command(
    name="deffend",
    description="Khóa các phòng chat để bảo vệ server khi bị RAID."
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def deffend(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Lệnh này chỉ dùng được trong server.",
            ephemeral=True
        )
        return

    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    changed, failed = await activate_defend(
        interaction.guild,
        reason=f"/deffend by {interaction.user}"
    )
    await interaction.followup.send(
        f"🛡️ **DEFEND đã kích hoạt.** Đã khóa {changed} phòng chat; "
        f"{failed} phòng gặp lỗi quyền. Người dùng thường không thể gửi tin "
        "hoặc tạo bài trong thread. Dùng `/undeffend` để khôi phục quyền cũ.",
        ephemeral=True
    )

async def restore_defend(guild: discord.Guild, reason: str = "Manual /undeffend"):
    rows = db.execute(
        """SELECT channel_id, send_messages, send_messages_in_threads
           FROM lockdown_backup WHERE guild_id = ?""",
        (guild.id,)
    ).fetchall()

    restored = 0
    failed = 0
    restored_channel_ids = []

    for channel_id, old_send, old_threads in rows:
        channel = guild.get_channel(channel_id)
        if channel is None:
            continue

        try:
            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = None if old_send is None else bool(old_send)
            overwrite.send_messages_in_threads = (
                None if old_threads is None else bool(old_threads)
            )
            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason=f"VETENT JR UNDEFEND: {reason}"
            )
            restored += 1
            restored_channel_ids.append(channel_id)
        except discord.Forbidden:
            failed += 1
            log.warning("Missing permission to restore channel %s", channel_id)
        except discord.HTTPException:
            failed += 1
            log.exception("Undeffend restore failed for channel %s", channel_id)

    for channel_id in restored_channel_ids:
        db.execute(
            "DELETE FROM lockdown_backup WHERE guild_id = ? AND channel_id = ?",
            (guild.id, channel_id)
        )
    db.commit()

    remaining = db.execute(
        "SELECT 1 FROM lockdown_backup WHERE guild_id = ? LIMIT 1",
        (guild.id,)
    ).fetchone()

    if remaining is None:
        defend_active.discard(guild.id)
        raid_active.discard(guild.id)

    return restored, failed

@bot.tree.command(
    name="undeffend",
    description="Khôi phục quyền chat đã lưu trước khi dùng /deffend."
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def undeffend(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Lệnh này chỉ dùng được trong server.",
            ephemeral=True
        )
        return

    if (
        not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    restored, failed = await restore_defend(
        interaction.guild,
        reason=f"/undeffend by {interaction.user}"
    )
    await interaction.followup.send(
        f"🔓 **UNDEFEND đã thực hiện.** Đã khôi phục {restored} phòng; "
        f"{failed} phòng chưa khôi phục được. "
        "Các quyền trước khi /deffend được phục hồi từ bản sao lưu.",
        ephemeral=True
    )

# ---------- SLASH COMMAND: /destroy (TÙY CHỌN MỤC QUÉT & BẢO VỆ TIN GHIM) ----------
@bot.tree.command(
    name="destroy",
    description="Xóa tin nhắn trùng lặp giống nhau từ 70% trở lên theo kênh hoặc danh mục chọn sẵn."
)
@app_commands.describe(
    target="Chọn kênh hoặc danh mục muốn quét (bỏ trống = quét toàn server, luôn bỏ qua tin đã ghim)"
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def destroy_cmd(
    interaction: discord.Interaction,
    target: discord.abc.GuildChannel = None
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "Lệnh này chỉ dùng được trong server.",
            ephemeral=True
        )
        return

    if (
        not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    if isinstance(target, discord.CategoryChannel):
        channels = [
            c for c in target.channels
            if isinstance(c, discord.TextChannel)
        ]
        scope_text = f"danh mục **{target.name}**"
    elif isinstance(target, discord.ForumChannel):
        channels = list(target.threads)
        scope_text = f"kênh {target.mention}"
    elif isinstance(target, (discord.TextChannel, discord.Thread)):
        channels = [target]
        scope_text = f"kênh {target.mention}"
    else:
        channels = list(interaction.guild.text_channels)
        channels.extend(
            thread for thread in interaction.guild.threads
            if thread not in channels
        )
        scope_text = "**toàn bộ server**"

    deleted_total = 0
    failed_channels = 0

    for channel in channels:
        try:
            seen_samples = []
            to_delete = []
            async for msg in channel.history(limit=PURGE_LIMIT_PER_CHANNEL):
                if msg.pinned:
                    continue
                txt = (msg.content or "").strip()
                if len(txt) < 3:
                    continue
                if any(calculate_similarity(txt, sample) >= 0.70 for sample in seen_samples):
                    to_delete.append(msg)
                else:
                    seen_samples.append(txt)

            for i in range(0, len(to_delete), 100):
                batch = to_delete[i:i + 100]
                if len(batch) == 1:
                    await batch[0].delete()
                    deleted_total += 1
                else:
                    await channel.delete_messages(batch)
                    deleted_total += len(batch)
                await asyncio.sleep(0.3)
        except (discord.Forbidden, discord.HTTPException):
            failed_channels += 1
            log.warning("Failed scanning/deleting duplicates in channel %s", channel.id)

    await interaction.followup.send(
        f"🧹 **DESTROY hoàn tất!** Đã xóa **{deleted_total}** tin nhắn trùng lặp (giống ≥70%) "
        f"trong {scope_text} (luôn giữ nguyên tin đã ghim; {failed_channels} kênh bỏ qua do thiếu quyền).",
        ephemeral=True
    )

# ---------- /pac ----------
@bot.tree.command(name="pac", description="Gửi thông báo role của server (Admin).")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.cooldown(1, 60.0, key=lambda i: i.guild_id)
async def pac_cmd(interaction: discord.Interaction):
    if (
        not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    try:
        await interaction.channel.send(
            PAC_ANNOUNCEMENT,
            allowed_mentions=discord.AllowedMentions(everyone=True)
        )
    except discord.HTTPException:
        await interaction.followup.send("❌ Bot không gửi được tin ở kênh này.", ephemeral=True)
        return
    await interaction.followup.send("✅ Đã gửi thông báo.", ephemeral=True)

@pac_cmd.error
async def pac_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CommandOnCooldown):
        await interaction.response.send_message(
            f"⏳ Chờ {int(error.retry_after) + 1} giây rồi dùng lại.", ephemeral=True
        )
    else:
        log.exception("/pac failed", exc_info=error)

# ---------- /paccon ----------
PACCON_AMOUNT = 5000

@bot.tree.command(name="paccon", description="Cộng 5000 pacpacpac (Admin).")
@app_commands.describe(member="Người nhận (bỏ trống = chính bạn)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def paccon_cmd(interaction: discord.Interaction, member: discord.Member = None):
    if (
        not isinstance(interaction.user, discord.Member)
        or not interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Bạn cần quyền Administrator để dùng lệnh này.", ephemeral=True
        )
        return

    target = member or interaction.user
    if target.bot:
        await interaction.response.send_message(
            "Không thể cộng tiền cho bot.", ephemeral=True
        )
        return

    balance = get_profile(interaction.guild.id, target.id)["balance"] + PACCON_AMOUNT
    update_profile(interaction.guild.id, target.id, balance=balance)
    log.info("/paccon: %s gave %d to %s", interaction.user.id, PACCON_AMOUNT, target.id)
    await interaction.response.send_message(
        f"💰 Đã cộng **{PACCON_AMOUNT:,} {CURRENCY}** cho {target.mention}. "
        f"Số dư: {balance:,}.",
        ephemeral=True
    )

# ---------- MINI GAME DẠNG SLASH ----------
active_mine_games = {}

def mine_multiplier(safe_picks: int) -> float:
    """Hệ số có house edge; ô an toàn đầu tiên trả 1.40x như ảnh mẫu."""
    probability = 1.0
    for i in range(safe_picks):
        probability *= (6 - i) / (9 - i)
    return 0.9333333333333333 / probability


class MinesGameView(discord.ui.View):
    def __init__(self, guild_id: int, user_id: int, bet: int, mines: set[int]):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.user_id = user_id
        self.bet = bet
        self.mines = mines
        self.revealed = set()
        self.safe_picks = 0
        self.finished = False
        self.message = None
        self._build_buttons()

    def _build_buttons(self):
        for index in range(9):
            button = discord.ui.Button(
                label="?",
                style=discord.ButtonStyle.secondary,
                row=index // 3,
                custom_id=f"pacmine:{self.user_id}:{index}"
            )
            button.callback = self._make_pick_callback(index)
            self.add_item(button)

        self.cash_button = discord.ui.Button(
            label="💵 Pac Out",
            style=discord.ButtonStyle.success,
            row=3,
            disabled=True,
            custom_id=f"pacmine:{self.user_id}:cash"
        )
        self.cash_button.callback = self.cash_out
        self.add_item(self.cash_button)

    def _make_pick_callback(self, index: int):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.user_id:
                await interaction.response.send_message(
                    "❌ Đây không phải ván Mines của bạn.", ephemeral=True
                )
                return
            if self.finished or index in self.revealed:
                await interaction.response.send_message(
                    "Ô này đã được chọn rồi.", ephemeral=True
                )
                return

            self.revealed.add(index)
            button = next(
                item for item in self.children
                if isinstance(item, discord.ui.Button)
                and item.custom_id == f"pacmine:{self.user_id}:{index}"
            )

            if index in self.mines:
                button.label = "💣"
                button.style = discord.ButtonStyle.danger
                self.finished = True
                self._reveal_board()
                for item in self.children:
                    item.disabled = True
                active_mine_games.pop((self.guild_id, self.user_id), None)
                balance = get_profile(self.guild_id, self.user_id)["balance"]
                embed = discord.Embed(
                    title="💥 BOOM! Bạn đã trúng mìn",
                    description=(
                        f"Bạn thua **{self.bet:,} {CURRENCY}**.\n"
                        f"Số dư còn lại: **{balance:,} {CURRENCY}**."
                    ),
                    color=discord.Color.red()
                )
                await interaction.response.edit_message(embed=embed, view=self)
                self.stop()
                return

            self.safe_picks += 1
            button.label = "💎"
            button.style = discord.ButtonStyle.success
            multiplier = mine_multiplier(self.safe_picks)
            payout = int(self.bet * multiplier)
            self.cash_button.label = f"💵 Pac Out {payout:,}"
            self.cash_button.disabled = False

            if self.safe_picks >= 6:
                await self._settle(payout)
                for item in self.children:
                    item.disabled = True
                active_mine_games.pop((self.guild_id, self.user_id), None)
                embed = self._result_embed(
                    f"🏆 Bạn đã mở hết 6 ô an toàn và nhận **{payout:,} {CURRENCY}**!"
                )
                await interaction.response.edit_message(embed=embed, view=self)
                self.stop()
                return

            embed = self._game_embed()
            await interaction.response.edit_message(embed=embed, view=self)

        return callback

    def _game_embed(self):
        multiplier = mine_multiplier(self.safe_picks) if self.safe_picks else 0
        cashout = int(self.bet * multiplier) if self.safe_picks else 0
        next_multiplier = mine_multiplier(self.safe_picks + 1)
        next_payout = int(self.bet * next_multiplier)
        return discord.Embed(
            title="💣 Mines",
            description=(
                f"**Bet:** `{self.bet:,}`\n"
                f"**Mines:** `3`\n"
                f"**Pac Out:** `{cashout:,}` (`{multiplier:.2f}x`)\n"
                f"**Next:** `{next_payout:,}` (`{next_multiplier:.2f}x`)\n\n"
                f"Chọn ô để tìm đá quý. Trúng mìn là mất tiền cược."
            ),
            color=discord.Color.blurple()
        )

    def _result_embed(self, message: str):
        balance = get_profile(self.guild_id, self.user_id)["balance"]
        return discord.Embed(
            title="💣 Mines — Kết quả",
            description=f"{message}\nSố dư: **{balance:,} {CURRENCY}**.",
            color=discord.Color.green()
        )

    def _reveal_board(self):
        for item in self.children:
            if not isinstance(item, discord.ui.Button):
                continue
            if item.custom_id == f"pacmine:{self.user_id}:cash":
                continue
            index = int(item.custom_id.rsplit(":", 1)[1])
            if index in self.mines:
                item.label = "💣"
                item.style = discord.ButtonStyle.danger
            elif index not in self.revealed:
                item.label = "💎"
                item.style = discord.ButtonStyle.success

    async def _settle(self, payout: int):
        self.finished = True
        profile = get_profile(self.guild_id, self.user_id)
        update_profile(
            self.guild_id, self.user_id,
            balance=profile["balance"] + payout
        )

    async def cash_out(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "❌ Đây không phải ván Mines của bạn.", ephemeral=True
            )
            return
        if self.finished:
            await interaction.response.send_message("Ván này đã kết thúc.", ephemeral=True)
            return
        if self.safe_picks == 0:
            await interaction.response.send_message(
                "Bạn cần mở ít nhất 1 ô an toàn trước khi Pac Out.", ephemeral=True
            )
            return

        payout = int(self.bet * mine_multiplier(self.safe_picks))
        await self._settle(payout)
        active_mine_games.pop((self.guild_id, self.user_id), None)
        self._reveal_board()
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            embed=self._result_embed(
                f"💰 Bạn đã Pac Out và nhận **{payout:,} {CURRENCY}** "
                f"(`{mine_multiplier(self.safe_picks):.2f}x`)."
            ),
            view=self
        )
        self.stop()

    async def on_timeout(self):
        if self.finished:
            return
        # Tự chốt ván khi hết giờ: chưa mở ô nào thì hoàn cược,
        # đã mở ô an toàn thì nhận đúng giá trị Pac Out hiện tại.
        multiplier = mine_multiplier(self.safe_picks) if self.safe_picks else 1.0
        payout = int(self.bet * multiplier)
        await self._settle(payout)
        active_mine_games.pop((self.guild_id, self.user_id), None)
        self._reveal_board()
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    embed=self._result_embed(
                        f"⌛ Hết thời gian. Tự động Pac Out: **{payout:,} {CURRENCY}**."
                    ),
                    view=self
                )
            except discord.HTTPException:
                pass


@bot.tree.command(name="paccf", description="Tung đồng xu cược pacpacpac.")
@app_commands.describe(amount="Số tiền cược hoặc all", side="heads = ngửa, tails = sấp")
@app_commands.guild_only()
async def paccf_cmd(
    interaction: discord.Interaction,
    amount: str,
    side: Literal["heads", "tails"] = "heads"
):
    profile = get_profile(interaction.guild.id, interaction.user.id)
    balance = profile["balance"]
    amount_text = amount.strip().lower()
    if amount_text == "all":
        bet = min(balance, CF_MAX_BET)
    elif amount_text.isdigit():
        bet = int(amount_text)
    else:
        await interaction.response.send_message(
            "❌ Số tiền cược phải là số nguyên hoặc `all`.", ephemeral=True
        )
        return

    if bet <= 0 or bet > balance:
        await interaction.response.send_message(
            f"❌ Không đủ tiền. Số dư: {balance:,} {CURRENCY}.", ephemeral=True
        )
        return
    if bet > CF_MAX_BET:
        await interaction.response.send_message(
            f"❌ Cược tối đa {CF_MAX_BET:,} {CURRENCY}.", ephemeral=True
        )
        return

    wait = CF_COOLDOWN - (time.time() - profile["last_cf"])
    if wait > 0:
        await interaction.response.send_message(
            f"⏳ Chờ {int(wait) + 1} giây nữa.", ephemeral=True
        )
        return

    result = random.choice(("heads", "tails"))
    won = result == side
    new_balance = balance + bet if won else balance - bet
    update_profile(
        interaction.guild.id, interaction.user.id,
        balance=new_balance, last_cf=time.time()
    )
    result_text = "Heads 🪙" if result == "heads" else "Tails 🪙"
    choice_text = "Heads" if side == "heads" else "Tails"
    embed = discord.Embed(
        title="🪙 Coin Flip",
        description=(
            f"**{interaction.user.display_name}** cược **{bet:,} {CURRENCY}** "
            f"và chọn **{choice_text}**.\n\n"
            f"Đồng xu đang xoay... {result_text}\n"
            f"{'🎉 Bạn thắng +' + format(bet, ',') if won else '💸 Bạn thua ' + format(bet, ',')} "
            f"{CURRENCY}.\n"
            f"**Số dư:** {new_balance:,} {CURRENCY}"
        ),
        color=discord.Color.green() if won else discord.Color.red()
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="pacmine", description="Chơi Mines 3x3 với 3 quả mìn.")
@app_commands.describe(amount="Số tiền cược")
@app_commands.guild_only()
async def pacmine_cmd(interaction: discord.Interaction, amount: app_commands.Range[int, 1, CF_MAX_BET]):
    guild_id = interaction.guild.id
    user_id = interaction.user.id
    key = (guild_id, user_id)
    if key in active_mine_games:
        await interaction.response.send_message(
            "⏳ Bạn đang có một ván Mines chưa kết thúc.", ephemeral=True
        )
        return

    profile = get_profile(guild_id, user_id)
    balance = profile["balance"]
    if amount > balance:
        await interaction.response.send_message(
            f"❌ Không đủ tiền. Số dư: {balance:,} {CURRENCY}.", ephemeral=True
        )
        return

    wait = MINE_COOLDOWN - (time.time() - profile["last_mine"])
    if wait > 0:
        await interaction.response.send_message(
            f"⏳ Chờ {int(wait) + 1} giây nữa mới chơi tiếp được.", ephemeral=True
        )
        return

    update_profile(
        guild_id, user_id,
        balance=balance - amount, last_mine=time.time()
    )
    view = MinesGameView(guild_id, user_id, amount, set(random.sample(range(9), 3)))
    active_mine_games[key] = view
    await interaction.response.send_message(embed=view._game_embed(), view=view)
    view.message = await interaction.original_response()


@bot.tree.command(name="pacstreamer", description="Xem số dư pacpacpac.")
@app_commands.guild_only()
async def pacstreamer_cmd(interaction: discord.Interaction):
    balance = get_profile(interaction.guild.id, interaction.user.id)["balance"]
    await interaction.response.send_message(
        f"💰 Bạn đang có **{balance:,} {CURRENCY}**.",
        allowed_mentions=discord.AllowedMentions.none()
    )

# ---------- ADMIN COMMANDS ----------
@bot.command()
@commands.guild_only()
async def help(ctx: commands.Context):
    embed = discord.Embed(
        title="🛡️ VETENT JR V4.2 - AUTONOMOUS SECURITY",
        description="Autonomous Anti-Nuke | Similarity Anti-Spam | Raid Command Scanner | Anti-Bot Spam/Raid | Persistent Blacklist",
        color=discord.Color.blue()
    )
    embed.add_field(name="/deffend", value="Khóa phòng chat để phòng chống RAID (Admin)", inline=False)
    embed.add_field(name="/undeffend", value="Khôi phục quyền chat đã lưu trước /deffend (Admin)", inline=False)
    embed.add_field(name="/destroy [target]", value="Xóa tin nhắn trùng lặp ≥70% theo kênh/danh mục chọn sẵn (Admin)", inline=False)
    embed.add_field(name="/pac", value="Gửi thông báo role, tag @everyone (Admin)", inline=False)
    embed.add_field(name="/paccon [member]", value=f"Cộng 5000 {CURRENCY} (Admin)", inline=False)
    embed.add_field(name="/paccf, /pacmine, /pacstreamer", value="Coin Flip, Mines 3×3 và xem số dư (mọi người)", inline=False)
    embed.add_field(name="pac help", value=f"Mini game và level, tiền ảo {CURRENCY}", inline=False)
    embed.add_field(name="!unblacklist <ID>", value="Gỡ blacklist và ban (Chủ server)", inline=False)
    embed.add_field(name="!blacklist", value="Xem số ID đang bị blacklist", inline=False)
    await ctx.send(embed=embed)

@bot.command()
@commands.guild_only()
async def blacklist(ctx: commands.Context):
    if ctx.author.id != ctx.guild.owner_id:
        return
    rows = get_blacklist(ctx.guild.id)
    await ctx.send(f"📛 Server đang có **{len(rows)}** ID trong blacklist.")

@bot.command()
@commands.guild_only()
async def unblacklist(ctx: commands.Context, user_id: int):
    if ctx.author.id != ctx.guild.owner_id:
        await ctx.reply("Chỉ chủ server mới được gỡ blacklist.")
        return

    remove_blacklist(ctx.guild.id, user_id)
    try:
        user = await bot.fetch_user(user_id)
        await ctx.guild.unban(user, reason="Server owner removed persistent blacklist")
        await ctx.send(f"✅ Đã gỡ ban và xóa `{user_id}` khỏi blacklist.")
    except discord.NotFound:
        await ctx.send(f"✅ Đã xóa `{user_id}` khỏi blacklist (không có ban hiện tại).")
    except discord.Forbidden:
        await ctx.send("❌ Bot không có quyền gỡ ban.")
    except discord.HTTPException:
        log.exception("Unblacklist command failed")
        await ctx.send("❌ Discord API gặp lỗi khi gỡ ban.")

@bot.event
async def on_command_error(ctx: commands.Context, error: Exception):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ Bạn không có quyền sử dụng lệnh này.")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("❌ Thiếu tham số. Kiểm tra `!help`.")
    elif isinstance(error, commands.CommandNotFound):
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
