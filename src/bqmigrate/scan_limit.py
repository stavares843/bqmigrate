"""The most one query job of a migration may bill, which BigQuery enforces before it scans."""

from __future__ import annotations

from decimal import Decimal
from typing import ClassVar, override

from pydantic import BaseModel, ConfigDict, PositiveInt


class ScanLimit(BaseModel):
    """A cap on what one query job may bill, in tebibytes, set as the job's `maximum_bytes_billed`.

    BigQuery refuses a job that would bill more before it scans anything, so a statement that would
    cost more than expected fails instead of running.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    BYTES_PER_TEBIBYTE: ClassVar[int] = 2**40
    # BigQuery's US on-demand list price for a tebibyte billed. It only states a limit's cost in dollars.
    PRICE_PER_TEBIBYTE_DOLLARS: ClassVar[Decimal] = Decimal("6.25")

    tebibytes: PositiveInt

    @property
    def maximum_bytes_billed(self) -> int:
        """The limit in bytes, as BigQuery's `maximum_bytes_billed` takes it."""
        return self.tebibytes * self.BYTES_PER_TEBIBYTE

    @property
    def cost_dollars(self) -> Decimal:
        """What a job billing the whole limit costs at the on-demand list price."""
        return self.tebibytes * self.PRICE_PER_TEBIBYTE_DOLLARS

    @override
    def __str__(self) -> str:
        return f"{self.tebibytes} TiB, about ${self.cost_dollars:,.2f}"
