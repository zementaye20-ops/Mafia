# Mafia Telegram Bot

A full-featured Telegram bot that runs the **Mafia** social deduction party
game in a group chat. Roles are sent via private DM, the Mafia coordinate
through a bot-relayed private chat, dead players get a ghost chat, and
spectators can watch the whole thing unfold.

---

## 1. Creating your bot with @BotFather

1. Open Telegram → search **@BotFather** → send `/newbot`.
2. Choose a display name and a unique username ending in `bot`.
3. BotFather replies with an **API token** like `123456789:AAHk…`.
4. Keep this token safe — it's the password to your bot.
5. Optional: send `/setprivacy` → your bot → **Disable** so it can read all
   group messages (helps with `/kick @username` parsing).

---

## 2. Installing dependencies

Requires **Python 3.11 or 3.12** (not 3.14 — the library doesn't support it yet).

```bash
cd mafia-bot
py -3.11 -m venv venv          # Windows
# python3.11 -m venv venv      # macOS/Linux
venv\Scripts\activate           # Windows
# source venv/bin/activate      # macOS/Linux
pip install -r requirements.txt
```

---

## 3. Configuration

```bash
copy .env.example .env          # Windows
# cp .env.example .env          # macOS/Linux
```

Edit `.env`:
```
BOT_TOKEN=123456789:AAHk...your-real-token...
```

The token is never hardcoded — `bot.py` loads it via `python-dotenv`.

---

## 4. Running

```bash
python bot.py
```

You'll see `Starting Mafia bot…` followed by polling heartbeat lines.
Keep the process running (use `tmux`, `screen`, or a process manager for
persistent deployments). No webhook or public URL needed.

---

## 5. How to play

1. **Every player must DM the bot first.** Search for your bot in Telegram,
   send `/start`. This opens a DM channel so the bot can privately send
   role cards and night-action keyboards.
2. In the **group chat**, the host runs `/newgame`.
3. Everyone runs `/join` (or taps the Join button).
4. Optionally the host runs `/settings` and `/theme`.
5. Once **6+ players** have joined, the host runs `/begin`.
6. The game runs automatically: Night → Day Discussion → Day Vote → repeat.
7. After the game ends, use `/rematch` for an instant restart.

---

## 6. Roles

| Role | Team | Count | Special ability |
|---|---|---|---|
| 🔫 Mafia | Mafia | ≥2 | Coordinate at night to kill one player |
| 💊 Doctor | Civilian | 1 | Save one player per night (blind) |
| 🔍 Detective | Civilian | 0–3 | Investigate one player: Mafia / Not Mafia |
| 🎯 Vigilante | Civilian | 0–1 | **One** night kill, usable any round |
| 👤 Civilian | Civilian | rest | No special ability |

### Scaling formula

```
Mafia count      = max(2, players // 5)
Doctor count     = always exactly 1
Detective count  = players // 8   (0 below 8 players)
Vigilante count  = 1 if players ≥ 9, else 0
Civilian count   = everyone else
```

| Players | Mafia | Doctor | Detective | Vigilante |
|---------|-------|--------|-----------|-----------|
| 6–7     | 2     | 1      | 0         | 0         |
| 8       | 2     | 1      | 1         | 0         |
| 9–14    | 2     | 1      | 1         | 1         |
| 15–19   | 3     | 1      | 1         | 1         |
| 20–23   | 4     | 1      | 2         | 1         |
| 24+     | 5+    | 1      | 3+        | 1         |

The host can override Mafia, Detective, and Vigilante counts via `/settings`
before `/begin`. Doctor count is always 1.

---

## 7. How the Doctor's blind save works

Each night the Doctor privately picks one alive player (including themselves,
with no self-save limit) to protect — completely blind, with no information
about the Mafia's target. If the Doctor's choice matches the Mafia's kill
target that night, the kill is blocked and no one dies. The group is told
"no one died tonight" with no hint about who was targeted or saved.

---

## 8. How the Vigilante works

The Vigilante is a Civilian-aligned special role available at 9+ players.
They receive a night-action keyboard just like the Doctor, but their action
is an independent kill rather than a save. Rules:

- They have **exactly one kill shot** for the entire game.
- It can be used on **any night** — they choose when.
- The kill resolves **independently** of the Mafia kill: both can happen
  in the same night (two deaths), or only one, or neither.
- If they skip a night (ignore the keyboard), they keep their shot for later.
- **Friendly fire is possible** — the bot reveals the target's role on death
  regardless of whether the Vigilante guessed correctly.
- The Doctor **cannot** save a Vigilante target (saves only block the Mafia kill).

---

## 9. How Mafia coordinate

All living Mafia members learn each other's identities at game start. During
each night window, any message a Mafia member sends to the bot in DM is
forwarded to every other living Mafia member labeled with the sender's name.
Kill votes are submitted separately via an inline keyboard and are also
echoed to teammates.

**Kill resolution:** most-voted target wins; ties broken randomly. If no
Mafia member votes in time, a random alive non-Mafia player is targeted.

---

## 10. The parity win condition

- **Civilians win** the instant zero Mafia remain alive.
- **Mafia win** the instant alive Mafia ≥ alive non-Mafia (2v2, 1v1, etc.).
  The game ends immediately — even mid-night — as soon as parity is reached.

---

## 11. New features

### /alive
Posts the current list of alive players with a count. Works at any point
during an active game.

### /myrole
Send this to the bot in a **private DM** to get your role card re-sent.
Useful if you lost the original message or just need a reminder.

### Live vote tally
During the Day Vote phase, a second "Live vote tally" message is posted in
the group and edited in real-time as each player votes, showing who has how
many votes so far.

### Spectator mode
Players not in the game can use `/watch` in the group chat to opt in as
spectators. They receive:
- Game event announcements (night results, eliminations, etc.)
- The ghost chat relay (messages from dead players)
- The game-over announcement

Use `/unwatch` to stop. Spectators cannot vote or take night actions.
The spectator list is cleared when the game ends.

### /theme \<text\>
Host runs `/theme Wild West showdown` (or any flavor text) before `/begin`.
That text is prepended to every player's role DM in italics, setting the
mood for the game without affecting any rules. Clear with `/theme` (no args).

### Role-filtered leaderboard
```
/score              — overall rankings
/score mafia        — ranked by Mafia wins
/score doctor       — ranked by saves
/score detective    — ranked by correct IDs
/score vigilante    — ranked by Vigilante kills
```

### Win streaks
The leaderboard tracks current and best win streaks per player. A 🔥 emoji
and streak count appear next to names with an active streak of 2+.

### MVP award
After each game, the bot awards an MVP badge based on outstanding
performance:
- Doctor: most saves
- Detective: most Mafia correctly identified
- Vigilante: correctly shot a Mafia member
- Mafia: led the winning Mafia team

### Minimum votes threshold
In `/settings`, the host can set a minimum number of votes required to
eliminate anyone (default: 1). If the top candidate doesn't reach the
threshold, no elimination happens that round. Useful for large groups to
prevent 1-vote eliminations.

---

## 12. Admin / host controls

| Command | Description |
|---|---|
| `/settings` | Cycle Mafia/Detective/Vigilante counts, timer lengths, min-vote threshold |
| `/theme <text>` | Set custom flavor text for role DMs (lobby only) |
| `/kick @user` | Remove a player (treated as dead if mid-game) |
| `/pause` / `/resume` | Pause/resume active timers |
| `/endgame` | Force-end the game, reveal all roles |

If the host dies or is kicked mid-game, host privileges automatically
transfer to the next-earliest-joined alive player and the group is notified.

---

## 13. Commands summary

| Command | Where | Description |
|---|---|---|
| `/start` | DM | Say hello / open DM channel |
| `/newgame` | Group | Open a lobby (auto-cancels in 7 min) |
| `/join` | Group | Join the lobby |
| `/begin` | Group | Host starts (6+ players) |
| `/settings` | Group | Host configures game (lobby only) |
| `/theme <text>` | Group | Host sets flavor text (lobby only) |
| `/alive` | Group | Show alive player list |
| `/myrole` | DM | Re-send your role card |
| `/watch` | Group | Spectate the game |
| `/unwatch` | Group | Stop spectating |
| `/kick @user` | Group | Host removes a player |
| `/pause` / `/resume` | Group | Host pauses/resumes timers |
| `/endgame` | Group | Host force-ends the game |
| `/rematch` | Group | Quick restart with same group |
| `/score [role]` | Group | Show leaderboard (optional role filter) |
| `/help` | Anywhere | Rules + command list |

---

## 14. Crash recovery & limits

The bot saves the full game state to `mafia_bot.db` (SQLite, created
automatically on first run, always in the same folder as `bot.py`) after
every state-changing action.

On startup it scans for saved snapshots and resumes automatically, posting
a notice in the relevant group.

**Limits:**
- In-flight timers restart fresh (full duration) rather than resuming
  mid-countdown. Votes already submitted before the crash are preserved.
- Night-action keyboards and discussion prompts are re-sent on recovery.
- Spectators are persisted across restarts in the `spectators` DB table.
- If a snapshot fails to parse it is discarded and logged.

---

## 15. Project structure

```
mafia-bot/
├── bot.py            # Telegram handlers, timers, message routing
├── game.py           # Pure game-logic state machine
├── roles.py          # Role definitions + scaling formula
├── db.py             # SQLite: leaderboard, snapshots, spectators
├── requirements.txt
├── .env.example
└── README.md
```

`game.py` has zero Telegram imports — all network calls live in `bot.py`.
This keeps the rules independently testable.
