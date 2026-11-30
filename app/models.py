"""ORM models: shows, issued receipts and borrow requests."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Show(Base):
    __tablename__ = "shows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    protection_khz: Mapped[int] = mapped_column(Integer, nullable=False)
    # [{mic: 1, primary: 500, backups: [..]}, ...]
    mics: Mapped[list] = mapped_column(JSON, nullable=False)
    solvable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # sorted distinct frequencies, [] when unsolvable
    reserve: Mapped[list] = mapped_column(JSON, nullable=False)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)


class Claim(Base):
    __tablename__ = "claims"
    __table_args__ = (UniqueConstraint("show_id", "mic", name="uq_claim_show_mic"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    show_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    mic: Mapped[int] = mapped_column(Integer, nullable=False)
    frequency_khz: Mapped[int] = mapped_column(Integer, nullable=False)
    order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class Borrow(Base):
    __tablename__ = "borrows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    show_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    frequency_khz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False)
    borrowed_khz: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shortfall_mics: Mapped[list | None] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
