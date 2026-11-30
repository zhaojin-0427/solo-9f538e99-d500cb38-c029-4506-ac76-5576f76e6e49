"""Pydantic request / response schemas."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class MicInput(BaseModel):
    mic: int = Field(..., ge=1, description="microphone number (positive integer)")
    primary: int = Field(..., description="primary frequency, integer kHz")
    backups: list[int] = Field(
        ..., description="idle backup frequencies usable by this mic, integer kHz"
    )

    @field_validator("backups")
    @classmethod
    def _dedupe_backups(cls, v: list[int]) -> list[int]:
        seen: set[int] = set()
        out: list[int] = []
        for f in v:
            if f not in seen:
                seen.add(f)
                out.append(f)
        return out


class ShowCreate(BaseModel):
    protection_khz: int = Field(..., ge=1, description="protection gap, integer kHz")
    mics: list[MicInput] = Field(..., min_length=2, max_length=6)

    @field_validator("mics")
    @classmethod
    def _unique_mic_numbers(cls, v: list[MicInput]) -> list[MicInput]:
        ids = [m.mic for m in v]
        if len(set(ids)) != len(ids):
            raise ValueError("mic numbers must be unique")
        distinct: set[int] = set()
        for m in v:
            distinct.update(m.backups)
        if len(distinct) > 12:
            raise ValueError(
                f"at most 12 distinct backup frequency points allowed "
                f"({len(distinct)} supplied)"
            )
        return v


class ClaimCreate(BaseModel):
    mic: int = Field(..., ge=1, description="microphone number claiming a backup")


class BorrowRequest(BaseModel):
    frequency_khz: int | None = Field(
        default=None,
        description="unused reserve point the neighbouring hall wants to borrow; "
        "omit to let the API pick any lendable point",
    )


class ClaimOut(BaseModel):
    receipt_id: int
    show_id: int
    mic: int
    frequency_khz: int
    order: int
    reused: bool = Field(..., description="true when a repeated claim returned the original receipt")
    remaining_reserve: list[int]
    active: dict[str, int]


class BorrowOut(BaseModel):
    approved: bool
    requested_khz: int | None
    borrowed_khz: int | None
    shortfall_mics: list[int]
    reason: str | None
    remaining_reserve: list[int]
    active: dict[str, int]


class ShowOut(BaseModel):
    show_id: int
    solvable: bool
    protection_khz: int
    mics: list[dict]
    reserve: list[int]
    reason: str | None
    claims: list[dict]
    borrows: list[dict]
    remaining_reserve: list[int]
    active: dict[str, int]
