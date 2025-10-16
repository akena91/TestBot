import re
import sqlite3
import logging
from datetime import datetime, time as time_module, timedelta
from zoneinfo import ZoneInfo

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatPermissions,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.error import TelegramError

# ────────────────────────────────────────────────
# CONFIGURATION
# ────────────────────────────────────────────────
LOG_FILE_PATH         = "bot_combined.log"
MAIN_BOT_TOKEN        = "7970167243:AAE564iX_jCUmecXjHseBW7XKUtu4eB9afQ"
ADMIN_IDS             = [5042646110]
GROUP_ID              = -1002400210112
MIN_MESSAGES_REQUIRED = 10
GUESS_START_TIME      = time_module(3, 15)
GUESS_END_TIME        = time_module(22, 00)
istanbul_tz           = ZoneInfo("Europe/Istanbul")
MEDIA_LIMIT_PER_DAY   = 3  # per-user daily media limit
EXEMPT_MEDIA_CHAT_IDS = [-1002446577074]

DATABASES = {
    "invitations": "WXinvitations.db",
    "guesses":     "WXguesses.db",
    "regex_rules": "WXregex_rules2.db",
    "prices":      "WXprices.db",
    "messages":    "WXmessages.db",
    "members":     "WXmembers.db",
    "media":       "WXmedia.db",
}

# ────────────────────────────────────────────────
# LOGGING
# ────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.DEBUG,
    handlers=[logging.FileHandler(LOG_FILE_PATH), logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

# ────────────────────────────────────────────────
# GLOBAL STATE
# ────────────────────────────────────────────────
guess_event_open = True

# ────────────────────────────────────────────────
# DATABASE INITIALISATION
# ────────────────────────────────────────────────
def init_databases() -> None:
    ddl = {
        "invitations": """
            CREATE TABLE IF NOT EXISTS group_link (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                link        TEXT UNIQUE,
                user_id     INTEGER,
                used        BOOLEAN DEFAULT 0,
                first_name  TEXT,
                last_name   TEXT,
                username    TEXT
            )
        """,
        "guesses": """
            CREATE TABLE IF NOT EXISTS user_guesses (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id   INTEGER,
                username  TEXT,
                name      TEXT,
                guess     REAL,
                timestamp TEXT
            )
        """,
        "regex_rules": """
            CREATE TABLE IF NOT EXISTS rules (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern       TEXT UNIQUE,
                mute_duration TEXT
            )
        """,
        "prices": """
            CREATE TABLE IF NOT EXISTS btc_prices (
                date  TEXT PRIMARY KEY,
                price REAL
            )
        """,
        "messages": """
            CREATE TABLE IF NOT EXISTS cumulative_messages (
                user_id       INTEGER PRIMARY KEY,
                message_count INTEGER DEFAULT 0,
                last_valid    TEXT,
                username      TEXT,
                name          TEXT
            )
        """,
        "members": """
            CREATE TABLE IF NOT EXISTS group_members (
                user_id    INTEGER PRIMARY KEY,
                join_time  TEXT,
                username   TEXT,
                first_name TEXT,
                last_name  TEXT
            )
        """,
        "media": """
            CREATE TABLE IF NOT EXISTS daily_media (
                user_id INTEGER,
                date    TEXT,
                count   INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, date)
            )
        """,
    }
    for name, sql in ddl.items():
        with sqlite3.connect(DATABASES[name]) as conn:
            conn.execute(sql)
        logger.debug("Initialised %s DB", name)

    # Extra table in the members DB: who started the bot in private
    with sqlite3.connect(DATABASES["members"]) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_starters (
                user_id    INTEGER PRIMARY KEY,
                first_seen TEXT,
                username   TEXT,
                name       TEXT
            )
        """)
        conn.commit()
    logger.debug("Initialised bot_starters table")

# ────────────────────────────────────────────────
# HELPERS
# ────────────────────────────────────────────────
def parse_number(num: str) -> float:
    num = num.replace(".", "").replace(",", ".")
    try:
        return float(num)
    except ValueError:
        return 0.0

def parse_mute_duration(s: str) -> int:
    m = re.fullmatch(r"(\d+)([hmd])", s.strip().lower())
    if not m:
        return 180
    v, u = int(m.group(1)), m.group(2)
    return v * {"h":3600,"m":60,"d":86400}[u]

def get_user_message_count(uid: int) -> int:
    with sqlite3.connect(DATABASES["messages"]) as conn:
        row = conn.execute(
            "SELECT message_count FROM cumulative_messages WHERE user_id=?", (uid,)
        ).fetchone()
    return row[0] if row else 0

def parse_date_arg(s: str) -> str:
    try:
        if "." in s:
            return datetime.strptime(s, "%d.%m.%Y").date().isoformat()
        else:
            return datetime.fromisoformat(s).date().isoformat()
    except Exception:
        return ""

def _find_member_by_username(username: str):
    uname = username.lstrip("@").lower()
    with sqlite3.connect(DATABASES["members"]) as conn:
        row = conn.execute(
            "SELECT user_id, first_name, last_name FROM group_members WHERE LOWER(username)=? LIMIT 1",
            (uname,)
        ).fetchone()
    if row:
        uid, fn, ln = row
        full_name = (fn or "") + ((" " + ln) if ln else "")
        return uid, full_name.strip() or None
    return None, None

# ────────────────────────────────────────────────
# MEMBER TRACKING
# ────────────────────────────────────────────────
async def track_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != GROUP_ID:
        return
    now = datetime.now(istanbul_tz).isoformat()
    for u in update.message.new_chat_members or []:
        if u.id == context.bot.id:
            continue
        with sqlite3.connect(DATABASES["members"]) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO group_members VALUES (?,?,?,?,?)",
                (u.id, now, u.username, u.first_name, u.last_name),
            )
        logger.debug("Tracked new member %s", u.id)

def is_new_user(uid: int) -> bool:
    with sqlite3.connect(DATABASES["members"]) as conn:
        row = conn.execute(
            "SELECT join_time FROM group_members WHERE user_id=?", (uid,)
        ).fetchone()
    if not row:
        return True
    joined = datetime.fromisoformat(row[0]).replace(tzinfo=istanbul_tz)
    return (datetime.now(istanbul_tz) - joined) < timedelta(hours=1)

# ────────────────────────────────────────────────
# FORWARDED MESSAGES
# ────────────────────────────────────────────────
async def handle_forwarded_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != GROUP_ID:
        return
    user = update.message.from_user
    if user.id in ADMIN_IDS:
        return
    if not (
        update.message.forward_from
        or update.message.forward_from_chat
        or update.message.forward_sender_name
    ):
        return
    if is_new_user(user.id):
        try:
            await update.message.delete()
            until = datetime.now(istanbul_tz) + timedelta(minutes=3)
            await context.bot.restrict_chat_member(
                GROUP_ID,
                user.id,
                ChatPermissions(can_send_messages=False),
                until_date=until
            )
            logger.debug("Muted forwarded new user %s", user.id)
        except Exception as e:
            logger.error("Mute/delete failed: %s", e)

# ────────────────────────────────────────────────
# MESSAGE COUNTER (robust after daily reset)
# ────────────────────────────────────────────────
async def message_counter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != GROUP_ID:
        return
    text = update.message.text or ""
    if len(text) < 20:
        return

    user = update.message.from_user
    now = datetime.now(istanbul_tz)

    with sqlite3.connect(DATABASES["messages"]) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT message_count, last_valid FROM cumulative_messages WHERE user_id=?",
            (user.id,)
        )
        row = cur.fetchone()

        if row is None:
            # First time we see this user: insert new row
            cur.execute(
                "INSERT INTO cumulative_messages (user_id, message_count, last_valid, username, name) "
                "VALUES (?,?,?,?,?)",
                (user.id, 1, now.isoformat(), user.username, user.full_name),
            )
        else:
            msg_count, last_valid = row[0], row[1]

            # Parse last_valid; if missing/invalid, treat as far in the past
            if last_valid:
                try:
                    last = datetime.fromisoformat(last_valid)
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=istanbul_tz)
                    else:
                        last = last.astimezone(istanbul_tz)
                except Exception:
                    last = now - timedelta(seconds=31)
            else:
                last = now - timedelta(seconds=31)

            # Enforce 30s spacing between valid messages
            if (now - last).total_seconds() < 30:
                return

            cur.execute(
                "UPDATE cumulative_messages "
                "SET message_count=?, last_valid=?, username=?, name=? WHERE user_id=?",
                ((msg_count or 0) + 1, now.isoformat(), user.username, user.full_name, user.id),
            )

        conn.commit()
    logger.debug("Counted message for %s", user.id)


# ────────────────────────────────────────────────
# DAILY RESETS (23:00 TSI) — make last_valid very old instead of NULL
# ────────────────────────────────────────────────
async def reset_message_counts(context: ContextTypes.DEFAULT_TYPE):
    try:
        with sqlite3.connect(DATABASES["messages"]) as conn:
            # Set last_valid to an old timestamp so the next message passes the 30s check
            conn.execute(
                "UPDATE cumulative_messages SET message_count=0, last_valid=?",
                ("1970-01-01T00:00:00",)
            )
            conn.commit()

        # Also reset daily media counters
        with sqlite3.connect(DATABASES["media"]) as conn:
            conn.execute("DELETE FROM daily_media")
            conn.commit()

        logger.info("Daily reset at 23:00 TSI: message counts reset and last_valid backdated.")
    except Exception as e:
        logger.error("Daily reset failed: %s", e)


# ────────────────────────────────────────────────
# 20:00 TSI REMINDER: DM starters who haven't guessed yet today
# ────────────────────────────────────────────────
async def remind_missing_guesses(context: ContextTypes.DEFAULT_TYPE):
    today_iso = datetime.now(istanbul_tz).date().isoformat()
    try:
        with sqlite3.connect(DATABASES["members"]) as mconn:
            starters = mconn.execute("SELECT user_id, username, name FROM bot_starters").fetchall()
        if not starters:
            return

        with sqlite3.connect(DATABASES["guesses"]) as gconn:
            for uid, uname, name in starters:
                row = gconn.execute(
                    "SELECT 1 FROM user_guesses WHERE user_id=? AND DATE(timestamp)=? LIMIT 1",
                    (uid, today_iso)
                ).fetchone()
                if row:
                    continue  # already guessed today

                # Send DM reminder
                mention = f"@{uname}" if uname else (name or "dostum")
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("Sen de tahmin et", url="https://t.me/WeexEtkBot?start=start")
                ]])
                try:
                    await context.bot.send_message(
                        chat_id=uid,
                        text=(
                            f"Hatırlatma {mention}: Bugün henüz tahmin yapmadınız.\n"
                            f"⏰ Son saat: 22:00 (TSİ)\n"
                            f"📌 Format: `BTC 98.200` veya `BTC 0,007`\n"
                            f"ℹ️ Tahmin hakkı için {MIN_MESSAGES_REQUIRED} geçerli mesaj şartı vardır."
                        ),
                        reply_markup=kb,
                        parse_mode="Markdown"
                    )
                except Exception as e:
                    # User might have blocked the bot since starting; ignore.
                    logger.debug("DM failed for %s: %s", uid, e)
    except Exception as e:
        logger.error("Reminder job failed: %s", e)

# ────────────────────────────────────────────────
# /start COMMAND & BUTTONS
# ────────────────────────────────────────────────
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("Davet Linki", callback_data="get_invite_link"),
        InlineKeyboardButton("Tahmin Yap",   callback_data="make_a_guess"),
    ]])
    await update.message.reply_text("✨ Weex'e hoş geldiniz!", reply_markup=kb)
    logger.debug("Sent start keyboard to %s", update.effective_user.id)

    # Record private starters so we can DM them later
    if update.effective_chat.type == "private":
        u = update.effective_user
        with sqlite3.connect(DATABASES["members"]) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO bot_starters (user_id, first_seen, username, name) VALUES (?,?,?,?)",
                (u.id, datetime.now(istanbul_tz).isoformat(), u.username, u.full_name)
            )
            conn.commit()
        logger.debug("Recorded bot starter %s", u.id)

# ────────────────────────────────────────────────
# INVITE HANDLER (callback)
# ────────────────────────────────────────────────
async def _handle_invite_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query   = update.callback_query
    user    = query.from_user
    chat_id = query.message.chat.id

    logger.debug("⚡ INVITE callback fired – data=%r", query.data)
    await query.answer()

    try:
        with sqlite3.connect(DATABASES["invitations"]) as conn:
            cur = conn.cursor()
            cur.execute("SELECT link FROM group_link WHERE user_id=?", (user.id,))
            if row := cur.fetchone():
                await context.bot.send_message(chat_id=chat_id, text=f"Mevcut linkiniz:\n{row[0]}")
                return

            cur.execute("SELECT id, link FROM group_link WHERE used=0 LIMIT 1")
            if row := cur.fetchone():
                conn.execute(
                    "UPDATE group_link SET used=1, user_id=?, first_name=?, last_name=?, username=? WHERE id=?",
                    (user.id, user.first_name, user.last_name, user.username, row[0]),
                )
                conn.commit()
                await context.bot.send_message(chat_id=chat_id, text=f"Yeni linkiniz:\n{row[1]}")
                return

        await context.bot.send_message(chat_id=chat_id, text="Şu an davet linki yok.")
    except TelegramError as e:
        logger.error("Error in invite callback: %s", e)
        await query.answer(text="Bir hata oluştu.", show_alert=True)

# ────────────────────────────────────────────────
# /link COMMAND (group only)
# ────────────────────────────────────────────────
async def link_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != GROUP_ID:
        await update.message.reply_text("Komut sadece grupta.")
        return
    user   = update.message.from_user
    expire = datetime.now(istanbul_tz) + timedelta(days=30)
    inv    = await context.bot.create_chat_invite_link(
        GROUP_ID,
        name=f"by{user.id}",
        expire_date=expire,
        member_limit=5
    )
    with sqlite3.connect(DATABASES["invitations"]) as conn:
        conn.execute(
            "INSERT INTO group_link (link,user_id,first_name,last_name,username,used) VALUES (?,?,?,?,?,0)",
            (inv.invite_link, user.id, user.first_name, user.last_name, user.username)
        )
    await context.bot.send_message(user.id, f"🔗 {inv.invite_link}\nSüre: {expire:%Y-%m-%d %H:%M}")
    await update.message.reply_text("Davet özelden gönderildi.")
    logger.debug("Created new invite link for %s", user.id)

# ────────────────────────────────────────────────
# GUESS REQUEST (callback)
# ────────────────────────────────────────────────
async def _handle_guess_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query   = update.callback_query
    user    = query.from_user
    chat_id = query.message.chat.id

    logger.debug("⚡ GUESS callback fired – data=%r", query.data)
    await query.answer()

    cnt = get_user_message_count(user.id)
    if cnt < MIN_MESSAGES_REQUIRED:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"En az 20 karakterden oluşan ve 30 saniye aralıklarla {MIN_MESSAGES_REQUIRED} mesaj atarak tahmin hakkı kazanabilirsiniz.  (Şu an {cnt})"
        )
        return

    await context.bot.send_message(
        chat_id=chat_id,
        text="Tahmininizi 'BTC 98.200' veya 'BTC 0,007' biçiminde yazın."
    )

# ────────────────────────────────────────────────
# GUESS HANDLER FOR TEXT (expects 'BTC 111.111')
# ────────────────────────────────────────────────
async def handle_guess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global guess_event_open
    if not guess_event_open:
        return
    user = update.message.from_user
    text = (update.message.text or "").strip()
    now  = datetime.now(istanbul_tz)

    if not (GUESS_START_TIME <= now.time() < GUESS_END_TIME):
        return await update.message.reply_text("Gece saat 3:15 ila akşam 22.00 arasında tahmin yapılabilir.")
    if get_user_message_count(user.id) < MIN_MESSAGES_REQUIRED:
        return await update.message.reply_text(f"Önce {MIN_MESSAGES_REQUIRED} geçerli mesaj atmalısınız.")

    if not re.fullmatch(r"(?i)^BTC\s+(?:\d{1,3}(?:\.\d{3})*|0,\d+)$", text):
        return await update.message.reply_text("Format hatası. Örn: BTC 98.200 veya BTC 0,007")

    number_part = re.sub(r"(?i)^BTC\s+", "", text)
    value = parse_number(number_part)

    today_iso = now.date().isoformat()
    with sqlite3.connect(DATABASES["guesses"]) as conn:
        row = conn.execute(
            "SELECT guess FROM user_guesses WHERE user_id=? AND DATE(timestamp)=?",
            (user.id, today_iso)
        ).fetchone()
    if row:
        return await update.message.reply_text(f"Bugünkü tahmininiz: {row[0]}")

    with sqlite3.connect(DATABASES["guesses"]) as conn:
        conn.execute(
            "INSERT INTO user_guesses (user_id,username,name,guess,timestamp) VALUES (?,?,?,?,?)",
            (user.id, user.username, user.full_name, value, now.isoformat()),
        )
        conn.commit()

    await update.message.reply_text("✅ Tahmin kaydedildi!")
    mention = f"@{user.username}" if user.username else user.full_name
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("Sen de tahmin et", url="https://t.me/WeexEtkBot?start=start")
    ]])
    await context.bot.send_message(chat_id=GROUP_ID, text=f"{mention} tahminini yaptı.", reply_markup=kb)

# ────────────────────────────────────────────────
# REGEX ENFORCER
# ────────────────────────────────────────────────
async def regex_enforcer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != GROUP_ID or update.message.from_user.id in ADMIN_IDS:
        return
    with sqlite3.connect(DATABASES["regex_rules"]) as conn:
        rules = conn.execute("SELECT pattern,mute_duration FROM rules").fetchall()
    for pattern, dur in rules:
        if re.search(pattern, update.message.text or "", re.IGNORECASE):
            try:
                await update.message.delete()
                until = datetime.now(istanbul_tz) + timedelta(seconds=parse_mute_duration(dur))
                await context.bot.restrict_chat_member(
                    GROUP_ID,
                    update.message.from_user.id,
                    ChatPermissions(can_send_messages=False),
                    until_date=until
                )
            except Exception as e:
                logger.error("Failed to delete/mute: %s", e)
            break

# ────────────────────────────────────────────────
# ADMIN DECORATOR & COMMANDS
# ────────────────────────────────────────────────
def admin_only(fn):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id not in ADMIN_IDS:
            await update.message.reply_text("Yetkiniz yok.")
            return
        return await fn(update, context)
    return wrapper

@admin_only
async def startg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global guess_event_open
    guess_event_open = True
    await update.message.reply_text("Tahmin etkinliği AÇILDI.")

@admin_only
async def stopg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global guess_event_open
    guess_event_open = False
    await update.message.reply_text("Tahmin etkinliği KAPATILDI.")

@admin_only
async def add_rule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) != 2:
        return await update.message.reply_text("Kullanım: /addrule <pattern> <mute_duration örn. 10m>")
    pattern, dur = args
    with sqlite3.connect(DATABASES["regex_rules"]) as conn:
        try:
            conn.execute("INSERT INTO rules (pattern, mute_duration) VALUES (?,?)", (pattern, dur))
            conn.commit()
            await update.message.reply_text(f"Yeni kural eklendi: `{pattern}` [{dur}]", parse_mode="Markdown")
        except sqlite3.IntegrityError:
            await update.message.reply_text("Bu pattern zaten var.")

@admin_only
async def delete_rule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) != 1:
        return await update.message.reply_text("Kullanım: /deleterule <rule_id>")
    rid = args[0]
    with sqlite3.connect(DATABASES["regex_rules"]) as conn:
        cur = conn.execute("DELETE FROM rules WHERE id=?", (rid,))
        if cur.rowcount:
            conn.commit()
            await update.message.reply_text(f"Kural {rid} silindi.")
        else:
            await update.message.reply_text("Kural bulunamadı.")

@admin_only
async def list_rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DATABASES["regex_rules"]) as conn:
        rows = conn.execute("SELECT id, pattern, mute_duration FROM rules").fetchall()
    if not rows:
        return await update.message.reply_text("Hiç kural eklenmemiş.")
    text = "\n".join(f"{r[0]}. `{r[1]}` — {r[2]}" for r in rows)
    await update.message.reply_text(text, parse_mode="Markdown")

@admin_only
async def add_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) != 1:
        return await update.message.reply_text("Kullanım: /addlink <invite_link>")
    link = args[0]
    with sqlite3.connect(DATABASES["invitations"]) as conn:
        try:
            conn.execute("INSERT INTO group_link (link, used) VALUES (?,0)", (link,))
            conn.commit()
            await update.message.reply_text("Link havuza eklendi.")
        except sqlite3.IntegrityError:
            await update.message.reply_text("Bu link zaten var.")

@admin_only
async def inviters(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DATABASES["invitations"]) as conn:
        rows = conn.execute(
            "SELECT username, first_name, COUNT(*) FROM group_link WHERE used=1 GROUP BY user_id"
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Henüz kimse davet etmedi.")
    lines = []
    for username, first_name, cnt in rows:
        who = f"@{username}" if username else first_name
        lines.append(f"{who}: {cnt}")
    await update.message.reply_text("\n".join(lines))

@admin_only
async def get_guesses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    date_arg = context.args[0] if context.args else ""
    date_iso = parse_date_arg(date_arg) if date_arg else datetime.now(istanbul_tz).date().isoformat()
    if not date_iso:
        return await update.message.reply_text("Tarih formatı: DD.MM.YYYY veya YYYY-MM-DD")
    with sqlite3.connect(DATABASES["guesses"]) as conn:
        rows = conn.execute(
            "SELECT username, name, guess, timestamp FROM user_guesses WHERE DATE(timestamp)=?",
            (date_iso,)
        ).fetchall()
    if not rows:
        return await update.message.reply_text(f"{date_iso} için tahmin bulunamadı.")
    text = "\n".join(f"{('@'+u) if u else n}: {g}" for u, n, g, t in rows)
    await update.message.reply_text(text)

@admin_only
async def setprice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) != 2:
        return await update.message.reply_text("Kullanım: /setprice <DD.MM.YYYY> <price>")
    date_iso = parse_date_arg(args[0])
    price = parse_number(args[1])
    if not date_iso:
        return await(update.message.reply_text("Tarih formatı: DD.MM.YYYY veya YYYY-MM-DD"))
    with sqlite3.connect(DATABASES["prices"]) as conn:
        conn.execute("INSERT OR REPLACE INTO btc_prices (date, price) VALUES (?,?)", (date_iso, price))
        conn.commit()
    await(update.message.reply_text(f"{date_iso} için fiyat ayarlandı: {price}"))

@admin_only
async def find_closest_guess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    date_arg = context.args[0] if context.args else ""
    date_iso = parse_date_arg(date_arg) if date_arg else datetime.now(istanbul_tz).date().isoformat()
    if not date_iso:
        return await(update.message.reply_text("Tarih formatı: DD.MM.YYYY veya YYYY-MM-DD"))
    with sqlite3.connect(DATABASES["prices"]) as conn:
        p = conn.execute("SELECT price FROM btc_prices WHERE date=?", (date_iso,)).fetchone()
    if not p:
        return await update.message.reply_text(f"{date_iso} için fiyat bulunamadı.")
    actual = p[0]
    with sqlite3.connect(DATABASES["guesses"]) as conn:
        rows = conn.execute(
            "SELECT username, name, guess FROM user_guesses WHERE DATE(timestamp)=?", (date_iso,)
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Tahmin bulunamadı.")
    closest = min(rows, key=lambda x: abs(x[2] - actual))
    uname, name, g = closest
    who = f"@{uname}" if uname else name
    diff = abs(g - actual)
    await update.message.reply_text(f"En yakın tahmin: {who} — {g} (Fark: {diff:.3f})")

# /tablo private-only
async def leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Bu komut sadece botla özel sohbetten kullanılabilir. Lütfen bana özelden /tablo yazın.")
        return

    date_arg = context.args[0] if context.args else ""
    date_iso = parse_date_arg(date_arg) if date_arg else datetime.now(istanbul_tz).date().isoformat()
    if not date_iso:
        return await(update.message.reply_text("Tarih formatı: DD.MM.YYYY veya YYYY-MM-DD"))
    with sqlite3.connect(DATABASES["prices"]) as conn:
        p = conn.execute("SELECT price FROM btc_prices WHERE date=?", (date_iso,)).fetchone()
    if not p:
        return await(update.message.reply_text(f"{date_iso} için fiyat bulunamadı."))
    actual = p[0]
    with sqlite3.connect(DATABASES["guesses"]) as conn:
        rows = conn.execute(
            "SELECT username, name, guess FROM user_guesses WHERE DATE(timestamp)=?", (date_iso,)
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Tahmin bulunamadı.")
    ranked = sorted(rows, key=lambda x: abs(x[2] - actual))
    out = []
    for i, (u, n, g) in enumerate(ranked, 1):
        who = f"@{u}" if u else n
        diff = abs(g - actual)
        out.append(f"{i}. {who}: {g} (Fark: {diff:.3f})")
    await update.message.reply_text("\n".join(out))

@admin_only
async def history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        return await update.message.reply_text("Kullanım: /history <username>")
    target = context.args[0].lstrip("@")
    with sqlite3.connect(DATABASES["guesses"]) as conn:
        rows = conn.execute(
            "SELECT DATE(timestamp), guess FROM user_guesses WHERE username=?", (target,)
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Kayıt bulunamadı.")
    text = "\n".join(f"{d}: {g}" for d, g in rows)
    await update.message.reply_text(text)

@admin_only
async def messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DATABASES["messages"]) as conn:
        rows = conn.execute("SELECT username, name, message_count FROM cumulative_messages").fetchall()
    if not rows:
        return await update.message.reply_text("Mesaj kaydı bulunamadı.")
    text = "\n".join(f"{('@'+u) if u else n}: {c}" for u, n, c in rows)
    await update.message.reply_text(text)

@admin_only
async def messagesr(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DATABASES["messages"]) as conn:
        rows = conn.execute(
            "SELECT username, name, message_count FROM cumulative_messages ORDER BY message_count DESC"
        ).fetchall()
    if not rows:
        return await update.message.reply_text("Mesaj kaydı bulunamadı.")
    text = "\n".join(f"{i+1}. {('@'+u) if u else n}: {c}" for i, (u, n, c) in enumerate(rows))
    await update.message.reply_text(text)

# ────────────────────────────────────────────────
# ADMIN: MANUAL GUESS DELETE / ADD
# ────────────────────────────────────────────────
@admin_only
async def del_guess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 2:
        return await update.message.reply_text("Kullanım: /del <username> <tarih (DD.MM.YYYY veya YYYY-MM-DD)>")
    username, date_arg = context.args
    date_iso = parse_date_arg(date_arg)
    if not date_iso:
        return await update.message.reply_text("Tarih formatı: DD.MM.YYYY veya YYYY-MM-DD")

    uname = username.lstrip("@")
    with sqlite3.connect(DATABASES["guesses"]) as conn:
        cur = conn.execute(
            "DELETE FROM user_guesses WHERE username=? AND DATE(timestamp)=?",
            (uname, date_iso)
        )
        affected = cur.rowcount
        conn.commit()
    if affected:
        await update.message.reply_text(f"{date_iso} tarihi için @{uname} tahmini silindi. (Silinen: {affected})")
    else:
        await update.message.reply_text(f"{date_iso} için @{uname} tahmini bulunamadı.")

@admin_only
async def add_guess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 3:
        return await update.message.reply_text("Kullanım: /add <username> <tarih> <değer>  Örn: /add ali_weex 2025-09-14 98.200")
    username, date_arg, value_arg = context.args
    date_iso = parse_date_arg(date_arg)
    if not date_iso:
        return await update.message.reply_text("Tarih formatı: DD.MM.YYYY veya YYYY-MM-DD")
    if not re.fullmatch(r"(?:\d{1,3}(?:\.\d{3})*|0,\d+)", value_arg):
        return await update.message.reply_text("Değer formatı hatalı. Örn: 98.200 veya 0,007")

    value = parse_number(value_arg)
    uid, full_name = _find_member_by_username(username)
    uname = username.lstrip("@")

    dt_local = datetime.fromisoformat(date_iso).replace(
        hour=12, minute=0, second=0, microsecond=0
    ).replace(tzinfo=istanbul_tz)
    ts = dt_local.isoformat()

    with sqlite3.connect(DATABASES["guesses"]) as conn:
        conn.execute(
            "DELETE FROM user_guesses WHERE username=? AND DATE(timestamp)=?",
            (uname, date_iso)
        )
        conn.execute(
            "INSERT INTO user_guesses (user_id, username, name, guess, timestamp) VALUES (?,?,?,?,?)",
            (uid if uid is not None else -1, uname, full_name if full_name else uname, value, ts)
        )
        conn.commit()
    await update.message.reply_text(f"✅ @{uname} için {date_iso} tarihine {value} değeri eklendi/yenilendi.")

# ────────────────────────────────────────────────
# MEDIA LIMIT GUARD (photos, GIFs, videos, stickers, video notes, image/video docs)
# ────────────────────────────────────────────────
def _is_image_document(update: Update) -> bool:
    doc = update.message.document
    return bool(doc and doc.mime_type and doc.mime_type.startswith("image/"))

def _is_video_document(update: Update) -> bool:
    doc = update.message.document
    return bool(doc and doc.mime_type and doc.mime_type.startswith("video/"))

async def media_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allow each user to send only 1 media per day in the group (admins exempt; channels exempt)."""
    chat = update.effective_chat
    if not chat:
        return

    # NEW: never enforce in channels (e.g., announcement channels)
    if getattr(chat, "type", None) == "channel":
        return

    # NEW: optional per-chat exemptions
    if chat.id in EXEMPT_MEDIA_CHAT_IDS:
        return

    # We only enforce in your main group
    if chat.id != GROUP_ID:
        return

    msg = update.message
    if not msg:
        return

    # Admins are exempt
    if msg.from_user and msg.from_user.id in ADMIN_IDS:
        return

    is_photo      = bool(msg.photo)
    is_gif        = bool(msg.animation)   # GIF-like animations
    is_video      = bool(msg.video)
    is_sticker    = bool(msg.sticker)
    is_video_note = bool(msg.video_note)
    is_img_doc    = _is_image_document(update)
    is_vid_doc    = _is_video_document(update)

    is_media = any([is_photo, is_gif, is_video, is_sticker, is_video_note, is_img_doc, is_vid_doc])
    if not is_media:
        return

    today = datetime.now(istanbul_tz).date().isoformat()
    uid = msg.from_user.id

    with sqlite3.connect(DATABASES["media"]) as conn:
        row = conn.execute(
            "SELECT count FROM daily_media WHERE user_id=? AND date=?",
            (uid, today)
        ).fetchone()

        if row and row[0] >= MEDIA_LIMIT_PER_DAY:
            try:
                await msg.delete()
                try:
                    await context.bot.send_message(
                        chat_id=uid,
                        text="Günde sadece 1 medya (fotoğraf/GIF/video/sticker) gönderebilirsiniz. Sonraki medyanız silindi."
                    )
                except Exception:
                    pass
                logger.debug("Deleted extra media from user %s on %s", uid, today)
            except Exception as e:
                logger.error("Failed to delete media over limit: %s", e)
            return
        else:
            if row:
                conn.execute(
                    "UPDATE daily_media SET count=? WHERE user_id=? AND date=?",
                    (row[0] + 1, uid, today)
                )
            else:
                conn.execute(
                    "INSERT INTO daily_media (user_id, date, count) VALUES (?,?,1)",
                    (uid, today)
                )
            conn.commit()
            logger.debug("Counted media for user %s on %s", uid, today)



# ────────────────────────────────────────────────
# MAIN
# ────────────────────────────────────────────────
def main() -> None:
    init_databases()
    app = ApplicationBuilder().token(MAIN_BOT_TOKEN).build()

    # Schedule daily resets and reminders
    app.job_queue.run_daily(reset_message_counts, time=time_module(2, 33, tzinfo=istanbul_tz), name="reset_counts_tsi")
    app.job_queue.run_daily(remind_missing_guesses, time=time_module(20, 0, tzinfo=istanbul_tz), name="guess_reminder_tsi")

    # user commands & callbacks
    app.add_handler(CommandHandler("start", start_command))

    # Callbacks
    app.add_handler(CallbackQueryHandler(_handle_invite_request, pattern="^get_invite_link$"), group=0)
    app.add_handler(CallbackQueryHandler(_handle_guess_request,  pattern="^make_a_guess$"),   group=0)

    app.add_handler(CommandHandler("link", link_command))

    # Media guard FIRST (group=0) so it can delete before other handlers act
    app.add_handler(MessageHandler(filters.Chat(GROUP_ID), media_guard), group=0)

    # moderation & tracking
    app.add_handler(MessageHandler(filters.Chat(GROUP_ID)&filters.TEXT&~filters.COMMAND,
                                   regex_enforcer), group=1)
    app.add_handler(MessageHandler(filters.Chat(GROUP_ID)&filters.TEXT&~filters.COMMAND,
                                   message_counter), group=2)
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS,
                                   track_new_members))
    app.add_handler(MessageHandler(filters.FORWARDED&filters.Chat(GROUP_ID),
                                   handle_forwarded_messages))

    # Guess text handler — require "BTC <number>" (private or group)
    app.add_handler(
        MessageHandler(
            (filters.Chat(GROUP_ID) | filters.ChatType.PRIVATE) & filters.Regex(r"(?i)^BTC\s+[\d.,]+$"),
            handle_guess
        ),
        group=3
    )

    # admin commands
    app.add_handler(CommandHandler("startg",      startg))
    app.add_handler(CommandHandler("stopg",       stopg))
    app.add_handler(CommandHandler("addrule",     add_rule))
    app.add_handler(CommandHandler("deleterule",  delete_rule))
    app.add_handler(CommandHandler("listrules",   list_rules))
    app.add_handler(CommandHandler("addlink",     add_link))
    app.add_handler(CommandHandler("inviters",    inviters))
    app.add_handler(CommandHandler("getguesses",  get_guesses))
    app.add_handler(CommandHandler("setprice",    setprice))
    app.add_handler(CommandHandler("closest",     find_closest_guess))
    app.add_handler(CommandHandler("tablo",       leaderboard))
    app.add_handler(CommandHandler("history",     history))
    app.add_handler(CommandHandler("messages",    messages))
    app.add_handler(CommandHandler("messagesr",   messagesr))

    # new admin: manual guess ops
    app.add_handler(CommandHandler("del",  del_guess))
    app.add_handler(CommandHandler("add",  add_guess))

    # run polling
    app.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=True,
    )

if __name__ == "__main__":
    main()
