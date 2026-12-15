from __future__ import annotations

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    school: str
    sqlite_foreign_keys: int
    sqlite_journal_mode: str
    counts: dict[str, int]
