"""
game.py — State machine for one Mafia game inside a single Telegram group.

States:
  IDLE → LOBBY → NIGHT → DAY_DISC → DAY_VOTE → (win?) → ENDED
                   ↑______________|

New features vs original:
  • Vigilante role (9+ players): one-shot night kill, civilian-aligned.
  • Minimum-votes threshold (host setting): player needs ≥ N votes to be eliminated.
  • Vote tracker: live tally exposed via get_vote_tally_text().
  • /alive query helper.
  • /myrole re-send helper.
  • Spectators tracked separately in db.py (bot.py drives relay).
  • Win-streak tracking delegated to db.py.
  • Custom game theme (flavor text prepended to role DMs).
  • last_words_pending: set of player_ids awaiting a last-words DM before reveal.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

from roles import Role, Team, PlayerState, ROLE_TEAM, compute_role_counts, build_role_list


class GamePhase(Enum):
    IDLE     = auto()
    LOBBY    = auto()
    NIGHT    = auto()
    DAY_DISC = auto()
    DAY_VOTE = auto()
    ENDED    = auto()


@dataclass
class GameSettings:
    night_duration:      int  = 60
    discussion_duration: int  = 180
    voting_duration:     int  = 45
    mafia_override:      int | None = None
    detective_override:  int | None = None
    vigilante_override:  int | None = None   # None = auto (1 if ≥9 players)
    min_votes_to_elim:   int  = 1            # minimum votes needed to eliminate
    game_theme:          str  = ""           # custom flavor text (empty = none)


@dataclass
class NightRecord:
    round_num:   int
    killed:      str | None       # username or None (saved / no kill)
    role_killed: str | None
    vig_killed:  str | None = None    # Vigilante's separate kill, if any
    vig_role:    str | None = None


@dataclass
class DayRecord:
    round_num:       int
    eliminated:      str | None
    role_eliminated: str | None
    vote_tally:      dict[str, int] = field(default_factory=dict)
    tie:             bool = False
    below_threshold: bool = False   # True if top-vote didn't reach min_votes


class MafiaGame:
    """All mutable state for one game in one chat."""

    def __init__(self, chat_id: int, host_id: int, host_name: str) -> None:
        self.chat_id:   int = chat_id
        self.host_id:   int = host_id
        self.host_name: str = host_name
        self.phase:     GamePhase = GamePhase.LOBBY
        self.settings:  GameSettings = GameSettings()

        self.players:    dict[int, PlayerState] = {}
        self.join_order: list[int] = []
        self.round_num:  int = 0

        # Night state
        self.doctor_save:       int | None = None
        self.night_votes:       dict[int, int] = {}   # mafia_uid -> target_uid
        self.vigilante_target:  int | None = None     # vig's chosen kill
        self.detective_results: dict[int, str] = {}

        # Day state
        self.day_votes:     dict[int, int] = {}
        self.ready_to_vote: set[int] = set()

        # Live vote-tally message id (for in-place editing)
        self.vote_tally_msg_id: int | None = None

        # Dead players & ghosts
        self.dead_players: list[int] = []

        # Recap
        self.night_records: list[NightRecord] = []
        self.day_records:   list[DayRecord]   = []

        # Admin
        self.lobby_cancel_job: Any = None
        self.is_paused: bool = False

        # Rematch
        self.last_player_ids: list[int] = []
        self.rematch_ready:   set[int]  = set()

    # ── Lobby ─────────────────────────────────────────────────

    def add_player(self, user_id: int, username: str) -> str:
        if self.phase != GamePhase.LOBBY:
            return "wrong_phase"
        if user_id in self.players:
            return "already_joined"
        self.players[user_id] = PlayerState(
            user_id=user_id, username=username, role=Role.CIVILIAN
        )
        self.join_order.append(user_id)
        return "ok"

    def player_count(self) -> int:
        return len(self.players)

    def can_begin(self) -> bool:
        return self.player_count() >= 6

    # ── Role assignment ───────────────────────────────────────

    def assign_roles(self) -> dict[int, Role]:
        counts = compute_role_counts(
            self.player_count(),
            mafia_override=self.settings.mafia_override,
            detective_override=self.settings.detective_override,
            vigilante_override=self.settings.vigilante_override,
        )
        role_list = build_role_list(counts)
        random.shuffle(role_list)
        for uid, role in zip(self.players.keys(), role_list):
            self.players[uid].role = role
        return {uid: self.players[uid].role for uid in self.players}

    def start_game(self) -> None:
        self.assign_roles()
        self.phase = GamePhase.NIGHT
        self.round_num = 1
        self._reset_night_state()

    def _reset_night_state(self) -> None:
        self.doctor_save      = None
        self.night_votes      = {}
        self.vigilante_target = None
        self.detective_results = {}
        for p in self.players.values():
            p.night_target = None

    def _reset_day_state(self) -> None:
        self.day_votes      = {}
        self.ready_to_vote  = set()
        self.vote_tally_msg_id = None

    # ── Convenience queries ───────────────────────────────────

    def alive_players(self) -> list[PlayerState]:
        return [p for p in self.players.values() if p.is_alive]

    def alive_mafia(self) -> list[PlayerState]:
        return [p for p in self.alive_players() if p.is_mafia]

    def alive_non_mafia(self) -> list[PlayerState]:
        return [p for p in self.alive_players() if not p.is_mafia]

    def alive_ids(self) -> list[int]:
        return [p.user_id for p in self.alive_players()]

    def mafia_ids(self) -> list[int]:
        return [p.user_id for p in self.players.values() if p.is_mafia]

    def get_player(self, user_id: int) -> PlayerState | None:
        return self.players.get(user_id)

    def find_by_username(self, username: str) -> PlayerState | None:
        u = username.lstrip("@").lower()
        for p in self.players.values():
            if p.username.lstrip("@").lower() == u:
                return p
        return None

    def get_doctor(self) -> PlayerState | None:
        return next((p for p in self.players.values()
                     if p.role == Role.DOCTOR and p.is_alive), None)

    def get_detectives(self) -> list[PlayerState]:
        return [p for p in self.players.values()
                if p.role == Role.DETECTIVE and p.is_alive]

    def get_vigilante(self) -> PlayerState | None:
        return next((p for p in self.players.values()
                     if p.role == Role.VIGILANTE and p.is_alive
                     and not p.vigilante_shot_used), None)

    def alive_list_text(self) -> str:
        players = self.alive_players()
        lines = [f"{i+1}. {p.username}" for i, p in enumerate(players)]
        return f"👥 *Alive ({len(players)}):*\n" + "\n".join(lines)

    # ── Night actions ─────────────────────────────────────────

    def submit_mafia_vote(self, voter_id: int, target_id: int) -> bool:
        if self.phase != GamePhase.NIGHT:
            return False
        voter = self.get_player(voter_id)
        if not voter or not voter.is_mafia or not voter.is_alive:
            return False
        target = self.get_player(target_id)
        if not target or not target.is_alive or target.is_mafia:
            return False
        self.night_votes[voter_id] = target_id
        return True

    def submit_doctor_save(self, doctor_id: int, target_id: int) -> bool:
        if self.phase != GamePhase.NIGHT:
            return False
        doc = self.get_player(doctor_id)
        if not doc or doc.role != Role.DOCTOR or not doc.is_alive:
            return False
        target = self.get_player(target_id)
        if not target or not target.is_alive:
            return False
        self.doctor_save = target_id
        return True

    def submit_detective_investigate(self, detective_id: int, target_id: int) -> str | None:
        if self.phase != GamePhase.NIGHT:
            return None
        det = self.get_player(detective_id)
        if not det or det.role != Role.DETECTIVE or not det.is_alive:
            return None
        target = self.get_player(target_id)
        if not target or not target.is_alive or target_id == detective_id:
            return None
        result = "🔴 Mafia" if target.is_mafia else "🟢 Not Mafia"
        self.detective_results[detective_id] = result
        return result

    def submit_vigilante_kill(self, vig_id: int, target_id: int) -> bool:
        """Vigilante fires their one-shot kill. Returns True if accepted."""
        if self.phase != GamePhase.NIGHT:
            return False
        vig = self.get_player(vig_id)
        if not vig or vig.role != Role.VIGILANTE or not vig.is_alive or vig.vigilante_shot_used:
            return False
        target = self.get_player(target_id)
        if not target or not target.is_alive or target_id == vig_id:
            return False
        self.vigilante_target = target_id
        vig.vigilante_shot_used = True
        return True

    def all_night_actions_done(self) -> bool:
        mafia_done = all(
            uid in self.night_votes
            for uid in self.mafia_ids()
            if self.players[uid].is_alive
        )
        doc = self.get_doctor()
        doctor_done = (doc is None) or (self.doctor_save is not None)
        dets_done = all(d.user_id in self.detective_results for d in self.get_detectives())
        # Vigilante: done if shot already used, or if they passed, or shot submitted
        vig = next((p for p in self.players.values()
                    if p.role == Role.VIGILANTE and p.is_alive), None)
        vig_done = (vig is None or vig.vigilante_shot_used
                    or self.vigilante_target is not None)
        return mafia_done and doctor_done and dets_done and vig_done

    def resolve_night(self) -> tuple[int | None, bool, int | None]:
        """
        Resolve all night actions.
        Returns (mafia_kill_uid_or_None, was_saved, vig_kill_uid_or_None).
        Marks killed players as dead.
        """
        # 1. Mafia kill
        if self.night_votes:
            tally = Counter(self.night_votes.values())
            max_v = max(tally.values())
            top   = [t for t, v in tally.items() if v == max_v]
            kill_target = random.choice(top)
        else:
            candidates = [p.user_id for p in self.alive_non_mafia()]
            kill_target = random.choice(candidates) if candidates else None

        # 2. Doctor save
        saved = (kill_target is not None and self.doctor_save == kill_target)

        mafia_killed = None
        if kill_target and not saved:
            p = self.get_player(kill_target)
            if p:
                p.is_alive = False
                self.dead_players.append(kill_target)
                mafia_killed = kill_target

        # 3. Vigilante kill (independent of Mafia kill)
        vig_killed = None
        if self.vigilante_target:
            vp = self.get_player(self.vigilante_target)
            if vp and vp.is_alive:
                vp.is_alive = False
                self.dead_players.append(self.vigilante_target)
                vig_killed = self.vigilante_target

        return mafia_killed, saved, vig_killed

    # ── Day vote ──────────────────────────────────────────────

    def submit_day_vote(self, voter_id: int, target_id: int) -> bool:
        if self.phase != GamePhase.DAY_VOTE:
            return False
        voter = self.get_player(voter_id)
        if not voter or not voter.is_alive:
            return False
        target = self.get_player(target_id)
        if not target or not target.is_alive:
            return False
        self.day_votes[voter_id] = target_id
        return True

    def get_vote_tally_text(self) -> str:
        """Live vote tally string for the in-group tracker message."""
        if not self.day_votes:
            return "🗳️ *Vote tally:* No votes yet."
        tally: Counter = Counter(self.day_votes.values())
        lines = []
        for uid, count in tally.most_common():
            p = self.get_player(uid)
            name = p.username if p else str(uid)
            bar = "▓" * count
            lines.append(f"{bar} *{name}* — {count} vote{'s' if count != 1 else ''}")
        lines.append(f"\n_{len(self.day_votes)} of {len(self.alive_ids())} players voted_")
        return "🗳️ *Live vote tally:*\n" + "\n".join(lines)

    def all_day_votes_in(self) -> bool:
        return all(uid in self.day_votes for uid in self.alive_ids())

    def resolve_day_vote(self) -> tuple[int | None, bool, bool]:
        """
        Returns (eliminated_uid_or_None, is_tie, below_threshold).
        Marks eliminated player as dead.
        """
        if not self.day_votes:
            return None, True, False

        tally = Counter(self.day_votes.values())
        max_votes = max(tally.values())
        top = [uid for uid, v in tally.items() if v == max_votes]

        # Tie check
        if len(top) > 1:
            tally_named = {
                (self.get_player(u).username if self.get_player(u) else str(u)): v
                for u, v in tally.items()
            }
            self.day_records.append(DayRecord(
                round_num=self.round_num, eliminated=None,
                role_eliminated=None, vote_tally=tally_named, tie=True,
            ))
            return None, True, False

        eliminated_id = top[0]

        # Minimum-votes threshold check
        if max_votes < self.settings.min_votes_to_elim:
            tally_named = {
                (self.get_player(u).username if self.get_player(u) else str(u)): v
                for u, v in tally.items()
            }
            self.day_records.append(DayRecord(
                round_num=self.round_num, eliminated=None,
                role_eliminated=None, vote_tally=tally_named, below_threshold=True,
            ))
            return None, False, True

        eliminated = self.get_player(eliminated_id)
        if eliminated:
            eliminated.is_alive = False
            self.dead_players.append(eliminated_id)

        tally_named = {
            (self.get_player(u).username if self.get_player(u) else str(u)): v
            for u, v in tally.items()
        }
        self.day_records.append(DayRecord(
            round_num=self.round_num,
            eliminated=eliminated.username if eliminated else None,
            role_eliminated=eliminated.role.value if eliminated else None,
            vote_tally=tally_named,
        ))
        return eliminated_id, False, False

    # ── Win condition ─────────────────────────────────────────

    def check_win(self) -> Team | None:
        alive_m  = len(self.alive_mafia())
        alive_nm = len(self.alive_non_mafia())
        if alive_m == 0:
            return Team.CIVILIAN
        if alive_m >= alive_nm:
            return Team.MAFIA
        return None

    # ── Kick / admin ──────────────────────────────────────────

    def kick_player(self, user_id: int) -> PlayerState | None:
        player = self.players.get(user_id)
        if not player:
            return None
        if self.phase == GamePhase.LOBBY:
            del self.players[user_id]
            if user_id in self.join_order:
                self.join_order.remove(user_id)
        else:
            if player.is_alive:
                player.is_alive = False
                self.dead_players.append(user_id)
        return player

    def transfer_host_if_needed(self) -> int | None:
        host = self.get_player(self.host_id)
        if host and host.is_alive:
            return None
        for uid in self.join_order:
            p = self.get_player(uid)
            if p and p.is_alive and uid != self.host_id:
                self.host_id   = uid
                self.host_name = p.username
                return uid
        return None

    # ── Phase transitions ─────────────────────────────────────

    def begin_night(self) -> None:
        self.phase = GamePhase.NIGHT
        self.round_num += 1
        self._reset_night_state()

    def begin_day_discussion(self) -> None:
        self.phase = GamePhase.DAY_DISC
        self._reset_day_state()

    def begin_day_vote(self) -> None:
        self.phase = GamePhase.DAY_VOTE

    def end_game(self) -> None:
        self.phase = GamePhase.ENDED
        self.last_player_ids = list(self.players.keys())

    # ── Serialisation ─────────────────────────────────────────

    def to_dict(self) -> dict:
        return {
            "chat_id":   self.chat_id,
            "host_id":   self.host_id,
            "host_name": self.host_name,
            "phase":     self.phase.name,
            "round_num": self.round_num,
            "settings": {
                "night_duration":      self.settings.night_duration,
                "discussion_duration": self.settings.discussion_duration,
                "voting_duration":     self.settings.voting_duration,
                "mafia_override":      self.settings.mafia_override,
                "detective_override":  self.settings.detective_override,
                "vigilante_override":  self.settings.vigilante_override,
                "min_votes_to_elim":   self.settings.min_votes_to_elim,
                "game_theme":          self.settings.game_theme,
            },
            "players": {
                str(uid): {
                    "user_id":              p.user_id,
                    "username":             p.username,
                    "role":                 p.role.value,
                    "is_alive":             p.is_alive,
                    "vigilante_shot_used":  p.vigilante_shot_used,
                }
                for uid, p in self.players.items()
            },
            "join_order":          self.join_order,
            "dead_players":        self.dead_players,
            "night_votes":         {str(k): v for k, v in self.night_votes.items()},
            "doctor_save":         self.doctor_save,
            "vigilante_target":    self.vigilante_target,
            "detective_results":   {str(k): v for k, v in self.detective_results.items()},
            "day_votes":           {str(k): v for k, v in self.day_votes.items()},
            "ready_to_vote":       list(self.ready_to_vote),
            "vote_tally_msg_id":   self.vote_tally_msg_id,
            "last_player_ids":     self.last_player_ids,
            "rematch_ready":       list(self.rematch_ready),
            "night_records": [
                {
                    "round_num":  r.round_num, "killed": r.killed,
                    "role_killed": r.role_killed,
                    "vig_killed": r.vig_killed, "vig_role": r.vig_role,
                }
                for r in self.night_records
            ],
            "day_records": [
                {
                    "round_num":       r.round_num,
                    "eliminated":      r.eliminated,
                    "role_eliminated": r.role_eliminated,
                    "vote_tally":      r.vote_tally,
                    "tie":             r.tie,
                    "below_threshold": r.below_threshold,
                }
                for r in self.day_records
            ],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "MafiaGame":
        g = cls(d["chat_id"], d["host_id"], d["host_name"])
        g.phase     = GamePhase[d["phase"]]
        g.round_num = d["round_num"]

        s = d["settings"]
        g.settings = GameSettings(
            night_duration=s["night_duration"],
            discussion_duration=s["discussion_duration"],
            voting_duration=s["voting_duration"],
            mafia_override=s.get("mafia_override"),
            detective_override=s.get("detective_override"),
            vigilante_override=s.get("vigilante_override"),
            min_votes_to_elim=s.get("min_votes_to_elim", 1),
            game_theme=s.get("game_theme", ""),
        )

        for uid_str, pd in d["players"].items():
            uid = int(uid_str)
            ps = PlayerState(
                user_id=uid,
                username=pd["username"],
                role=Role(pd["role"]),
                is_alive=pd["is_alive"],
            )
            ps.vigilante_shot_used = pd.get("vigilante_shot_used", False)
            g.players[uid] = ps

        g.join_order          = [int(x) for x in d.get("join_order", [])]
        g.dead_players        = d.get("dead_players", [])
        g.night_votes         = {int(k): v for k, v in d.get("night_votes", {}).items()}
        g.doctor_save         = d.get("doctor_save")
        g.vigilante_target    = d.get("vigilante_target")
        g.detective_results   = {int(k): v for k, v in d.get("detective_results", {}).items()}
        g.day_votes           = {int(k): v for k, v in d.get("day_votes", {}).items()}
        g.ready_to_vote       = set(d.get("ready_to_vote", []))
        g.vote_tally_msg_id   = d.get("vote_tally_msg_id")
        g.last_player_ids     = d.get("last_player_ids", [])
        g.rematch_ready       = set(d.get("rematch_ready", []))

        for r in d.get("night_records", []):
            g.night_records.append(NightRecord(
                round_num=r["round_num"], killed=r["killed"],
                role_killed=r["role_killed"],
                vig_killed=r.get("vig_killed"), vig_role=r.get("vig_role"),
            ))
        for r in d.get("day_records", []):
            g.day_records.append(DayRecord(
                round_num=r["round_num"],
                eliminated=r.get("eliminated"),
                role_eliminated=r.get("role_eliminated"),
                vote_tally=r.get("vote_tally", {}),
                tie=r.get("tie", False),
                below_threshold=r.get("below_threshold", False),
            ))
        return g


class GameRegistry:
    def __init__(self) -> None:
        self._games: dict[int, MafiaGame] = {}

    def get(self, chat_id: int) -> MafiaGame | None:
        return self._games.get(chat_id)

    def set(self, game: MafiaGame) -> None:
        self._games[game.chat_id] = game

    def remove(self, chat_id: int) -> None:
        self._games.pop(chat_id, None)

    def all_chat_ids(self) -> list[int]:
        return list(self._games.keys())
