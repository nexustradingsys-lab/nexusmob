from datetime import timedelta

from app.mission04.models import Signal


class IntrabarSignal(Signal):
    def _validate_opportunity(self) -> None:
        elapsed = self.opportunity_at - self.candle_b_open_at
        if not timedelta(0) <= elapsed < timedelta(minutes=15):
            raise ValueError("Mission 05 signal must occur within candle B.")
