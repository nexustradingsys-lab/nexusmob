import os
from pathlib import Path

from dotenv import load_dotenv


PACKAGE_DIR = Path(__file__).resolve().parent
BASE_DIR = PACKAGE_DIR.parent
if os.getenv("KITE_SCANNER_LOAD_DOTENV", "1") != "0":
    load_dotenv(BASE_DIR / ".env")

EXCHANGE = "NSE"
HISTORY_DAYS = 90
CANDLE_COUNT = 50
MA_LENGTH = 10
REQUESTS_PER_SEC = 3
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 2
STOCK_FILE = Path(
    os.getenv("KITE_SCANNER_STOCK_FILE", PACKAGE_DIR / "stocks.json")
).resolve()
SESSION_FILE = BASE_DIR / "data" / "kite_session.json"
OUTPUT_DIR = Path(
    os.getenv(
        "KITE_SCANNER_DAILY_ARCHIVE_PATH",
        os.getenv("KITE_DAILY_ARCHIVE_PATH", BASE_DIR / "output"),
    )
).resolve()

BUCKETS = {
    "short_7_9": (7, 9),
    "medium_10_15": (10, 15),
    "long_16_plus": (16, None),
}
