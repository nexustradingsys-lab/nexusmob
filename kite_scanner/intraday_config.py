import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parents[1]
INTERVAL = "15minute"
MARKET_OPEN = "09:15"
MARKET_CLOSE = "15:30"
MIN_CURRENT_DAY_CANDLES = 1
MIN_COMBINED_CANDLES = 19
HISTORICAL_LOOKBACK_DAYS = 16
INTRADAY_OUTPUT_DIR = Path(
    os.getenv(
        "KITE_SCANNER_INTRADAY_ARCHIVE_PATH",
        os.getenv("KITE_INTRADAY_ARCHIVE_PATH", BASE_DIR / "output" / "intraday"),
    )
).resolve()
