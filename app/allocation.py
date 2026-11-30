"""Frequency allocation core.

All frequencies are integer kHz. A set of *active* frequencies is compliant
when:

1. every two active frequencies are at least ``protection`` kHz apart;
2. for every ordered pair of active frequencies f1, f2, each third-order
   intermodulation product 2*f1 - f2 (and the symmetric 2*f2 - f1) is at least
   ``protection`` kHz away from every *third* active frequency (i.e. excluding
   the pair that generated the product).
"""
from __future__ import annotations

from itertools import combinations


def _abs(x: int) -> int:
    return x if x >= 0 else -x


def compliant(freqs: list[int], protection: int) -> bool:
    """Return True if the active frequency set satisfies spacing + IMD3 rules."""
    active = list(freqs)
    # Rule 1: pairwise protection gap.
    for a, b in combinations(active, 2):
        if _abs(a - b) < protection:
            return False

    # Rule 2: 2f1 - f2 and 2f2 - f1 against every third frequency.
    for f1, f2 in combinations(active, 2):
        products = (2 * f1 - f2, 2 * f2 - f1)
        for f3 in active:
            if f3 == f1 or f3 == f2:
                continue
            for p in products:
                if _abs(p - f3) < protection:
                    return False
    return True


def _candidate_universe(mics: list[dict]) -> list[int]:
    universe: set[int] = set()
    for m in mics:
        universe.update(m["backups"])
    return sorted(universe)


def reserve_feasible(
    reserve: set[int],
    mics: list[dict],
    primaries: dict[int, int],
    protection: int,
) -> bool:
    """Check the game requirement for a candidate reserve set.

    For every first-failing mic ``a`` there must be a usable frequency
    ``x_a`` (a's own backup list ∩ reserve), such that after a switches to
    x_a, *every* other mic c can afterwards switch to some still-unused
    reserve frequency from its own list, yielding a fully compliant active
    set. x_a stays fixed ("first mic never re-tunes").
    """
    mics_by_id = {m["mic"]: m for m in mics}
    others_all = [m["mic"] for m in mics]

    for a in others_all:
        remaining_primaries = [
            primaries[mid] for mid in others_all if mid != a
        ]
        options_a = sorted(set(mics_by_id[a]["backups"]) & reserve)
        ok_a = False
        for x_a in options_a:
            if not compliant(remaining_primaries + [x_a], protection):
                continue

            # After a switches: can every other mic c be served afterwards,
            # using only reserve points other than x_a?
            all_good = True
            for c in others_all:
                if c == a:
                    continue
                base = [
                    primaries[mid]
                    for mid in others_all
                    if mid not in (a, c)
                ]
                options_c = sorted(
                    (set(mics_by_id[c]["backups"]) & reserve) - {x_a}
                )
                if not any(
                    compliant(base + [x_a, x_c], protection) for x_c in options_c
                ):
                    all_good = False
                    break
            if all_good:
                ok_a = True
                break
        if not ok_a:
            return False
    return True


def minimum_reserve(
    mics: list[dict], protection: int
) -> tuple[list[int] | None, str | None]:
    """Return the smallest reserve (sorted) that satisfies the game, or None."""
    primaries = {m["mic"]: m["primary"] for m in mics}

    # The primary set itself must be a compliant starting configuration.
    if not compliant(list(primaries.values()), protection):
        return None, "primary frequencies violate spacing/intermodulation constraints"

    universe = _candidate_universe(mics)
    if not universe:
        return None, "no backup frequencies supplied"

    # A mic with no usable backup point can never be served.
    for m in mics:
        if not set(m["backups"]) & set(universe):
            return None, f"mic {m['mic']} has no usable backup frequency"

    # At least one point per mic is needed (the first failure consumes one),
    # so k starts at the number of mics. Enumerate smallest sets first.
    from itertools import combinations as _comb

    for k in range(len(mics), len(universe) + 1):
        for combo in _comb(universe, k):
            if reserve_feasible(set(combo), mics, primaries, protection):
                return list(combo), None
    return None, "no reserve subset can cover every failure sequence"
