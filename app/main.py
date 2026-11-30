"""FastAPI application: show setup, per-mic backup issuance, neighbour borrow.

Concurrency: every request transaction runs as BEGIN IMMEDIATE (see
app.db), so the read-check-write sections below execute one at a time even
when several processes share the same SQLite file. Concurrent requests
therefore always produce a result that some serial, one-by-one processing
order would also have produced.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import allocation
from app.db import get_db, init_db
from app.models import Borrow, Claim, Show
from app.schemas import BorrowOut, BorrowRequest, ClaimCreate, ClaimOut, ShowCreate, ShowOut


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Wireless Mic Frequency Allocation API",
    description=(
        "Plan minimum backup reserves under protection-gap and third-order "
        "intermodulation (2f1-f2 / 2f2-f1) constraints, issue backups per mic "
        "(max two issues per show), and handle neighbouring-hall borrow requests."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

MAX_CLAIMS = 2


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _primaries(show: Show) -> dict[int, int]:
    return {m["mic"]: m["primary"] for m in show.mics}


def _state(show: Show, db: Session) -> tuple[list[Claim], list[Borrow], list[int], dict[int, int]]:
    """Return claims, borrows, remaining reserve and current active frequencies."""
    claims = (
        db.query(Claim)
        .filter(Claim.show_id == show.id)
        .order_by(Claim.order, Claim.id)
        .all()
    )
    borrows = (
        db.query(Borrow)
        .filter(Borrow.show_id == show.id)
        .order_by(Borrow.id)
        .all()
    )
    borrowed = {b.borrowed_khz for b in borrows if b.approved and b.borrowed_khz is not None}
    issued = {c.frequency_khz for c in claims}
    remaining = sorted(f for f in show.reserve if f not in borrowed and f not in issued)

    active = _primaries(show)
    for c in claims:
        active[c.mic] = c.frequency_khz
    return claims, borrows, remaining, active


def _active_payload(active: dict[int, int]) -> dict[str, int]:
    return {str(mic): freq for mic, freq in sorted(active.items())}


def _mic_record(show: Show, mic: int) -> dict:
    return next(m for m in show.mics if m["mic"] == mic)


def _first_issue_options(
    show: Show, mic: int, reserve_available: list[int], active: dict[int, int]
) -> list[int]:
    """Compliant options for a first-time failing mic (all other mics on primary)."""
    own_backups = set(_mic_record(show, mic)["backups"])
    others_primary = [
        freq for other_mic, freq in active.items() if other_mic != mic
    ]
    out = []
    for f in sorted(set(own_backups) & set(reserve_available)):
        if allocation.compliant(others_primary + [f], show.protection_khz):
            out.append(f)
    return out


def _second_issue_options(
    show: Show,
    mic: int,
    reserve_available: list[int],
    active: dict[int, int],
    first_mic: int,
    first_freq: int,
) -> list[int]:
    """Compliant options for the second failing mic; first mic's frequency is fixed."""
    own_backups = set(_mic_record(show, mic)["backups"])
    base = [
        freq
        for other_mic, freq in active.items()
        if other_mic not in (mic, first_mic)
    ]
    out = []
    for f in sorted(set(own_backups) & set(reserve_available)):
        if allocation.compliant(base + [first_freq, f], show.protection_khz):
            out.append(f)
    return out


def _borrow_feasible(
    show: Show,
    remaining: list[int],
    active: dict[int, int],
    claims: list[Claim],
    candidate: int,
) -> list[int]:
    """Mics that would lack a compliant second issue after candidate is lent out."""
    first = claims[0]
    pool_after = [f for f in remaining if f != candidate]
    shortfall: list[int] = []
    for m in show.mics:
        mic = m["mic"]
        if mic == first.mic:
            continue
        options = _second_issue_options(
            show, mic, pool_after, active, first.mic, first.frequency_khz
        )
        if not options:
            shortfall.append(mic)
    return shortfall


def _build_show_out(show: Show, db: Session) -> ShowOut:
    claims, borrows, remaining, active = _state(show, db)
    return ShowOut(
        show_id=show.id,
        solvable=show.solvable,
        protection_khz=show.protection_khz,
        mics=show.mics,
        reserve=show.reserve,
        reason=show.reason,
        claims=[
            {
                "receipt_id": c.id,
                "mic": c.mic,
                "frequency_khz": c.frequency_khz,
                "order": c.order,
            }
            for c in claims
        ],
        borrows=[
            {
                "id": b.id,
                "approved": b.approved,
                "requested_khz": b.frequency_khz,
                "borrowed_khz": b.borrowed_khz,
                "shortfall_mics": b.shortfall_mics or [],
                "reason": b.reason,
            }
            for b in borrows
        ],
        remaining_reserve=remaining,
        active=_active_payload(active),
    )


# --------------------------------------------------------------------------- #
# endpoints
# --------------------------------------------------------------------------- #
@app.post("/shows", response_model=ShowOut, status_code=201)
def create_show(payload: ShowCreate, db: Session = Depends(get_db)) -> ShowOut:
    """Plan a show: validate primaries and compute the minimum reserve."""
    mics = [m.model_dump() for m in payload.mics]
    reserve, reason = allocation.minimum_reserve(mics, payload.protection_khz)
    solvable = reserve is not None

    show = Show(
        protection_khz=payload.protection_khz,
        mics=mics,
        solvable=solvable,
        reserve=reserve or [],
        reason=None if solvable else reason,
    )
    db.add(show)
    db.commit()
    db.refresh(show)
    return _build_show_out(show, db)


@app.get("/shows/{show_id}", response_model=ShowOut)
def get_show(show_id: int, db: Session = Depends(get_db)) -> ShowOut:
    show = db.get(Show, show_id)
    if show is None:
        raise HTTPException(status_code=404, detail="show not found")
    return _build_show_out(show, db)


@app.post("/shows/{show_id}/claims", response_model=ClaimOut)
def claim_backup(
    show_id: int, payload: ClaimCreate, db: Session = Depends(get_db)
) -> ClaimOut:
    """Issue a backup frequency to one mic; at most two issues per show."""
    show = db.get(Show, show_id)
    if show is None:
        raise HTTPException(status_code=404, detail="show not found")
    if not show.solvable:
        raise HTTPException(
            status_code=409,
            detail="show has no solution: no frequency can be claimed this show",
        )

    mic_numbers = {m["mic"] for m in show.mics}
    if payload.mic not in mic_numbers:
        raise HTTPException(status_code=404, detail=f"mic {payload.mic} not in this show")

    claims, _, remaining, active = _state(show, db)

    # Idempotency: a repeated claim by the same mic returns the original receipt.
    existing = next((c for c in claims if c.mic == payload.mic), None)
    if existing is not None:
        return ClaimOut(
            receipt_id=existing.id,
            show_id=show.id,
            mic=existing.mic,
            frequency_khz=existing.frequency_khz,
            order=existing.order,
            reused=True,
            remaining_reserve=remaining,
            active=_active_payload(active),
        )

    if len(claims) >= MAX_CLAIMS:
        raise HTTPException(
            status_code=409,
            detail=f"at most {MAX_CLAIMS} mics can be issued backups this show",
        )

    if not claims:
        options = _first_issue_options(show, payload.mic, remaining, active)
    else:
        first = claims[0]
        options = _second_issue_options(
            show, payload.mic, remaining, active, first.mic, first.frequency_khz
        )

    if not options:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "no compliant reserve frequency available for this mic",
                "mic": payload.mic,
                "remaining_reserve": remaining,
            },
        )

    chosen = options[0]  # deterministic: lowest compliant kHz
    claim = Claim(show_id=show.id, mic=payload.mic, frequency_khz=chosen, order=len(claims) + 1)
    db.add(claim)
    try:
        db.commit()
    except IntegrityError:
        # Backstop for the (show_id, mic) unique constraint: with serialized
        # transactions this is unreachable, but if a duplicate insert is ever
        # rejected the mic must still get its original receipt back, not a 500.
        db.rollback()
        existing = (
            db.query(Claim)
            .filter(Claim.show_id == show.id, Claim.mic == payload.mic)
            .one_or_none()
        )
        if existing is None:
            raise
        claims2, _, remaining2, active2 = _state(show, db)
        return ClaimOut(
            receipt_id=existing.id,
            show_id=show.id,
            mic=existing.mic,
            frequency_khz=existing.frequency_khz,
            order=existing.order,
            reused=True,
            remaining_reserve=remaining2,
            active=_active_payload(active2),
        )
    db.refresh(claim)

    claims2, _, remaining2, active2 = _state(show, db)
    return ClaimOut(
        receipt_id=claim.id,
        show_id=show.id,
        mic=claim.mic,
        frequency_khz=claim.frequency_khz,
        order=claim.order,
        reused=False,
        remaining_reserve=remaining2,
        active=_active_payload(active2),
    )


@app.post("/shows/{show_id}/borrow", response_model=BorrowOut)
def borrow_frequency(
    show_id: int, payload: BorrowRequest, db: Session = Depends(get_db)
) -> BorrowOut:
    """Neighbouring hall asks to borrow one unused reserve point.

    Allowed only between the first and the second issue. Approved only if every
    possible second failing mic still has a compliant option afterwards;
    otherwise the denied response lists the mics that would go short.
    """
    show = db.get(Show, show_id)
    if show is None:
        raise HTTPException(status_code=404, detail="show not found")
    if not show.solvable:
        raise HTTPException(status_code=409, detail="show has no solution")

    claims, borrows, remaining, active = _state(show, db)

    def _deny(reason: str, requested: int | None, shortfall: list[int] | None = None) -> BorrowOut:
        rec = Borrow(
            show_id=show.id,
            frequency_khz=requested,
            approved=False,
            borrowed_khz=None,
            shortfall_mics=shortfall or [],
            reason=reason,
        )
        db.add(rec)
        db.commit()
        _, _, rem_after, active_after = _state(show, db)
        return BorrowOut(
            approved=False,
            requested_khz=requested,
            borrowed_khz=None,
            shortfall_mics=shortfall or [],
            reason=reason,
            remaining_reserve=rem_after,
            active=_active_payload(active_after),
        )

    if len(claims) != 1:
        reason = (
            "borrow window is only open after the first issue and before the second"
            if len(claims) == 0
            else "second issue already made; reserve is closed to lending"
        )
        return _deny(reason, payload.frequency_khz)

    if payload.frequency_khz is not None:
        if payload.frequency_khz not in remaining:
            return _deny(
                "requested frequency is not an unused reserve point",
                payload.frequency_khz,
            )
        candidates = [payload.frequency_khz]
    else:
        candidates = list(remaining)

    # Find the first lendable candidate (deterministic, lowest kHz); track the
    # shortfall of each rejected one so denials can name the mics going short.
    last_shortfall: list[int] = []
    for cand in candidates:
        shortfall = _borrow_feasible(show, remaining, active, claims, cand)
        if not shortfall:
            rec = Borrow(
                show_id=show.id,
                frequency_khz=payload.frequency_khz,
                approved=True,
                borrowed_khz=cand,
                shortfall_mics=[],
                reason=None,
            )
            db.add(rec)
            db.commit()
            _, _, rem_after, active_after = _state(show, db)
            return BorrowOut(
                approved=True,
                requested_khz=payload.frequency_khz,
                borrowed_khz=cand,
                shortfall_mics=[],
                reason=None,
                remaining_reserve=rem_after,
                active=_active_payload(active_after),
            )
        last_shortfall = shortfall

    reason = "lending would leave some second-failing mic without a compliant frequency"
    return _deny(reason, payload.frequency_khz, last_shortfall)
