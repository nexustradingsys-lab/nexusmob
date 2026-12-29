from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Mapping
from zoneinfo import ZoneInfo

from app.mission04.kite_market_data import KiteReadOnlyMarketDataAdapter
from app.mission04.market_data import MarketDataStaleError
from app.mission04.models import require_aware


_IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class SpotMetadata:
    records: tuple[Mapping[str, object], ...]
    fetched_at: datetime


class KiteSpotOnlyMarketData(KiteReadOnlyMarketDataAdapter):
    """Verify the index directly, without loading or selecting a futures contract."""

    def verify(self, reference_at: datetime):
        status = super().verify(reference_at)
        if status.authenticated:
            self._quote_payload("NSE:NIFTY 50", 256265)
            self._metadata = SpotMetadata(
                records=(MappingProxyType({
                    "exchange": "NSE", "segment": "INDICES", "instrument_type": "EQ",
                    "tradingsymbol": "NIFTY 50", "instrument_token": 256265,
                }),),
                fetched_at=reference_at,
            )
        return status

    def _assert_fresh_snapshot(self, master, reference_at: datetime) -> None:
        require_aware(reference_at, "reference_at")
        if (
            reference_at < master.fetched_at
            or reference_at.astimezone(_IST).date() != master.fetched_at.astimezone(_IST).date()
        ):
            raise MarketDataStaleError("Verified spot identity is future-dated or from another day.")
        max_age = self.policy.master_freshness.max_age
        if max_age is not None and reference_at - master.fetched_at > max_age:
            raise MarketDataStaleError("Verified spot identity is stale.")

    def fetch_contract_metadata(self, reference_at: datetime):
        raise RuntimeError("Mission 05 does not select futures contracts.")

    def fetch_futures_quote(self, instrument):
        raise RuntimeError("Mission 05 does not quote futures contracts.")

    def spot_instrument(self, reference_at: datetime):
        return self._resolve_spot(reference_at=reference_at)
