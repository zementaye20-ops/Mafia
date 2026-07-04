"""
roles.py — Role definitions and the player-count scaling formula.

Roles:
  MAFIA      – knows teammates; collectively votes to kill each night.
  DOCTOR     – saves one player per night (blind guess vs. Mafia target).
  DETECTIVE  – investigates one player per night; learns Mafia / Not Mafia.
  VIGILANTE  – Civilian-aligned; gets exactly ONE kill shot (night action)
               usable any night; present only at 9+ players.
  CIVILIAN   – no special night action; votes during the day.
"""

from __future__ import annotations
from dataclasses import dataclass
from enum import Enum


class Role(str, Enum):
    MAFIA      = "Mafia"
    DOCTOR     = "Doctor"
    DETECTIVE  = "Detective"
    VIGILANTE  = "Vigilante"
    CIVILIAN   = "Civilian"


class Team(str, Enum):
    MAFIA    = "Mafia"
    CIVILIAN = "Civilian"   # Doctor, Detective, Vigilante, Civilian all count


ROLE_TEAM: dict[Role, Team] = {
    Role.MAFIA:      Team.MAFIA,
    Role.DOCTOR:     Team.CIVILIAN,
    Role.DETECTIVE:  Team.CIVILIAN,
    Role.VIGILANTE:  Team.CIVILIAN,
    Role.CIVILIAN:   Team.CIVILIAN,
}

ROLE_EMOJI: dict[Role, str] = {
    Role.MAFIA:      "🔫",
    Role.DOCTOR:     "💊",
    Role.DETECTIVE:  "🔍",
    Role.VIGILANTE:  "🎯",
    Role.CIVILIAN:   "👤",
}


# ──────────────────────────────────────────────────────────────
# Scaling formula
# ──────────────────────────────────────────────────────────────

def compute_role_counts(
    player_count: int,
    mafia_override:      int | None = None,
    detective_override:  int | None = None,
    vigilante_override:  int | None = None,
) -> dict[Role, int]:
    """
    Return {Role: count} for a game with `player_count` players.

    Formula (before overrides):
        mafia      = max(2, player_count // 5)
        doctor     = 1  (always fixed)
        detective  = player_count // 8
        vigilante  = 1 if player_count >= 9 else 0
        civilian   = remainder

    Doctor count is fixed at 1 and cannot be overridden.
    Raises ValueError if the config leaves fewer than 1 Civilian.
    """
    if player_count < 6:
        raise ValueError(f"Minimum 6 players required; got {player_count}.")

    mafia_count = mafia_override if mafia_override is not None else max(2, player_count // 5)
    mafia_count = max(2, mafia_count)

    detective_count = detective_override if detective_override is not None else player_count // 8
    detective_count = max(0, detective_count)

    doctor_count = 1  # fixed

    if vigilante_override is not None:
        vigilante_count = max(0, vigilante_override)
    else:
        vigilante_count = 1 if player_count >= 9 else 0

    civilian_count = player_count - mafia_count - doctor_count - detective_count - vigilante_count
    if civilian_count < 1:
        raise ValueError(
            f"Role configuration leaves no Civilians "
            f"(players={player_count}, mafia={mafia_count}, doctor={doctor_count}, "
            f"detective={detective_count}, vigilante={vigilante_count})."
        )

    return {
        Role.MAFIA:     mafia_count,
        Role.DOCTOR:    doctor_count,
        Role.DETECTIVE: detective_count,
        Role.VIGILANTE: vigilante_count,
        Role.CIVILIAN:  civilian_count,
    }


def build_role_list(counts: dict[Role, int]) -> list[Role]:
    """Expand the counts dict into a flat list ready for random.shuffle."""
    roles: list[Role] = []
    for role, count in counts.items():
        roles.extend([role] * count)
    return roles


def role_summary(counts: dict[Role, int]) -> str:
    lines = [f"{ROLE_EMOJI[r]} {r.value}: {n}" for r, n in counts.items() if n > 0]
    return "\n".join(lines)


@dataclass
class PlayerState:
    """Runtime state for one player inside a Game."""
    user_id:   int
    username:  str
    role:      Role
    is_alive:  bool = True
    night_target: int | None = None

    # Vigilante state
    vigilante_shot_used: bool = False   # True once they fire their one kill

    @property
    def team(self) -> Team:
        return ROLE_TEAM[self.role]

    @property
    def is_mafia(self) -> bool:
        return self.role == Role.MAFIA

    @property
    def emoji(self) -> str:
        return ROLE_EMOJI[self.role]
