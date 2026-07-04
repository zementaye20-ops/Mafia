"""
bot.py — Entry point. Handles all Telegram updates and drives the
state machine in game.py.

New features vs v1:
  • Vigilante night action (9+ players)
  • /alive — current alive-player list
  • /myrole — re-sends your role card via DM
  • /watch / /unwatch — spectator mode (dead-chat relay, read-only)
  • /theme <text> — host sets a custom flavor text for role DMs
  • Live vote-tally message that edits in-place as votes arrive
  • /score [mafia|doctor|detective|vigilante] — role-filtered leaderboard
  • Win streaks in leaderboard display
  • Minimum-votes threshold in /settings
  • MVP award after each game
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import defaultdict
from typing import Any

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import db
from game import GamePhase, GameRegistry, MafiaGame, NightRecord
from roles import Role, Team, ROLE_EMOJI, compute_role_counts, role_summary

# ── Bootstrap ─────────────────────────────────────────────────
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

logging.basicConfig(
    format="%(asctime)s  %(levelname)-8s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("mafia_bot")

registry = GameRegistry()

RATE_LIMIT_SECS    = 2.0
LOBBY_TIMEOUT_SECS = 420   # 7 minutes

_last_cmd: dict[int, float] = defaultdict(float)


def _is_rate_limited(user_id: int) -> bool:
    now = time.monotonic()
    if now - _last_cmd[user_id] < RATE_LIMIT_SECS:
        return True
    _last_cmd[user_id] = now
    return False


# ── Telegram helpers ──────────────────────────────────────────

def _mention(uid: int, name: str) -> str:
    return f"[{name}](tg://user?id={uid})"


async def _send_dm(context, user_id: int, text: str,
                   reply_markup=None, parse_mode=ParseMode.MARKDOWN) -> bool:
    try:
        await context.bot.send_message(
            chat_id=user_id, text=text,
            reply_markup=reply_markup, parse_mode=parse_mode,
        )
        return True
    except Exception as e:
        log.warning("Could not DM %s: %s", user_id, e)
        return False


async def _group_msg(context, chat_id: int, text: str,
                     reply_markup=None, parse_mode=ParseMode.MARKDOWN):
    try:
        return await context.bot.send_message(
            chat_id=chat_id, text=text,
            reply_markup=reply_markup, parse_mode=parse_mode,
        )
    except Exception as e:
        log.error("Group msg failed chat=%s: %s", chat_id, e)
        return None


def _player_keyboard(players, exclude_ids=None) -> InlineKeyboardMarkup | None:
    exclude_ids = exclude_ids or set()
    buttons = [
        [InlineKeyboardButton(p.username, callback_data=str(p.user_id))]
        for p in players if p.user_id not in exclude_ids
    ]
    return InlineKeyboardMarkup(buttons) if buttons else None


def _save_snapshot(chat_id: int) -> None:
    game = registry.get(chat_id)
    if game:
        db.save_game_snapshot(chat_id, game.to_dict())


def _cancel_jobs(context, prefix: str, chat_id: int) -> None:
    name = f"{prefix}{chat_id}"
    for job in context.application.job_queue.jobs():
        if job.name and job.name.startswith(name):
            job.schedule_removal()


# ── Role card text ─────────────────────────────────────────────

def _role_card(game: MafiaGame, player_uid: int) -> str:
    """Build the role-intro DM for a player."""
    p = game.players[player_uid]
    theme = f"🎭 _{game.settings.game_theme}_\n\n" if game.settings.game_theme else ""

    if p.role == Role.MAFIA:
        mafia_names = [q.username for q in game.players.values() if q.is_mafia]
        teammates   = [n for n in mafia_names if n != p.username]
        return (
            f"{theme}🔫 *You are Mafia!*\n"
            f"Your teammates: *{', '.join(teammates) if teammates else 'none (solo)'}*\n"
            "Work together at night to eliminate Civilians.\n"
            "Message me during the night to relay to teammates."
        )
    elif p.role == Role.DOCTOR:
        return (
            f"{theme}💊 *You are the Doctor!*\n"
            "Each night choose one player to protect.\n"
            "If Mafia targets them that night, they survive.\n"
            "You can protect yourself. The Mafia won't know who you saved."
        )
    elif p.role == Role.DETECTIVE:
        return (
            f"{theme}🔍 *You are a Detective!*\n"
            "Each night investigate one player.\n"
            "You'll learn if they are *Mafia* or *Not Mafia*."
        )
    elif p.role == Role.VIGILANTE:
        return (
            f"{theme}🎯 *You are the Vigilante!*\n"
            "You are on the Civilians' side.\n"
            "You have *one kill shot* — use it wisely on any night.\n"
            "If you shoot a Civilian by mistake, it still counts."
        )
    else:
        return (
            f"{theme}👤 *You are a Civilian!*\n"
            "No special power — use your instincts during the day\n"
            "to find and vote out the Mafia."
        )


# ── Night phase ───────────────────────────────────────────────

async def _start_night(context, game: MafiaGame) -> None:
    chat_id  = game.chat_id
    duration = game.settings.night_duration

    await _group_msg(context, chat_id,
                     f"🌙 *Night {game.round_num} begins!*\n"
                     f"Check your DMs for instructions. You have {duration}s.")

    # Mafia
    mafia_alive     = game.alive_mafia()
    non_mafia_alive = game.alive_non_mafia()
    kill_kb         = _player_keyboard(non_mafia_alive)
    teammate_names  = ", ".join(p.username for p in mafia_alive)

    for m in mafia_alive:
        others = [p for p in mafia_alive if p.user_id != m.user_id]
        others_str = (", ".join(p.username for p in others)
                      if others else "none (solo)")
        await _send_dm(
            context, m.user_id,
            f"🔫 *You are Mafia!*\nTeammates: *{teammate_names}*\n"
            f"Relay to: {others_str}\n\n👇 Choose your kill target:",
            reply_markup=kill_kb,
        )

    # Doctor
    doc = game.get_doctor()
    if doc:
        await _send_dm(context, doc.user_id,
                       "💊 *Doctor — choose someone to save tonight:*",
                       reply_markup=_player_keyboard(game.alive_players()))

    # Detectives
    for det in game.get_detectives():
        await _send_dm(context, det.user_id,
                       "🔍 *Detective — choose someone to investigate:*",
                       reply_markup=_player_keyboard(
                           game.alive_players(), exclude_ids={det.user_id}))

    # Vigilante
    vig = game.get_vigilante()
    if vig:
        vig_kb = _player_keyboard(game.alive_players(), exclude_ids={vig.user_id})
        await _send_dm(context, vig.user_id,
                       "🎯 *Vigilante — you have ONE kill shot.*\n"
                       "Choose a target now, or wait for a future night.\n"
                       "_(Skip by ignoring this keyboard.)_",
                       reply_markup=vig_kb)

    jq = context.application.job_queue
    for delay, left in [(duration - 30, 30), (duration - 10, 10)]:
        if delay > 0:
            jq.run_once(_night_reminder, delay,
                        data={"chat_id": chat_id, "secs_left": left},
                        name=f"night_remind_{chat_id}_{left}")
    jq.run_once(_night_end, duration,
                data={"chat_id": chat_id}, name=f"night_end_{chat_id}")


async def _night_reminder(context) -> None:
    d = context.job.data
    game = registry.get(d["chat_id"])
    if not game or game.phase != GamePhase.NIGHT or game.is_paused:
        return
    await _group_msg(context, d["chat_id"],
                     f"🌙 *Night phase:* {d['secs_left']}s remaining…")


async def _night_end(context) -> None:
    chat_id = context.job.data["chat_id"]
    game = registry.get(chat_id)
    if not game or game.phase != GamePhase.NIGHT:
        return
    await _resolve_night(context, game)


async def _resolve_night(context, game: MafiaGame) -> None:
    chat_id = game.chat_id

    mafia_killed, was_saved, vig_killed = game.resolve_night()

    # Detective results
    for det_id, result in game.detective_results.items():
        await _send_dm(context, det_id,
                       f"🔍 *Investigation result:* {result}")

    # Notify spectators
    await _relay_to_spectators(context, chat_id,
                               "👁 *[Spectator]* Night resolved.")

    # Build announcement
    lines = ["🌅 *Night is over.*\n"]

    if was_saved:
        lines.append("💊 The Doctor saved someone — *no one died tonight!*")
    elif mafia_killed:
        mk = game.get_player(mafia_killed)
        role_str = f"{ROLE_EMOJI[mk.role]} {mk.role.value}" if mk else "?"
        lines.append(f"💀 *{mk.username}* was killed by the Mafia! _{role_str}_")
    else:
        lines.append("😶 Nothing happened tonight.")

    if vig_killed:
        vk = game.get_player(vig_killed)
        role_str = f"{ROLE_EMOJI[vk.role]} {vk.role.value}" if vk else "?"
        lines.append(f"🎯 *{vk.username}* was shot by the Vigilante! _{role_str}_")

    await _group_msg(context, chat_id, "\n".join(lines))

    # Night record
    mk_name  = game.get_player(mafia_killed).username  if mafia_killed else None
    mk_role  = game.get_player(mafia_killed).role.value if mafia_killed else None
    vk_name  = game.get_player(vig_killed).username    if vig_killed   else None
    vk_role  = game.get_player(vig_killed).role.value  if vig_killed   else None
    game.night_records.append(NightRecord(
        round_num=game.round_num,
        killed=mk_name, role_killed=mk_role,
        vig_killed=vk_name, vig_role=vk_role,
    ))

    winner = game.check_win()
    if winner:
        await _end_game(context, game, winner)
        return

    new_host = game.transfer_host_if_needed()
    if new_host:
        nh = game.get_player(new_host)
        await _group_msg(context, chat_id,
                         f"👑 Host transferred to *{nh.username}*.")

    game.begin_day_discussion()
    _save_snapshot(chat_id)
    await _start_day_discussion(context, game)


# ── Day discussion ────────────────────────────────────────────

async def _start_day_discussion(context, game: MafiaGame) -> None:
    chat_id  = game.chat_id
    duration = game.settings.discussion_duration

    ready_btn = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Ready to vote", callback_data="ready_to_vote")]
    ])
    await _group_msg(
        context, chat_id,
        f"☀️ *Day {game.round_num} — Discussion*\n"
        f"{game.alive_list_text()}\n\n"
        f"You have {duration // 60}m {duration % 60}s to discuss.\n"
        "Press ✅ when you're ready to vote!",
        reply_markup=ready_btn,
    )

    jq = context.application.job_queue
    for delay, left in [
        (duration - 60, 60), (duration - 30, 30), (duration - 10, 10)
    ]:
        if delay > 0:
            jq.run_once(_day_disc_reminder, delay,
                        data={"chat_id": chat_id, "secs_left": left},
                        name=f"day_disc_remind_{chat_id}_{left}")
    jq.run_once(_day_disc_end, duration,
                data={"chat_id": chat_id}, name=f"day_disc_end_{chat_id}")


async def _day_disc_reminder(context) -> None:
    d = context.job.data
    game = registry.get(d["chat_id"])
    if not game or game.phase != GamePhase.DAY_DISC or game.is_paused:
        return
    await _group_msg(context, d["chat_id"],
                     f"☀️ *Discussion:* {d['secs_left']}s remaining…")


async def _day_disc_end(context) -> None:
    chat_id = context.job.data["chat_id"]
    game = registry.get(chat_id)
    if not game or game.phase != GamePhase.DAY_DISC:
        return
    await _start_voting(context, game)


# ── Voting ────────────────────────────────────────────────────

async def _start_voting(context, game: MafiaGame) -> None:
    chat_id = game.chat_id
    game.begin_day_vote()
    _save_snapshot(chat_id)

    threshold_note = (
        f"\n_Needs ≥{game.settings.min_votes_to_elim} vote(s) to eliminate._"
        if game.settings.min_votes_to_elim > 1 else ""
    )

    await _group_msg(
        context, chat_id,
        f"🗳️ *Vote!* ({game.settings.voting_duration}s)\n"
        f"Who should be eliminated?{threshold_note}\n"
        "_(Tap again to change your vote.)_",
        reply_markup=_player_keyboard(game.alive_players()),
    )

    # Post the live tally tracker
    tally_msg = await _group_msg(context, chat_id,
                                 "🗳️ *Live vote tally:* No votes yet.")
    if tally_msg:
        game.vote_tally_msg_id = tally_msg.message_id

    jq = context.application.job_queue
    jq.run_once(_voting_end, game.settings.voting_duration,
                data={"chat_id": chat_id}, name=f"vote_end_{chat_id}")


async def _update_tally_message(context, game: MafiaGame) -> None:
    """Edit the live-tally message in place."""
    if not game.vote_tally_msg_id:
        return
    try:
        await context.bot.edit_message_text(
            chat_id=game.chat_id,
            message_id=game.vote_tally_msg_id,
            text=game.get_vote_tally_text(),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception:
        pass  # message may already be deleted / too old


async def _voting_end(context) -> None:
    chat_id = context.job.data["chat_id"]
    game = registry.get(chat_id)
    if not game or game.phase != GamePhase.DAY_VOTE:
        return
    await _resolve_vote(context, game)


async def _resolve_vote(context, game: MafiaGame) -> None:
    chat_id = game.chat_id
    elim_uid, is_tie, below_threshold = game.resolve_day_vote()

    if is_tie:
        await _group_msg(context, chat_id,
                         "🤝 *Tie vote!* No one is eliminated this round.")
    elif below_threshold:
        await _group_msg(
            context, chat_id,
            f"🛡️ Not enough votes to eliminate anyone "
            f"(need ≥{game.settings.min_votes_to_elim}). No elimination."
        )
    else:
        elim = game.get_player(elim_uid)
        role_str = f"{ROLE_EMOJI[elim.role]} {elim.role.value}" if elim else "?"
        await _group_msg(
            context, chat_id,
            f"⚖️ *{elim.username}* is eliminated by the town!\n"
            f"Role revealed: {role_str}"
        )

    winner = game.check_win()
    if winner:
        await _end_game(context, game, winner)
        return

    new_host = game.transfer_host_if_needed()
    if new_host:
        nh = game.get_player(new_host)
        await _group_msg(context, chat_id,
                         f"👑 Host transferred to *{nh.username}*.")

    game.begin_night()
    _save_snapshot(chat_id)
    await _start_night(context, game)


# ── Game end ──────────────────────────────────────────────────

async def _end_game(context, game: MafiaGame, winner: Team) -> None:
    chat_id = game.chat_id
    game.end_game()

    result_msg = (
        "🔫 *MAFIA WINS!* The Mafia has taken control of the town."
        if winner == Team.MAFIA else
        "🎉 *CIVILIANS WIN!* The town has defeated the Mafia!"
    )

    roles_reveal = "\n".join(
        f"{ROLE_EMOJI[p.role]} {p.username} — {p.role.value}"
        for p in game.players.values()
    )
    await _group_msg(context, chat_id,
                     f"{result_msg}\n\n*Final roles:*\n{roles_reveal}")

    # Recap
    await _group_msg(context, chat_id, _build_recap(game))

    # MVP
    mvp_text = _compute_mvp(game, winner)
    if mvp_text:
        await _group_msg(context, chat_id, mvp_text)

    # Scores
    await _record_scores(game, winner)

    # Notify spectators
    await _relay_to_spectators(context, chat_id,
                               f"👁 *[Spectator]* Game over! {result_msg}")
    db.clear_spectators(chat_id)

    db.delete_game_snapshot(chat_id)
    registry.remove(chat_id)

    rematch_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Rematch!", callback_data="rematch_ready")]
    ])
    await _group_msg(context, chat_id,
                     "Want to play again? Use /rematch or press below!",
                     reply_markup=rematch_kb)


def _build_recap(game: MafiaGame) -> str:
    lines = ["📋 *Game Recap*\n"]
    rounds = max(
        (r.round_num for r in game.night_records), default=0,
    )
    rounds = max(rounds, max((r.round_num for r in game.day_records), default=0))

    for rn in range(1, rounds + 1):
        nr = next((r for r in game.night_records if r.round_num == rn), None)
        dr = next((r for r in game.day_records   if r.round_num == rn), None)
        if nr:
            if nr.killed:
                lines.append(f"🌙 Night {rn}: *{nr.killed}* killed ({nr.role_killed})")
            else:
                lines.append(f"🌙 Night {rn}: No Mafia kill (Doctor saved!)")
            if nr.vig_killed:
                lines.append(f"   🎯 Vigilante shot *{nr.vig_killed}* ({nr.vig_role})")
        if dr:
            if dr.tie:
                lines.append(f"☀️ Day {rn}: Tie vote — no elimination")
            elif dr.below_threshold:
                lines.append(f"☀️ Day {rn}: Votes below threshold — no elimination")
            elif dr.eliminated:
                tally = ", ".join(f"{n}:{v}" for n, v in dr.vote_tally.items())
                lines.append(
                    f"☀️ Day {rn}: *{dr.eliminated}* eliminated ({dr.role_eliminated})"
                    f"\n   Votes: {tally}"
                )
    return "\n".join(lines)


def _compute_mvp(game: MafiaGame, winner: Team) -> str:
    """Award an MVP badge based on standout performance."""
    best_uid   = None
    best_score = -1
    best_reason = ""

    for uid, p in game.players.items():
        score  = 0
        reason = ""

        if p.role == Role.DOCTOR:
            saves = sum(1 for nr in game.night_records if nr.killed is None)
            if saves > 0:
                score  = saves * 10
                reason = f"💊 saved {saves} player(s) as Doctor"

        elif p.role == Role.DETECTIVE:
            hits = sum(1 for det_id, res in game.detective_results.items()
                       if det_id == uid and res == "🔴 Mafia")
            if hits > 0:
                score  = hits * 8
                reason = f"🔍 identified {hits} Mafia member(s) as Detective"

        elif p.role == Role.VIGILANTE and p.vigilante_shot_used:
            vk = next((nr.vig_killed for nr in game.night_records
                       if nr.vig_killed), None)
            if vk:
                vk_player = game.find_by_username(vk)
                if vk_player and vk_player.is_mafia:
                    score  = 12
                    reason = f"🎯 Vigilante correctly shot a Mafia member"

        elif p.role == Role.MAFIA and winner == Team.MAFIA:
            score  = 5
            reason = "🔫 led the Mafia to victory"

        if score > best_score:
            best_score  = score
            best_uid    = uid
            best_reason = reason

    if best_uid and best_score > 0:
        name = game.players[best_uid].username
        return f"🏅 *MVP: {name}* — {best_reason}!"
    return ""


async def _record_scores(game: MafiaGame, winner: Team) -> None:
    chat_id  = game.chat_id
    mafia_ids = set(game.mafia_ids())

    for uid, p in game.players.items():
        is_mafia = p.role == Role.MAFIA
        won = (is_mafia and winner == Team.MAFIA) or \
              (not is_mafia and winner == Team.CIVILIAN)

        correct_votes = sum(
            1 for dr in game.day_records
            if dr.eliminated and
               (game.find_by_username(dr.eliminated) is not None) and
               game.find_by_username(dr.eliminated).is_mafia is False  # they voted correctly
        )
        # Simpler: count rounds where this player voted for someone who was Mafia
        correct_votes = 0
        for dr in game.day_records:
            target_uid = game.day_votes.get(uid)
            if target_uid and target_uid in mafia_ids:
                correct_votes += 1

        doctor_saves   = (sum(1 for nr in game.night_records if nr.killed is None)
                          if p.role == Role.DOCTOR else 0)
        detective_hits = (sum(1 for det_id, res in game.detective_results.items()
                              if det_id == uid and res == "🔴 Mafia")
                          if p.role == Role.DETECTIVE else 0)
        vigilante_kills = (1 if p.role == Role.VIGILANTE and p.vigilante_shot_used
                           and any(nr.vig_killed for nr in game.night_records) else 0)

        db.upsert_player(chat_id, uid, p.username)
        db.record_game_result(
            chat_id, uid, p.username,
            won=won, is_mafia=is_mafia,
            correct_votes=correct_votes,
            doctor_saves=doctor_saves,
            detective_hits=detective_hits,
            vigilante_kills=vigilante_kills,
        )


# ── Spectator relay ───────────────────────────────────────────

async def _relay_to_spectators(context, chat_id: int, text: str) -> None:
    for row in db.get_spectators(chat_id):
        await _send_dm(context, row["user_id"], text)


# ── Lobby timeout ─────────────────────────────────────────────

async def _lobby_timeout(context) -> None:
    chat_id = context.job.data["chat_id"]
    game = registry.get(chat_id)
    if not game or game.phase != GamePhase.LOBBY:
        return
    registry.remove(chat_id)
    db.delete_game_snapshot(chat_id)
    await _group_msg(context, chat_id,
                     "⏰ Lobby timed out. Use /newgame to try again.")


# ── Command handlers ──────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    if chat.type == "private":
        await update.message.reply_text(
            f"👋 Hey *{user.first_name}*! I'm the Mafia game bot.\n\n"
            "✅ Your DM is now open — I can send you your secret role "
            "and night-action prompts when a game starts.\n\n"
            "*To play:*\n"
            "1️⃣ Add me to a group chat\n"
            "2️⃣ Host runs /newgame\n"
            "3️⃣ Everyone runs /join\n"
            "4️⃣ Host runs /begin (6+ players)\n\n"
            "Use /help for the full command list.",
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await update.message.reply_text(
            "👋 Ready! Use /newgame to open a lobby, or /help for commands.\n"
            "📌 Every player should DM me /start first so I can message them privately.",
            parse_mode=ParseMode.MARKDOWN,
        )


async def cmd_newgame(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return
    if chat.type == "private":
        await update.message.reply_text("Use /newgame in a group chat.")
        return

    existing = registry.get(chat.id)
    if existing and existing.phase not in (GamePhase.IDLE, GamePhase.ENDED):
        await update.message.reply_text("A game is already running! Use /endgame first.")
        return

    game = MafiaGame(chat.id, user.id, user.first_name)
    game.add_player(user.id, user.first_name)
    registry.set(game)
    db.upsert_player(chat.id, user.id, user.first_name)
    _save_snapshot(chat.id)

    jq  = context.application.job_queue
    job = jq.run_once(_lobby_timeout, LOBBY_TIMEOUT_SECS,
                      data={"chat_id": chat.id},
                      name=f"lobby_timeout_{chat.id}")
    game.lobby_cancel_job = job

    join_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✋ Join Game", callback_data="join_game")]
    ])
    await update.message.reply_text(
        f"🎮 *{user.first_name}* has started a Mafia lobby!\n"
        "Press *Join Game* or use /join.\n"
        "_(Lobby auto-cancels in 7 minutes if /begin isn't used.)_\n\n"
        "⚠️ Make sure you've sent me a DM first so I can message you privately!",
        reply_markup=join_kb,
        parse_mode=ParseMode.MARKDOWN,
    )


async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return
    if chat.type == "private":
        await update.message.reply_text("Use /join in a group chat.")
        return
    await _handle_join(update, context, user, chat.id)


async def _handle_join(update_or_query, context, user, chat_id: int) -> None:
    game = registry.get(chat_id)
    if not game or game.phase != GamePhase.LOBBY:
        return

    result = game.add_player(user.id, user.first_name)
    db.upsert_player(chat_id, user.id, user.first_name)

    if result == "already_joined":
        text = "You've already joined the lobby!"
    elif result == "wrong_phase":
        text = "The game is not in the lobby phase."
    else:
        can_dm = await _send_dm(
            context, user.id,
            "👍 You've joined the Mafia lobby! "
            "I'll DM you your role when the game starts."
        )
        if not can_dm:
            game.kick_player(user.id)
            text = (
                f"⚠️ *{user.first_name}*, I couldn't DM you!\n"
                "1️⃣ Find me in Telegram and send /start\n"
                "2️⃣ Then re-join with /join"
            )
        else:
            count = game.player_count()
            text  = (
                f"✅ *{user.first_name}* joined! ({count} players)\n"
                + ("Ready to /begin!" if count >= 6
                   else f"Need {6 - count} more to start.")
            )

    _save_snapshot(chat_id)
    if hasattr(update_or_query, "message") and update_or_query.message:
        await update_or_query.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)
    else:
        await _group_msg(context, chat_id, text)


async def cmd_begin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return

    game = registry.get(chat.id)
    if not game:
        await update.message.reply_text("No active lobby. Use /newgame.")
        return
    if game.host_id != user.id:
        await update.message.reply_text("Only the host can begin the game.")
        return
    if game.phase != GamePhase.LOBBY:
        await update.message.reply_text("Game is not in lobby phase.")
        return
    if not game.can_begin():
        await update.message.reply_text(
            f"Need at least 6 players. Currently: {game.player_count()}")
        return

    if game.lobby_cancel_job:
        game.lobby_cancel_job.schedule_removal()

    try:
        game.start_game()
    except ValueError as e:
        await update.message.reply_text(f"⚠️ Config error: {e}")
        return

    # Send role DMs
    for uid in game.players:
        await _send_dm(context, uid, _role_card(game, uid))

    counts  = compute_role_counts(
        game.player_count(),
        mafia_override=game.settings.mafia_override,
        detective_override=game.settings.detective_override,
        vigilante_override=game.settings.vigilante_override,
    )
    summary     = role_summary(counts)
    player_list = "\n".join(f"• {p.username}" for p in game.players.values())
    theme_line  = (f"\n🎭 _{game.settings.game_theme}_" if game.settings.game_theme else "")

    await _group_msg(
        context, chat.id,
        f"🎮 *Game begins!* {game.player_count()} players{theme_line}\n\n"
        f"*Role distribution:*\n{summary}\n\n"
        f"*Players:*\n{player_list}\n\n"
        "Roles sent to DMs. Night 1 starts NOW!"
    )

    _save_snapshot(chat.id)
    await _start_night(context, game)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return

    game = registry.get(chat.id)
    if not game:
        await update.message.reply_text("No active lobby.")
        return
    if game.host_id != user.id:
        await update.message.reply_text("Only the host can change settings.")
        return
    if game.phase != GamePhase.LOBBY:
        await update.message.reply_text("Settings can only be changed in the lobby.")
        return

    await update.message.reply_text(
        "⚙️ *Game Settings* (tap to cycle values):",
        reply_markup=_settings_keyboard(game),
        parse_mode=ParseMode.MARKDOWN,
    )


def _settings_keyboard(game: MafiaGame) -> InlineKeyboardMarkup:
    s = game.settings
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"🔫 Mafia: {s.mafia_override or 'auto'}",
            callback_data="setting_mafia")],
        [InlineKeyboardButton(
            f"🔍 Detective: {s.detective_override or 'auto'}",
            callback_data="setting_detective")],
        [InlineKeyboardButton(
            f"🎯 Vigilante: {s.vigilante_override if s.vigilante_override is not None else 'auto (≥9)'}",
            callback_data="setting_vigilante")],
        [InlineKeyboardButton(
            f"🌙 Night timer: {s.night_duration}s",
            callback_data="setting_night")],
        [InlineKeyboardButton(
            f"☀️ Discussion: {s.discussion_duration}s",
            callback_data="setting_disc")],
        [InlineKeyboardButton(
            f"🗳️ Voting timer: {s.voting_duration}s",
            callback_data="setting_vote")],
        [InlineKeyboardButton(
            f"🛡️ Min votes to eliminate: {s.min_votes_to_elim}",
            callback_data="setting_minvotes")],
        [InlineKeyboardButton("✅ Done", callback_data="setting_done")],
    ])


async def cmd_theme(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return

    game = registry.get(chat.id)
    if not game:
        await update.message.reply_text("No active lobby.")
        return
    if game.host_id != user.id:
        await update.message.reply_text("Only the host can set a theme.")
        return
    if game.phase != GamePhase.LOBBY:
        await update.message.reply_text("Theme can only be set in the lobby.")
        return

    theme = " ".join(context.args).strip() if context.args else ""
    game.settings.game_theme = theme
    _save_snapshot(chat.id)

    if theme:
        await update.message.reply_text(
            f"🎭 Game theme set: _{theme}_\n"
            "This will appear at the top of every player's role DM.",
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await update.message.reply_text("🎭 Theme cleared.")


async def cmd_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return

    game = registry.get(chat.id)
    if not game:
        await update.message.reply_text("No active game.")
        return
    if game.host_id != user.id:
        await update.message.reply_text("Only the host can kick players.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /kick @username")
        return

    target = game.find_by_username(context.args[0])
    if not target:
        await update.message.reply_text(f"Player '{context.args[0]}' not found.")
        return

    kicked = game.kick_player(target.user_id)
    if not kicked:
        await update.message.reply_text("Could not kick that player.")
        return

    msg = f"🥾 *{kicked.username}* has been kicked."
    if game.phase not in (GamePhase.LOBBY, GamePhase.ENDED):
        msg += f"\nRole revealed: {ROLE_EMOJI[kicked.role]} {kicked.role.value}"

    await _group_msg(context, chat.id, msg)

    winner = game.check_win()
    if winner:
        await _end_game(context, game, winner)
    _save_snapshot(chat.id)


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    game = registry.get(update.effective_chat.id)
    if not game or game.host_id != update.effective_user.id:
        return
    game.is_paused = True
    await update.message.reply_text("⏸️ Game paused.")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    game = registry.get(update.effective_chat.id)
    if not game or game.host_id != update.effective_user.id:
        return
    game.is_paused = False
    await update.message.reply_text("▶️ Game resumed.")


async def cmd_endgame(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if _is_rate_limited(user.id):
        return

    game = registry.get(chat.id)
    if not game:
        await update.message.reply_text("No active game.")
        return
    if game.host_id != user.id:
        await update.message.reply_text("Only the host can end the game.")
        return

    roles_reveal = "\n".join(
        f"{ROLE_EMOJI[p.role]} {p.username} — {p.role.value}"
        for p in game.players.values()
    )
    await _group_msg(context, chat.id,
                     f"🛑 Game ended by host.\n\n*Roles:*\n{roles_reveal}")
    db.clear_spectators(chat.id)
    game.end_game()
    db.delete_game_snapshot(chat.id)
    registry.remove(chat.id)


async def cmd_rematch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    if _is_rate_limited(user.id):
        return

    existing = registry.get(chat.id)
    if not existing or existing.phase != GamePhase.ENDED:
        await update.message.reply_text(
            "No recently ended game. Use /newgame to start fresh.")
        return

    last_ids  = existing.last_player_ids
    host_id   = existing.host_id
    host_name = existing.host_name

    new_game = MafiaGame(chat.id, host_id, host_name)
    new_game._rematch_player_ids = last_ids
    registry.set(new_game)

    jq  = context.application.job_queue
    job = jq.run_once(_lobby_timeout, LOBBY_TIMEOUT_SECS,
                      data={"chat_id": chat.id},
                      name=f"lobby_timeout_{chat.id}")
    new_game.lobby_cancel_job = job

    await _group_msg(
        context, chat.id,
        "🔄 *Rematch!* Same players — tap to confirm you're ready!",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ I'm ready!", callback_data="rematch_ready")]
        ]),
    )
    _save_snapshot(chat.id)


async def cmd_alive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    game = registry.get(chat.id)
    if not game or game.phase in (GamePhase.IDLE, GamePhase.LOBBY, GamePhase.ENDED):
        await update.message.reply_text("No active game right now.")
        return
    await update.message.reply_text(
        game.alive_list_text(), parse_mode=ParseMode.MARKDOWN)


async def cmd_myrole(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """DM command — resends the player's role card."""
    user = update.effective_user
    chat = update.effective_chat

    if chat.type != "private":
        await update.message.reply_text(
            "Send /myrole to me in a private DM and I'll remind you of your role.")
        return

    for chat_id in registry.all_chat_ids():
        game = registry.get(chat_id)
        if not game or game.phase not in (GamePhase.NIGHT, GamePhase.DAY_DISC, GamePhase.DAY_VOTE):
            continue
        p = game.get_player(user.id)
        if not p:
            continue
        if p.is_alive:
            await _send_dm(context, user.id, _role_card(game, user.id))
        else:
            await _send_dm(context, user.id,
                           f"You are *{p.role.value}* — but you're dead! 👻",
                           parse_mode=ParseMode.MARKDOWN)
        return

    await update.message.reply_text("You're not in any active game right now.")


async def cmd_watch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Join as a spectator — receive dead-chat relay and game events via DM."""
    user = update.effective_user
    chat = update.effective_chat

    if chat.type == "private":
        await update.message.reply_text("Use /watch in a group chat.")
        return

    game = registry.get(chat.id)
    if not game or game.phase in (GamePhase.IDLE, GamePhase.ENDED):
        await update.message.reply_text("No active game to spectate.")
        return
    if game.get_player(user.id):
        await update.message.reply_text("You're already a player — you can't spectate.")
        return

    can_dm = await _send_dm(
        context, user.id,
        f"👁 *You are now spectating the Mafia game in this chat.*\n"
        "You'll receive game events and dead-player messages here.\n"
        "Use /unwatch to stop.",
    )
    if not can_dm:
        await update.message.reply_text(
            f"⚠️ {user.first_name}, I couldn't DM you! Send me /start in DM first.")
        return

    db.add_spectator(chat.id, user.id, user.first_name)
    await update.message.reply_text(
        f"👁 *{user.first_name}* is now spectating.",
        parse_mode=ParseMode.MARKDOWN)


async def cmd_unwatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    db.remove_spectator(chat.id, user.id)
    await update.message.reply_text("👁 You are no longer spectating.")


async def cmd_score(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    filter_role = (context.args[0].lower() if context.args else None)
    valid_filters = {"mafia", "doctor", "detective", "vigilante"}
    if filter_role and filter_role not in valid_filters:
        await update.message.reply_text(
            f"Unknown filter. Try: /score mafia | doctor | detective | vigilante")
        return

    rows = db.get_leaderboard(chat.id, filter_role=filter_role)
    if not rows:
        await update.message.reply_text("No games played yet in this chat!")
        return

    title = f"🏆 *Leaderboard" + (f" — {filter_role.title()}*" if filter_role else "*")
    lines = [title + "\n"]
    medals = ["🥇", "🥈", "🥉"]

    for i, row in enumerate(rows):
        medal = medals[i] if i < 3 else f"{i+1}."
        streak = f" 🔥{row['current_win_streak']}" if row['current_win_streak'] >= 2 else ""
        lines.append(
            f"{medal} *{row['username']}*{streak} — "
            f"{row['total_wins']}W / {row['games_played']} games\n"
            f"   🔫{row['wins_mafia']}W/{row['losses_mafia']}L  "
            f"👤{row['wins_civilian']}W/{row['losses_civilian']}L\n"
            f"   ✅{row['correct_votes']} votes  "
            f"💊{row['doctor_saves']} saves  "
            f"🔍{row['detective_hits']} IDs  "
            f"🎯{row['vigilante_kills']} shots\n"
            f"   Best streak: {row['best_win_streak']} 🏅"
        )

    await update.message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🎮 *Mafia Bot — Commands*\n\n"
        "*Lobby*\n"
        "/newgame — Open a lobby (group only)\n"
        "/join — Join the lobby\n"
        "/begin — Host starts (6+ players)\n"
        "/settings — Host configures roles & timers\n"
        "/theme <text> — Host sets flavor text for role DMs\n"
        "/rematch — Quick restart after a game ends\n\n"
        "*In-game*\n"
        "/alive — Show who's still alive\n"
        "/myrole — DM yourself your role card again\n"
        "/watch — Spectate the game (DM feed)\n"
        "/unwatch — Stop spectating\n\n"
        "*Host admin*\n"
        "/kick @user — Remove a player\n"
        "/pause /resume — Pause/resume timers\n"
        "/endgame — Force-end the game\n\n"
        "*Stats*\n"
        "/score — Leaderboard\n"
        "/score mafia|doctor|detective|vigilante — Filtered\n\n"
        "📌 DM the bot /start before joining so it can reach you!\n\n"
        "🔫 *Mafia win* when they equal/outnumber civilians.\n"
        "👥 *Civilians win* when all Mafia are eliminated.",
        parse_mode=ParseMode.MARKDOWN,
    )


# ── Inline callbacks ──────────────────────────────────────────

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user  = query.from_user
    data  = query.data
    await query.answer()

    chat_id = query.message.chat_id if query.message else None
    is_dm   = (query.message.chat.type == "private") if query.message else False

    # ── Join button ────────────────────────────────────────────
    if data == "join_game":
        if chat_id:
            await _handle_join(query, context, user, chat_id)
        return

    # ── Ready to vote ──────────────────────────────────────────
    if data == "ready_to_vote":
        if not chat_id:
            return
        game = registry.get(chat_id)
        if not game or game.phase != GamePhase.DAY_DISC:
            return
        if user.id not in game.alive_ids():
            await query.answer("You're not an alive player.", show_alert=True)
            return
        game.ready_to_vote.add(user.id)
        remaining = len(game.alive_ids()) - len(game.ready_to_vote)
        if remaining <= 0:
            _cancel_jobs(context, "day_disc_", chat_id)
            await _start_voting(context, game)
        else:
            await query.answer(f"✅ Ready! Waiting for {remaining} more.")
        return

    # ── Rematch ready ──────────────────────────────────────────
    if data == "rematch_ready":
        if not chat_id:
            return
        game = registry.get(chat_id)
        if not game:
            return
        game.add_player(user.id, user.first_name)
        db.upsert_player(chat_id, user.id, user.first_name)
        game.rematch_ready.add(user.id)
        await query.answer(f"✅ Ready! {game.player_count()} confirmed.")
        return

    # ── Settings buttons ───────────────────────────────────────
    if data.startswith("setting_"):
        if not chat_id:
            return
        game = registry.get(chat_id)
        if not game or game.host_id != user.id:
            await query.answer("Only the host can change settings.", show_alert=True)
            return
        await _handle_setting(query, context, game, data[8:])
        return

    # ── Night actions (DM context) ─────────────────────────────
    if is_dm:
        await _handle_night_action(query, context, user, data)
        return

    # ── Day vote (group context) ───────────────────────────────
    # NOTE: keyboard stays visible for all players until voting closes.
    if chat_id:
        game = registry.get(chat_id)
        if game and game.phase == GamePhase.DAY_VOTE:
            try:
                target_id = int(data)
            except ValueError:
                return
            ok = game.submit_day_vote(user.id, target_id)
            if ok:
                target = game.get_player(target_id)
                await query.answer(
                    f"✅ You voted for {target.username if target else '?'}")
                await _update_tally_message(context, game)
                _save_snapshot(chat_id)
                if game.all_day_votes_in():
                    _cancel_jobs(context, "vote_end_", chat_id)
                    await _resolve_vote(context, game)
            else:
                await query.answer("Vote not accepted.", show_alert=True)


async def _handle_night_action(query, context, user, data: str) -> None:
    try:
        target_id = int(data)
    except ValueError:
        return

    for chat_id in registry.all_chat_ids():
        game = registry.get(chat_id)
        if not game or game.phase != GamePhase.NIGHT:
            continue
        player = game.get_player(user.id)
        if not player or not player.is_alive:
            continue

        if player.role == Role.MAFIA:
            ok = game.submit_mafia_vote(user.id, target_id)
            if ok:
                target = game.get_player(target_id)
                tname  = target.username if target else "?"
                await query.answer(f"🔫 Kill vote: {tname}")
                await query.edit_message_text(
                    f"🔫 You voted to kill *{tname}*.\n"
                    "_You can still message me to relay to teammates._",
                    parse_mode=ParseMode.MARKDOWN,
                )
                for m in game.alive_mafia():
                    if m.user_id != user.id:
                        await _send_dm(context, m.user_id,
                                       f"🔫 {player.username} voted to kill *{tname}*")
                _save_snapshot(chat_id)
                if game.all_night_actions_done():
                    _cancel_jobs(context, "night_end_", chat_id)
                    await _resolve_night(context, game)
            return

        elif player.role == Role.DOCTOR:
            ok = game.submit_doctor_save(user.id, target_id)
            if ok:
                target = game.get_player(target_id)
                tname  = target.username if target else "?"
                await query.answer(f"💊 Protecting {tname}!")
                await query.edit_message_text(
                    f"💊 You chose to protect *{tname}* tonight.\n"
                    "You'll find out in the morning if it mattered!",
                    parse_mode=ParseMode.MARKDOWN,
                )
                _save_snapshot(chat_id)
                if game.all_night_actions_done():
                    _cancel_jobs(context, "night_end_", chat_id)
                    await _resolve_night(context, game)
            return

        elif player.role == Role.DETECTIVE:
            result = game.submit_detective_investigate(user.id, target_id)
            if result:
                target = game.get_player(target_id)
                tname  = target.username if target else "?"
                await query.answer(f"🔍 Result: {result}")
                await query.edit_message_text(
                    f"🔍 You investigated *{tname}*.\nResult: {result}",
                    parse_mode=ParseMode.MARKDOWN,
                )
                _save_snapshot(chat_id)
                if game.all_night_actions_done():
                    _cancel_jobs(context, "night_end_", chat_id)
                    await _resolve_night(context, game)
            return

        elif player.role == Role.VIGILANTE:
            ok = game.submit_vigilante_kill(user.id, target_id)
            if ok:
                target = game.get_player(target_id)
                tname  = target.username if target else "?"
                await query.answer(f"🎯 Shot fired at {tname}!")
                await query.edit_message_text(
                    f"🎯 You fired your one shot at *{tname}*.\n"
                    "The result will be revealed at dawn.",
                    parse_mode=ParseMode.MARKDOWN,
                )
                _save_snapshot(chat_id)
                if game.all_night_actions_done():
                    _cancel_jobs(context, "night_end_", chat_id)
                    await _resolve_night(context, game)
            return


async def _handle_setting(query, context, game: MafiaGame, key: str) -> None:
    s = game.settings
    if key == "mafia":
        opts = [None, 2, 3, 4, 5]
        cur  = s.mafia_override
        s.mafia_override = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else None
    elif key == "detective":
        opts = [None, 0, 1, 2, 3]
        cur  = s.detective_override
        s.detective_override = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else None
    elif key == "vigilante":
        opts = [None, 0, 1]
        cur  = s.vigilante_override
        s.vigilante_override = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else None
    elif key == "night":
        opts = [30, 60, 90, 120]
        s.night_duration = opts[(opts.index(s.night_duration) + 1) % len(opts)] \
            if s.night_duration in opts else 60
    elif key == "disc":
        opts = [60, 120, 180, 300]
        s.discussion_duration = opts[(opts.index(s.discussion_duration) + 1) % len(opts)] \
            if s.discussion_duration in opts else 180
    elif key == "vote":
        opts = [30, 45, 60, 90]
        s.voting_duration = opts[(opts.index(s.voting_duration) + 1) % len(opts)] \
            if s.voting_duration in opts else 45
    elif key == "minvotes":
        opts = [1, 2, 3]
        s.min_votes_to_elim = opts[(opts.index(s.min_votes_to_elim) + 1) % len(opts)] \
            if s.min_votes_to_elim in opts else 1
    elif key == "done":
        await query.edit_message_text("⚙️ Settings saved!")
        return

    try:
        await query.edit_message_reply_markup(reply_markup=_settings_keyboard(game))
    except Exception:
        pass
    _save_snapshot(game.chat_id)


# ── DM message handler (Mafia relay + ghost chat + spectator) ─

async def dm_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    text = update.message.text or ""
    if _is_rate_limited(user.id):
        return

    for chat_id in registry.all_chat_ids():
        game = registry.get(chat_id)
        if not game:
            continue
        player = game.get_player(user.id)
        if not player:
            continue

        # Ghost chat relay (dead players ↔ dead players)
        if not player.is_alive and user.id in game.dead_players:
            others = [uid for uid in game.dead_players if uid != user.id]
            label  = f"👻 *{player.username}:* {text}"
            for uid in others:
                await _send_dm(context, uid, label)
            # Relay to spectators too
            await _relay_to_spectators(context, chat_id,
                                       f"👁 *[Ghost]* {player.username}: {text}")
            return

        # Mafia relay during night
        if player.is_alive and player.is_mafia and game.phase == GamePhase.NIGHT:
            others = [p for p in game.alive_mafia() if p.user_id != user.id]
            for m in others:
                await _send_dm(context, m.user_id,
                               f"🔫 *{player.username}:* {text}")
            return
        return


# ── Crash recovery ────────────────────────────────────────────

async def _recover_games(app: Application) -> None:
    for chat_id in db.list_active_snapshots():
        snapshot = db.load_game_snapshot(chat_id)
        if not snapshot:
            continue
        try:
            game = MafiaGame.from_dict(snapshot)
            registry.set(game)
            log.info("Recovered game chat=%s phase=%s", chat_id, game.phase.name)

            await app.bot.send_message(
                chat_id=chat_id,
                text=(
                    "⚠️ *Bot restarted.* Recovering game…\n"
                    f"Phase: *{game.phase.name}* | Round: {game.round_num}\n"
                    "_Active timers restarted fresh._"
                ),
                parse_mode=ParseMode.MARKDOWN,
            )

            if game.phase == GamePhase.NIGHT:
                await _start_night(app, game)
            elif game.phase == GamePhase.DAY_DISC:
                await _start_day_discussion(app, game)
            elif game.phase == GamePhase.DAY_VOTE:
                await _start_voting(app, game)
            elif game.phase == GamePhase.LOBBY:
                job = app.job_queue.run_once(
                    _lobby_timeout, LOBBY_TIMEOUT_SECS,
                    data={"chat_id": chat_id},
                    name=f"lobby_timeout_{chat_id}",
                )
                game.lobby_cancel_job = job
        except Exception as e:
            log.error("Recovery failed chat=%s: %s", chat_id, e)
            db.delete_game_snapshot(chat_id)


# ── Main ──────────────────────────────────────────────────────

def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN not set. Copy .env.example to .env and fill it in.")

    db.init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start",       cmd_start))
    app.add_handler(CommandHandler("newgame",     cmd_newgame))
    app.add_handler(CommandHandler("join",        cmd_join))
    app.add_handler(CommandHandler("begin",       cmd_begin))
    app.add_handler(CommandHandler("settings",    cmd_settings))
    app.add_handler(CommandHandler("theme",       cmd_theme))
    app.add_handler(CommandHandler("kick",        cmd_kick))
    app.add_handler(CommandHandler("pause",       cmd_pause))
    app.add_handler(CommandHandler("resume",      cmd_resume))
    app.add_handler(CommandHandler("endgame",     cmd_endgame))
    app.add_handler(CommandHandler("rematch",     cmd_rematch))
    app.add_handler(CommandHandler("alive",       cmd_alive))
    app.add_handler(CommandHandler("myrole",      cmd_myrole))
    app.add_handler(CommandHandler("watch",       cmd_watch))
    app.add_handler(CommandHandler("unwatch",     cmd_unwatch))
    app.add_handler(CommandHandler("score",       cmd_score))
    app.add_handler(CommandHandler("leaderboard", cmd_score))
    app.add_handler(CommandHandler("help",        cmd_help))

    # Inline buttons
    app.add_handler(CallbackQueryHandler(callback_handler))

    # DM text messages
    app.add_handler(MessageHandler(
        filters.TEXT & filters.ChatType.PRIVATE & ~filters.COMMAND,
        dm_message_handler,
    ))

    async def post_init(application: Application) -> None:
        await application.bot.set_my_commands([
            BotCommand("start",       "Open your DM with the bot"),
            BotCommand("newgame",     "Open a new lobby"),
            BotCommand("join",        "Join the lobby"),
            BotCommand("begin",       "Host: start the game"),
            BotCommand("settings",    "Host: configure roles & timers"),
            BotCommand("theme",       "Host: set a custom game theme"),
            BotCommand("alive",       "Show who's still alive"),
            BotCommand("myrole",      "Re-send your role card (DM)"),
            BotCommand("watch",       "Spectate the current game"),
            BotCommand("unwatch",     "Stop spectating"),
            BotCommand("kick",        "Host: remove a player"),
            BotCommand("pause",       "Host: pause timers"),
            BotCommand("resume",      "Host: resume timers"),
            BotCommand("endgame",     "Host: force-end the game"),
            BotCommand("rematch",     "Quick restart with same group"),
            BotCommand("score",       "Show leaderboard"),
            BotCommand("help",        "Rules & command list"),
        ])
        await _recover_games(application)

    app.post_init = post_init

    log.info("Starting Mafia bot…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
