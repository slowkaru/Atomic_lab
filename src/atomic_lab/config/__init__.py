"""Application configuration and persistent settings.

This module holds the reliability-critical tuning knobs introduced by Phase 8
(production backup and disk-space admission). They are intentionally plain
module constants so the values are easy to read, test and hard-code overrides
into, and each one can be overridden at launch with an environment variable for
operators who need to raise or lower a limit without a rebuild.

Nothing here activates the staged v12 -> v13 upgrade: ``MIGRATION_UPGRADE_ENABLED``
lives in :mod:`atomic_lab.storage.database` and stays ``False``.
"""

from __future__ import annotations

import math
import os

__all__ = [
    "BACKUP_DIRECTORY_NAME",
    "BACKUP_RETENTION",
    "BACKUP_DISK_SAFETY_MARGIN",
    "IMPORT_DISK_SAFETY_MARGIN",
    "IMPORT_GROWTH_FACTOR",
    "MAX_DATABASE_BYTES",
]


def _validate_int_env(raw: str, name: str, default: int | None) -> int:
    """Validate and parse an integer environment variable.

    Rules:
    - Must be parseable as a whole number (no "3.5" strings).
    - Must be finite (reject NaN, infinity).
    - Must be >= 1 (retention and max-database-byte guards).
    """
    stripped = raw.strip()

    # Reject empty/whitespace-only values early (caller handles None)
    if not stripped:
        return default

    # Reject float-looking strings for integer settings (e.g. "3.5", ".5")
    # Allow leading sign, then digits, but reject if there's a dot or 'e'/'E'
    has_dot = "." in stripped.lower()
    has_e = any(c in stripped for c in "eE")
    if has_dot or has_e:
        raise ValueError(
            f"environment variable '{name}' must be a valid integer, got '{stripped}'"
        )

    # Reject NaN and infinity strings – they are not finite integers
    lowered = stripped.lower()
    if lowered == "nan" or lowered in ("inf", "-inf", "+inf"):
        raise ValueError(
            f"environment variable '{name}' must be a finite integer, got '{stripped}'"
        )

    # Parse directly as int to avoid float precision loss (handles arbitrarily large ints)
    try:
        value = int(stripped)
    except ValueError:
        raise ValueError(
            f"environment variable '{name}' must be a valid integer, got '{stripped}'"
        )

    # Retention and max-database-byte must be at least 1
    if value < 1:
        raise ValueError(
            f"environment variable '{name}' must be >= 1, got {value}"
        )

    return value


def _env_int(name: str, default: int | None) -> int:
    """Read an integer environment variable with documented defaults.

    Returns *default* when the variable is unset, empty, or consists only of
    whitespace.  Raises ``ValueError`` for any value that fails validation.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return _validate_int_env(raw, name, default)


def _validate_float_env(raw: str, name: str, default: float) -> float:
    """Validate and parse a float environment variable.

    Rules:
    - Must be parseable as a float.
    - Must be finite (reject NaN, +/-inf).
    - Must be > 0 (safety margins and growth factors).
    """
    stripped = raw.strip()

    if not stripped:
        return default

    try:
        value = float(stripped)
    except ValueError:
        raise ValueError(
            f"environment variable '{name}' must be a valid number, got '{stripped}'"
        )

    # Reject non-finite floats (NaN, +/-inf)
    if not math.isfinite(value):
        raise ValueError(
            f"environment variable '{name}' must be a finite number, got '{stripped}'"
        )

    # Must be positive
    if value <= 0:
        raise ValueError(
            f"environment variable '{name}' must be > 0, got {value}"
        )

    return value


def _env_float(name: str, default: float) -> float:
    """Read a float environment variable with documented defaults.

    Returns *default* when the variable is unset, empty, or consists only of
    whitespace.  Raises ``ValueError`` for any value that fails validation.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return _validate_float_env(raw, name, default)


#: Sub-directory, beside the database file, where automatic backups live.
BACKUP_DIRECTORY_NAME = "backups"

#: How many verified backups to keep. The newest verified backup and the only
#: remaining verified backup are always retained regardless of this value.
BACKUP_RETENTION = _env_int("ATOMIC_LAB_BACKUP_RETENTION", 5)

#: Extra headroom, as a fraction of the estimate, required on top of the raw
#: estimate before a backup / index build / migration is admitted. Guards
#: against an estimate that is slightly optimistic and against the volume
#: filling up while the operation runs.
BACKUP_DISK_SAFETY_MARGIN = _env_float("ATOMIC_LAB_BACKUP_SAFETY_MARGIN", 0.10)

#: Same idea for imports, which grow the database and every index on it.
IMPORT_DISK_SAFETY_MARGIN = _env_float("ATOMIC_LAB_IMPORT_SAFETY_MARGIN", 0.10)

#: Conservative bytes stored per byte of source PGN: a game's parsed rows, its
#: Explorer positions and the resulting index growth typically exceed the raw
#: PGN size several times over. Deliberately not optimistic.
IMPORT_GROWTH_FACTOR = _env_float("ATOMIC_LAB_IMPORT_GROWTH_FACTOR", 4.0)

#: Optional hard ceiling on the database size in bytes. ``None`` (the default)
#: means "limited only by free disk space". When set, an import whose projected
#: database size would exceed it is refused before any game is stored.
MAX_DATABASE_BYTES = _env_int("ATOMIC_LAB_MAX_DATABASE_BYTES", None)
