# Mission 04 Phase 9.6 - Human Approval Sheet

No item below is approved automatically.

| Decision | Required operator entry | Status |
|---|---|---|
| 2026 calendar acceptance | Approver initials; source review date; confirm artifact SHA-256 `6225AC4C5629A0C5BA13E5A5AC6D3B140683A15116AA1A88F4CC45445E0C6670`; calendar mount path | **PENDING** |
| Calendar max age | Approved `MISSION04_CALENDAR_MAX_AGE_SECONDS` value and rationale | **PENDING** |
| Instrument-master max age | Approved `MISSION04_MASTER_MAX_AGE_SECONDS` value and refresh time/rationale | **PENDING** |
| Futures quote max age | Approved `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS` value and quote-source review | **PENDING** |
| Price tick source | Live selected monthly futures symbol/token/expiry/lot/tick-size evidence; approved `MISSION04_PRICE_TICK` | **PENDING** |
| Quote clock skew | Approved `MISSION04_QUOTE_CLOCK_SKEW_SECONDS` and host-clock evidence | **PENDING** |
| Maximum history range | Approved `MISSION04_MAX_HISTORY_RANGE_SECONDS`, maximum `22500` | **PENDING** |
| Regular-session reference | Approved NSE market-timing URL/circular and reference text | **PENDING** |
| Request timeout | Approved `REQUEST_TIMEOUT_SECONDS` in range `1`-`15` | **PENDING** |
| Candle timestamp semantics | Confirm production setting `CANDLE_OPEN`; confirm `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` remains unset | **PENDING** |
| Operator secret provisioning | Named secret owner; 32-byte-or-longer high-entropy secret; host owner/group/mode; read-only mount; rotation owner | **PENDING** |
| Active Compose identity | Confirm project name, active base, active `.env`, override merge, interpolation inputs, replica count, image, and rollback image | **PENDING** |
| Deployment authorization | Change window, approver, rollback owner, and after-deployment verification plan | **PENDING** |

## Stop conditions

Do not deploy if:

- Any policy value is missing or unsupported.
- The calendar acceptance or mount is missing.
- Tick size is not obtained from the live selected monthly futures instrument record.
- The operator secret is missing, shorter than 32 UTF-8 bytes, or not mounted read-only.
- Compose project/base/interpolation identity cannot be established.
- The active container is not exactly one approved replica.
- Rollback prerequisites are not ready.
- Any deployment approval remains pending.
