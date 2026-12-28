import re as _re  # local alias to avoid clashing with the module-level `re` used below
import re
import asyncio
from telegram import Update
from telegram.constants import ParseMode, ChatAction
from telegram.error import BadRequest
from telegram.ext import ContextTypes
from telegram.ext import CommandHandler
import os

from app.database.db import SessionLocal, get_or_create_user, save_message, get_recent_history
from app.bot.access_control import is_owner, is_allowed, record_allowed_user, allow_target, remove_target, allowed_list
from app.services.llm import get_reply, get_reply_with_image, get_reply_with_document
from app.services.media import transcribe_voice, extract_pdf_text

# ── User rate limiter ──────────────────────────────────────────────────────────
import time
from collections import defaultdict

_rate_limit_store: dict[str, list[float]] = defaultdict(list)
_RATE_LIMIT_MAX = 25        # max messages
_RATE_LIMIT_WINDOW = 3600   # per 3600 seconds (1 hour)


def _is_rate_limited(telegram_id: str) -> tuple[bool, int]:
    """
    Returns (is_limited, seconds_until_reset).
    Cleans up old timestamps on each call — no background thread needed.
    Owners (in OWNER_TELEGRAM_IDS) are always exempt.
    """
    from app.config import OWNER_TELEGRAM_IDS
    if telegram_id in OWNER_TELEGRAM_IDS:
        return False, 0

    now = time.time()
    window_start = now - _RATE_LIMIT_WINDOW

    # Prune timestamps outside the window
    _rate_limit_store[telegram_id] = [
        t for t in _rate_limit_store[telegram_id] if t > window_start
    ]

    if len(_rate_limit_store[telegram_id]) >= _RATE_LIMIT_MAX:
        oldest = min(_rate_limit_store[telegram_id])
        reset_in = int(oldest + _RATE_LIMIT_WINDOW - now)
        return True, max(reset_in, 1)

    _rate_limit_store[telegram_id].append(now)
    return False, 0


WELCOME_MESSAGE = (
    "Hey, I'm Atlas 👋 — your AI finance analyst, right here on Telegram.\n\n"
    "I can help you research companies, track markets, analyze financial news, set alerts "
    "and documents, and answer your finance questions.\n\n"
    "For a personalized experience, you can share your role, sectors you follow, "
    "watchlist or skip all these things and ask me a question directly.\n\n"
)



_AFFIRMATIVE_PATTERN = _re.compile(
    r"^\s*(yes|yeah|yep|yup|correct|right|that'?s right|exactly|"
    r"haan|han|sahi|sahi hai|bilkul)\s*[.!👍✅]*\s*$",
    _re.IGNORECASE,
)
_NEGATIVE_PATTERN = _re.compile(
    r"^\s*(no|nope|nah|wrong|not correct|incorrect|"
    r"nahi|nahin|galat)\s*[.!👎❌]*\s*$",
    _re.IGNORECASE,
)


def _is_affirmative(text: str) -> bool:
    return bool(_AFFIRMATIVE_PATTERN.match(text.strip()))


def _is_negative(text: str) -> bool:
    return bool(_NEGATIVE_PATTERN.match(text.strip()))


def build_profile_summary(user) -> str:
    """A short block appended to the system prompt so the LLM knows what it
    already knows about this user, and applies SEBI-compliant risk guardrails."""
    name_part = f"Name: {user.first_name}. " if user.first_name else ""
    sheets_part = "Google Sheets: connected. " if user.google_refresh_token else "Google Sheets: not connected. "

    if not user.onboarded:
        return f"USER PROFILE: {name_part}{sheets_part}Not onboarded yet. Keep answers general and invite them to complete their profile with /start."

    parts = [f"USER PROFILE: {name_part}{sheets_part}Onboarded."]
    
    # Existing fields
    if user.role:
        parts.append(f"Role: {user.role}.")
    if user.sectors:
        parts.append(f"Follows sectors: {user.sectors}.")
    if user.watchlist:
        parts.append(f"Watchlist: {user.watchlist}.")
    if user.briefing_time:
        parts.append(f"Preferred briefing time: {user.briefing_time}.")
        
    # NEW: Phase 1 Onboarding fields
    if user.intent:
        parts.append(f"Intent: {user.intent}.")
    if user.experience_level:
        parts.append(f"Experience: {user.experience_level}.")
    if user.investment_horizon:
        parts.append(f"Investment horizon: {user.investment_horizon}.")
    if user.primary_goal:
        parts.append(f"Goal: {user.primary_goal}.")
    if user.preferred_markets:                                      # ADD THIS
        parts.append(f"Preferred markets: {user.preferred_markets}.")  # ADD THIS
        
    risk = user.risk_profile
    if risk:
        parts.append(f"Risk Profile: {risk}.")
        
    summary = " ".join(parts)
    
    # --- SEBI GUARDRAILS ---
    if risk:
        summary += "\n\n=== DYNAMIC TAILORING & GUARDRAILS ===\n"
        if risk.lower() == "conservative":
            summary += "- SEBI GUARDRAIL (CONSERVATIVE): User has a CONSERVATIVE risk appetite. You MUST issue a clear risk warning BEFORE answering any questions about high-risk assets (Crypto, F&O/Options, Micro-caps). Emphasize capital preservation.\n"
        elif risk.lower() == "moderate":
            summary += "- SEBI GUARDRAIL (MODERATE): Balance growth with risk. Highlight downside risks alongside upside metrics.\n"
        elif risk.lower() == "aggressive":
            summary += "- SEBI GUARDRAIL (AGGRESSIVE): Accepts higher volatility. Provide deeper technicals but remind of stop-loss discipline.\n"

    # --- GOAL-BASED FRAMING ---
    goal = user.primary_goal
    horizon = user.investment_horizon
    if goal or horizon:
        summary += "\n=== GOAL-BASED FRAMING (apply to every response) ===\n"

        # Horizon-specific instruction
        if horizon == "< 1 year":
            summary += (
                "- SHORT-TERM HORIZON (<1 year): Prioritise liquidity, capital safety, and near-term catalysts. "
                "Avoid recommending illiquid or long-lock-up instruments. "
                "Flag high volatility as a real risk given the short window.\n"
            )
        elif horizon == "1–3 years":
            summary += (
                "- MEDIUM-TERM HORIZON (1-3 years): Balance between growth and stability. "
                "Suitable for large-cap equities, balanced mutual funds, and short-duration debt. "
                "Flag instruments with lock-ins longer than the user's horizon.\n"
            )
        elif horizon == "3-5 years":
            summary += (
                "- MEDIUM-LONG HORIZON (3-5 years): Can absorb moderate volatility. "
                "Diversified equity, SIPs, and sector plays are appropriate. "
                "Compounding effects should be highlighted when relevant.\n"
            )
        elif horizon in ("5+ years", "5+ Years"):
            summary += (
                "- LONG-TERM HORIZON (5+ years): Full compounding runway. "
                "Quality businesses, index exposure, and high-growth sectors are appropriate. "
                "Short-term price swings are noise — frame them as entry opportunities, not threats.\n"
            )

        # Goal-specific instruction
        if goal:
            g = goal.lower()
            if "car" in g or "purchase" in g or "house" in g or "wedding" in g or "buy" in g:
                summary += (
                    f"- GOAL ({goal}): This is a defined, time-bound purchase goal. "
                    "Prioritise capital preservation as the target date approaches. "
                    "Recommend SIPs or recurring deposits over volatile instruments. "
                    "Always factor in whether the user has enough time to recover from a drawdown before their target date.\n"
                )
            elif "retirement" in g:
                summary += (
                    f"- GOAL (Retirement): Long-duration goal requiring inflation-beating returns over time. "
                    "Recommend diversified equity + debt allocation. "
                    "Highlight the importance of regular review and not panic-selling during downturns.\n"
                )
            elif "income" in g or "regular" in g:
                summary += (
                    f"- GOAL (Regular income): User needs cash flow, not just capital appreciation. "
                    "Prioritise dividend-paying stocks, REITs, or debt instruments with regular payouts. "
                    "Avoid recommending growth stocks that don't pay dividends as primary holdings.\n"
                )
            elif "wealth" in g or "creation" in g or "appreciation" in g or "capital" in g:
                summary += (
                    f"- GOAL ({goal}): Long-term wealth building. "
                    "Quality equities, compounding, and SIPs are core strategies. "
                    "Frame every analysis through the lens of long-term value, not short-term price action.\n"
                )
            else:
                # Custom / freeform goal
                summary += (
                    f"- GOAL ({goal}): Always frame advice in the context of this specific goal. "
                    "Ask yourself: does this recommendation actually move the user closer to '{goal}'?\n"
                )

    return summary


# If you send a URL with underscores in it, Telegram will think you are trying to make the text italic, fail to parse it, and silently crash your bot.
def _to_telegram_markdown(text: str) -> str:
    """The LLM writes standard **bold** markdown with '* ' style bullets.
    Telegram's legacy Markdown mode uses single *bold*, and a '* ' bullet
    sitting right next to a converted *bold* span creates ambiguous/mismatched
    asterisk pairs that make Telegram reject the WHOLE message. Fix: convert
    bullet markers to a bullet character that can never collide with bold
    syntax, THEN convert **bold** -> *bold*.

    CRITICAL: also escape underscores. Telegram's legacy Markdown treats
    '_..._' as italic - any text with 2+ underscores (e.g. a URL with
    'client_id', 'redirect_uri' query params) gets its underscores silently
    STRIPPED when rendered, corrupting URLs and any other underscored text.
    Escaping every underscore as '\\_' makes Telegram render it as a literal
    underscore instead of treating it as formatting."""


    # (?m) — multiline mode. Makes ^ match the beginning of each line, not just the beginning of the whole string.
    # ^ — beginning of a line.
    # [\*\-] — matches ** either * or -.
    # [...] is a character class.
    # \* escapes *, because * normally has special regex meaning.
    # \- escapes -, since - has special meaning inside a character class.
    # \s+ — one or more whitespace characters (spaces, tabs, etc.).
    text = re.sub(r"(?m)^[\*\-]\s+", "• ", text)

    #  \*\* — matches literal **.
    # (.+?) — captures the content between the two ** markers.
    # . — any character except newline by default.
    # + — one or more characters.
    # ? — makes + non-greedy, so it captures as little as possible.
    # (...) — creates capture group 1.
    # \*\* — matches the closing literal **
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)

    text = text.replace("_", r"\_")
    return text


def _strip_markdown(text: str) -> str:
    """Last-resort plain-text fallback if Telegram still rejects the
    formatted version for some other reason - guarantees the user never sees
    raw asterisks, even if formatting itself doesn't render."""
    text = re.sub(r"(?m)^[\*\-]\s+", "• ", text)
    return text.replace("**", "").replace("*", "")


async def _send(update: Update, text: str):
    """Send with Markdown formatting, but never let a malformed-markdown edge
    case crash the bot or leak raw asterisks - fall back to clean plain text
    if Telegram's parser rejects the formatted version."""
    # print(f"[About to send - RAW, pre-formatting] {text!r}")
    formatted = _to_telegram_markdown(text)
    try:
        await update.message.reply_text(formatted, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        await update.message.reply_text(_strip_markdown(text))


async def _keep_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int, stop_event: asyncio.Event):
    """Telegram's 'typing...' indicator auto-expires after ~5 seconds, so we
    keep refreshing it in the background for as long as the bot is actually
    working on a reply - this is the fix for the 'is it even doing anything'
    silence during tool-calling round trips."""
    while not stop_event.is_set():
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


async def _require_owner(update: Update) -> bool:
    """
    Returns True if the current Telegram user is the owner.
    Otherwise sends a response and returns False.
    """

    if not is_owner(update):
        await update.effective_message.reply_text(
            "⛔️ Access Denied \n\n"
            "Only the owner/admin can manage access."
        )
        return False

    return True


async def _deny_if_not_allowed(update: Update) -> bool:
    # Access control temporarily disabled — open to all users
    return False

    # user = update.effective_user
    # if not user:
    #     return True
    # db = SessionLocal()
    # try:
    #     allowed = is_allowed(update, db)
    #     if allowed:
    #         record_allowed_user(db, update)
    #         return False
    # finally:
    #     db.close()
    # await update.effective_message.reply_text(
    #     "🔒 Access Denied: This is a invite-only financial bot.\n\n"
    #     "You must be explicitly invited by the admin to use it."
    # )
    # return True


async def allow_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_owner(update):
        return

    if not context.args:
        await update.effective_message.reply_text(
            "Usage: /allow @username"
        )
        return

    username = context.args[0].lstrip("@")

    db = SessionLocal()

    try:
        tid, username, added = await allow_target(db, context.bot, context.args[0])

        label = "@" + username if username else tid

        await update.effective_message.reply_text(
                    f"{label} is {'now allowed' if added else 'already allowed'} ✅"
                    + ("\nThey can use Atlas immediately — no redeploy needed." if added else "")
                )
        
    except Exception as exc:
        print(f"[allow_command] {type(exc).__name__}: {exc}")

        await update.effective_message.reply_text(
            "I couldn't update the access list right now."
        )
    finally:
        db.close()


async def remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_owner(update):
        return

    if not context.args:
        await update.effective_message.reply_text(
            "Usage: /remove @username"
        )
        return

    username = context.args[0].lstrip("@")

    db = SessionLocal()

    try:
        removed = await remove_target(db, context.bot, context.args[0])

        if removed:
            await update.effective_message.reply_text(
                f"@{username} has been removed 🚫"
            )
        else:
            await update.effective_message.reply_text(
                f"@{username} wasn't in the access list."
            )
    except Exception as exc:
        print(f"[remove_command] {type(exc).__name__}: {exc}")

        await update.effective_message.reply_text(
            "I couldn't update the access list right now."
        )
    finally:
        db.close()


async def allowed_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_owner(update):
        return

    db = SessionLocal()

    try:
        users = allowed_list(db)

        if not users:
            await update.effective_message.reply_text(
                "No additional users are currently allowed."
            )
            return

        lines = ["Allowed users:"]

        for user in users:
            username = user.username or "(no username)"
            lines.append(f"• @{username}")

        await update.effective_message.reply_text("\n".join(lines))

    finally:
        db.close()


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    username = "@" + user.username if user.username else "not set"
    await update.effective_message.reply_text(
        f"Your Telegram ID is: {user.id}\nUsername: {username}"
    )


async def myalerts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _deny_if_not_allowed(update):
        return
    from app.services.alert_engine import list_alerts

    telegram_id = str(update.effective_user.id)
    db = SessionLocal()
    try:
        alerts = list_alerts(db, telegram_id, active_only=True)
    finally:
        db.close()

    if not alerts:
        await update.effective_message.reply_text(
            "You don't have any active alerts. Just ask me to alert you on something, "
            "e.g. \"let me know if TCS drops 5%\"."
        )
        return

    lines = ["🔔 *Your Active Alerts*\n"]
    for a in alerts:
        # Build the alert description
        if a["alert_type"] in ("PERCENT_DROP", "PERCENT_GAIN") and a.get("baseline_price"):
                try:
                    desc = f"{a['alert_type']} {a['target_value']}% (from ₹{float(a['baseline_price']):,.2f})"
                except (ValueError, TypeError):
                    desc = f"{a['alert_type']} {a['target_value']}%"
                if a.get("baseline_date"):
                    desc += f" as of {a['baseline_date']}"
        else:
                desc = f"{a['alert_type']} {a['target_value']}"
        
        recurring_badge = " 🔄 *recurring*" if a.get("is_recurring") else ""
        lines.append(f"#{a['id']} — {a['ticker']}: {desc}{recurring_badge}")
        
    lines.append("\nAsk me to cancel any of these by number whenever you like.")
    await _send(update, "\n".join(lines))


# Maps common typos/variants → the correct command.
# Manual is better than fuzzy-string here: you know your own commands and
# the obvious ways users will mis-type them. Fuzzy scoring picks wrong
# matches (e.g. /alerts → /allowed via shared characters) while this
# approach is always deterministic and never surprising.
_COMMAND_ALIASES = {
    # /myalerts variants
    "alerts": "myalerts",
    "alert": "myalerts",
    "myalert": "myalerts",
    "setalert": "myalerts",
    "setalerts": "myalerts",
    "myalert": "myalerts",
    # /profile variants
    "profiles": "profile",
    "profle": "profile",
    "proile": "profile",
    "prifle": "profile",
    "prof": "profile",
    "myprofile": "profile",
    # /start variants
    "begin": "start",
    "setup": "start",
    "init": "start",
    "onboard": "start",
    # /allowed variants
    "allowlist": "allowed",
    "whitelist": "allowed",
    "users": "allowed",
    # /allow variants
    "adduser": "allow",
    "add": "allow",
    # /remove variants
    "delete": "remove",
    "ban": "remove",
    "revoke": "remove",
    # /id variants
    "myid": "id",
    "userid": "id",
    "chatid": "id",
}

# All registered bot commands - used to find the closest match when an
# unknown command is sent. Keep this in sync with what's registered in
# main.py and run_polling.py.
_KNOWN_COMMANDS = [
    "start", "profile", "myalerts", "id"
]


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles unrecognised commands. Looks up the alias map first for a
    confident suggestion, falls back to listing all commands if nothing
    matches — never stays silent."""
    if await _deny_if_not_allowed(update):
        return

    raw = (update.message.text or "").split()[0].lstrip("/").lower().strip()
    suggestion = _COMMAND_ALIASES.get(raw)

    if suggestion:
        await _send(update, f"Did you mean `/{suggestion}`?")
    else:
        cmds = ", ".join(f"`/{c}`" for c in _KNOWN_COMMANDS)
        await _send(
            update,
            f"I don't recognise `/{raw}`. Here are the commands that you can use: {cmds}"
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        if await _deny_if_not_allowed(update):
            return
        telegram_id = str(update.effective_user.id)
        first_name = update.effective_user.first_name

        db = SessionLocal()
        try:
            get_or_create_user(db, telegram_id, first_name)
            save_message(db, telegram_id, "assistant", WELCOME_MESSAGE)
        finally:
            db.close()

        await _send(update, WELCOME_MESSAGE)
    except Exception as exc:
        import traceback
        print(f"[start_command CRASH] {type(exc).__name__}: {exc}")
        traceback.print_exc()
        try:
            await update.message.reply_text("Something went wrong starting up - please try again.")
        except Exception:
            pass


async def _handle_text_inner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _deny_if_not_allowed(update):
        return
    telegram_id = str(update.effective_user.id)

    # ── Rate limit check ──
    limited, reset_in = _is_rate_limited(telegram_id)
    if limited:
        mins = reset_in // 60
        secs = reset_in % 60
        await update.message.reply_text(
            f"⏱ You've sent {_RATE_LIMIT_MAX} messages this hour.\n\n"
            f"Rate limit resets in *{mins}m {secs}s*. "
            "This keeps Atlas responsive for everyone 🙏",
            parse_mode="Markdown"
        )
        return
    # ── End rate limit ──

    first_name = update.effective_user.first_name
    user_text = update.message.text
    chat_id = update.effective_chat.id

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(context, chat_id, stop_typing))

    db = SessionLocal()
    
    # We define query_text here. By default, it's what the user just typed.
    query_text = user_text 
    
    try:
        user = get_or_create_user(db, telegram_id, first_name)

        # If there's a pending voice transcript awaiting confirmation, resolve
        # that first - this message is a response to "did I hear that right?",
        # not necessarily a new query on its own.
        if user.pending_transcript:
            pending = user.pending_transcript

            if _is_affirmative(user_text):
                # Confirmed - now actually run the transcript through the LLM.
                user.pending_transcript = None
                db.commit()
                # Override the query text with the confirmed voice transcript
                query_text = pending 
                
            elif _is_negative(user_text):
                # Rejected - clear it and let them retry however they like.
                user.pending_transcript = None
                db.commit()
                retry_prompt = "No worries - want to try recording again, or just type it out?"
                save_message(db, telegram_id, "assistant", retry_prompt)
                db.close()
                stop_typing.set()
                await typing_task
                await _send(update, retry_prompt)
                return
            else:
                # Anything else: treat what they just typed as the corrected query
                # itself - this covers "edit manually" without a separate step.
                user.pending_transcript = None
                db.commit()
                # fall through to normal handling below, using this message as the query

        # Fetch history BEFORE saving the current message, so it isn't duplicated.
        history = get_recent_history(db, telegram_id, limit=12)
        save_message(db, telegram_id, "user", query_text)

        profile_summary = build_profile_summary(user)

        # get_reply is a blocking (sync) call under the hood (Gemini client +
        # tool round trips).
        # Google Gemini and Groq Python SDKs are primarily synchronous (blocking), running them normally would freeze the entire FastAPI server
        # this offloads the heavy API request to a separate worker thread. This keeps the main event loop totally non-blocking and scalable."
        # run it in a worker thread so the typing indicator loop above keeps running concurrently instead of freezing.
        reply_text = await asyncio.to_thread(
            get_reply, db, telegram_id, history, query_text, profile_summary
        )

        save_message(db, telegram_id, "assistant", reply_text)
    finally:
        # Putting this in 'finally' ensures the DB closes and typing stops 
        # even if the LLM crashes or throws an exception.
        db.close()
        stop_typing.set()
        await typing_task

    # Send the LLM's text response
    await _send(update, reply_text)

    # NEW: Check if the AI generated a chart during its thought process
    chart_path = f"chart_{telegram_id}.png"
    if os.path.exists(chart_path):
        try:
            with open(chart_path, "rb") as f:
                await update.message.reply_photo(photo=f)
        except Exception as e:
            print(f"[Chart Error] {e}")
        finally:
        # Always delete and free memory regardless of send success/failure
            if os.path.exists(chart_path):
                os.remove(chart_path)
            import matplotlib.pyplot as plt
            import gc
            plt.close('all')
            gc.collect()  # force garbage collection immediately after chart delivery


async def _handle_voice_inner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _deny_if_not_allowed(update):
        return
    telegram_id = str(update.effective_user.id)
     # ── Rate limit check ──
    limited, reset_in = _is_rate_limited(telegram_id)
    if limited:
        mins = reset_in // 60
        secs = reset_in % 60
        await update.message.reply_text(
            f"⏱ You've sent {_RATE_LIMIT_MAX} messages this hour.\n\n"
            f"Rate limit resets in *{mins}m {secs}s*. "
            "This keeps Atlas responsive for everyone 🙏",
            parse_mode="Markdown"
        )
        return
    # ── End rate limit ──
    first_name = update.effective_user.first_name
    chat_id = update.effective_chat.id

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(context, chat_id, stop_typing))

    db = SessionLocal()
    try:
        user = get_or_create_user(db, telegram_id, first_name)

        voice_file = await update.message.voice.get_file()
        audio_bytes = bytes(await voice_file.download_as_bytearray())

        try:
            transcript = await asyncio.to_thread(transcribe_voice, audio_bytes)
        except Exception as exc:
            print(f"[Voice transcription error] {type(exc).__name__}: {exc}")
            stop_typing.set()
            await typing_task
            await _send(
                update,
                "I couldn't transcribe that voice note - could you try again, or type it instead?",
            )
            return

        if not transcript:
            stop_typing.set()
            await typing_task
            await _send(update, "I couldn't quite catch that - could you try recording again?")
            return

        # Don't answer yet - store the transcript and ask the user to confirm
        # it's actually what they meant. This is the fix for misheard words
        # (e.g. "TCS" transcribed as "PCS") reaching the LLM as if correct.
        user.pending_transcript = transcript
        db.commit()

        confirm_prompt = (
            f'Here\'s what I heard: "{transcript}"\n\n'
            "Is that right? Say yes to go ahead, or just tell me what you actually meant."
        )
        save_message(db, telegram_id, "assistant", confirm_prompt)
    finally:
        db.close()
        stop_typing.set()
        await typing_task

    await _send(update, confirm_prompt)


async def _handle_photo_inner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _deny_if_not_allowed(update):
        return
    telegram_id = str(update.effective_user.id)
     # ── Rate limit check ──
    limited, reset_in = _is_rate_limited(telegram_id)
    if limited:
        mins = reset_in // 60
        secs = reset_in % 60
        await update.message.reply_text(
            f"⏱ You've sent {_RATE_LIMIT_MAX} messages this hour.\n\n"
            f"Rate limit resets in *{mins}m {secs}s*. "
            "This keeps Atlas responsive for everyone 🙏",
            parse_mode="Markdown"
        )
        return
    # ── End rate limit ──
    first_name = update.effective_user.first_name
    chat_id = update.effective_chat.id
    caption = update.message.caption or ""

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(context, chat_id, stop_typing))

    db = SessionLocal()
    try:
        user = get_or_create_user(db, telegram_id, first_name)

        # Telegram sends multiple resolutions - take the largest for best analysis.
        photo = update.message.photo[-1]
        photo_file = await photo.get_file()
        image_bytes = bytes(await photo_file.download_as_bytearray())

        history = get_recent_history(db, telegram_id, limit=12)
        # Store a lightweight text placeholder in history (we don't persist raw
        # image bytes in the DB) so future turns have some memory this happened.
        history_note = f"[User sent an image{': ' + caption if caption else ''}]"
        save_message(db, telegram_id, "user", history_note)

        profile_summary = build_profile_summary(user)

        try:
            reply_text = await asyncio.to_thread(
                get_reply_with_image,
                db, telegram_id, history, image_bytes, "image/jpeg", caption, profile_summary,
            )
        except Exception as exc:
            print(f"[Image analysis error] {type(exc).__name__}: {exc}")
            reply_text = "I'm having trouble analyzing images right now - could you try again in a moment?"

        save_message(db, telegram_id, "assistant", reply_text)
    finally:
        db.close()
        stop_typing.set()
        await typing_task

    await _send(update, reply_text)


async def _handle_document_inner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _deny_if_not_allowed(update):
        return
    telegram_id = str(update.effective_user.id)
     # ── Rate limit check ──
    limited, reset_in = _is_rate_limited(telegram_id)
    if limited:
        mins = reset_in // 60
        secs = reset_in % 60
        await update.message.reply_text(
            f"⏱ You've sent {_RATE_LIMIT_MAX} messages this hour.\n\n"
            f"Rate limit resets in *{mins}m {secs}s*. "
            "This keeps Atlas responsive for everyone 🙏",
            parse_mode="Markdown"
        )
        return
    # ── End rate limit ──
    first_name = update.effective_user.first_name
    chat_id = update.effective_chat.id
    caption = update.message.caption or ""
    document = update.message.document
    filename = document.file_name or "document.pdf"

    # 20MB is Telegram Bot API's own download limit for regular bots.
    if document.file_size and document.file_size > 20 * 1024 * 1024:
        await _send(update, "That file's a bit too large for me to read (over 20MB) - could you send a smaller version?")
        return

    stop_typing = asyncio.Event()
    typing_task = asyncio.create_task(
        _keep_typing(context, chat_id, stop_typing))

    db = SessionLocal()
    try:
        user = get_or_create_user(db, telegram_id, first_name)

        doc_file = await document.get_file()
        doc_bytes = bytes(await doc_file.download_as_bytearray())

        # Extract literal text as an accuracy grounding layer - see media.py
        # docstring for why this matters (visual PDF reading can misread digits
        # in dense tables; literal extraction can't).
        extracted_text = await asyncio.to_thread(extract_pdf_text, doc_bytes)

        history = get_recent_history(db, telegram_id, limit=12)
        history_note = f"[User uploaded a document: {filename}{' - ' + caption if caption else ''}]"
        save_message(db, telegram_id, "user", history_note)

        profile_summary = build_profile_summary(user)

        try:
            reply_text = await asyncio.to_thread(
                get_reply_with_document,
                db, telegram_id, history, doc_bytes, "application/pdf", filename, caption,
                profile_summary, extracted_text,
            )
        except Exception as exc:
            print(f"[Document analysis error] {type(exc).__name__}: {exc}")
            reply_text = "I'm having trouble reading that document right now - could you try again in a moment?"

        save_message(db, telegram_id, "assistant", reply_text)
    finally:
        db.close()
        stop_typing.set()
        await typing_task

    await _send(update, reply_text)


# ── Safety wrappers: catch anything unhandled so a bug means "sorry, error"
# instead of total silence, which is impossible to diagnose from the user side ──

async def _safe_wrap(inner_fn, update: Update, context: ContextTypes.DEFAULT_TYPE, label: str):
    try:
        await inner_fn(update, context)
    except Exception as exc:
        import traceback
        print(f"[{label} CRASH] {type(exc).__name__}: {exc}")
        traceback.print_exc()
        try:
            await update.message.reply_text(
                "Something went wrong on my end - please try again in a moment."
            )
        except Exception:
            pass

async def handle_wake_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Silently deletes __ATLAS_WAKE__ messages sent by the scheduler to wake
    the server. These are never shown to the user — they exist only to trigger
    Render's webhook and bring the server online before a market window.
    """
    from app.services.wake_service import WAKE_TAG, delete_wake_message
    
    text = (update.message.text or "").strip()
    if text != WAKE_TAG:
        return  # not a wake message, ignore
    
    try:
        chat_id = str(update.effective_chat.id)
        msg_id = update.message.message_id
        await delete_wake_message(chat_id, msg_id)
        print(f"[WakeHandler] Wake message deleted (id={msg_id}). Server is warm.")
    except Exception as exc:
        print(f"[WakeHandler] Could not delete wake message: {exc}")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _safe_wrap(_handle_text_inner, update, context, "handle_text")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _safe_wrap(_handle_voice_inner, update, context, "handle_voice")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _safe_wrap(_handle_photo_inner, update, context, "handle_photo")


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _safe_wrap(_handle_document_inner, update, context, "handle_document")