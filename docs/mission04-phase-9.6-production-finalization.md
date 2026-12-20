# Mission 04 Phase 9.6 - Production Configuration Finalization

**Historical record:** its instrument-master and runtime-setting requirements
are superseded by the [current runtime matrix](mission04-runtime-configuration-matrix.md).

## Scope and verdict

This document finalizes local production-configuration requirements only. It does not authorize deployment, create secrets, start Mission 04, call Kite, or change production.

**Final readiness verdict: NOT READY FOR DEPLOYMENT.** Timestamp semantics and the local 2026 calendar are verified. Production calendar mounting, policy approvals, live tick-size evidence, the operator secret, active Compose identity, and deployment authorization remain human prerequisites.

## 1. Calendar packaging

Verified local artifact:

- `data/mission04/nse_equity_derivatives_calendar_2026.json`
- SHA-256: `6225AC4C5629A0C5BA13E5A5AC6D3B140683A15116AA1A88F4CC45445E0C6670`
- Schema: `schema_version=1`
- Calendar year: `2026`
- Segment: `NSE_EQUITY_DERIVATIVES`
- Effective range: `2026-01-01` through `2026-12-31`

The artifact has 245 open weekdays, 19 closed dates, and two special sessions:

- 2026-02-01: 09:15-15:30 IST, Mission 04 result `OPEN`.
- 2026-11-08: 14:20-15:40 IST, Mission 04 result `CLOSED` because it does not cover 09:45-15:00 IST.

### Production installation procedure

1. Obtain separate written acceptance of the calendar artifact and every cited source.
2. Copy the artifact during an approved maintenance operation from the reviewed repository copy to:
   - Host: `/opt/nexus-mobile/calendars/nse_equity_derivatives_calendar_2026.json`
   - Container: `/var/lib/nexus-mobile/calendars/nse_equity_derivatives_calendar_2026.json`
3. Apply host ownership/mode suitable for UID:GID `10001:10001`. A least-privilege target is a file readable by the application user, for example owner `root`, group `10001`, mode `0440`; confirm host/container UID mapping and SELinux/AppArmor policy before choosing it. Do not make it writable or world-readable.
4. Add the file to the reviewed Compose override as a read-only bind mount:

   ```yaml
   services:
     nexus-mobile:
       volumes:
         - /opt/nexus-mobile/calendars/nse_equity_derivatives_calendar_2026.json:/var/lib/nexus-mobile/calendars/nse_equity_derivatives_calendar_2026.json:ro
   ```

5. Set `MISSION04_CALENDAR_PATH=/var/lib/nexus-mobile/calendars/nse_equity_derivatives_calendar_2026.json` in `/opt/nexus-mobile/.env` only after operator approval.
6. Preflight only: verify readable file, SHA-256 match, schema and segment with `TradingCalendar.from_file`, application UID read access, and `OPEN/CLOSED/UNVERIFIED` behavior for representative dates.
7. Do not deploy until the target year's amendments and special sessions have been rechecked.

### Expiry and replacement

- Record a new review before `effective_to`.
- Obtain the next annual NSE F&O holiday notice and relevant amendment/special-session circulars.
- Generate a separate artifact with a new `calendar_version`, `calendar_year`, effective range, source references, and real timezone-aware `verified_at`.
- Validate all classified dates and keep the previous artifact available for rollback.
- Change `MISSION04_CALENDAR_PATH` and mount atomically through approved deployment.

## 2. Final policy approval matrix

| Setting | Implementation constraint | Supported/recommended value | Evidence | Human approval | Consequence of wrong value |
|---|---|---|---|---|---|
| `MISSION04_CALENDAR_MAX_AGE_SECONDS` | Positive integer; no code upper bound; stale/future verification timestamps become `UNVERIFIED` | Candidate `604800` (7 days) for local calendar review cadence | Existing test/documentation convention; not an NSE policy | **Required** | Too short: false `UNVERIFIED`; too long: stale amendments can remain accepted |
| `MISSION04_MASTER_MAX_AGE_SECONDS` | Positive integer; master freshness is checked against its fetched timestamp | Candidate `86400` (24 hours) only | Kite instrument dump is daily; implementation supports a daily refresh pattern | **Required** | Too short: valid data rejected; too long: stale/expired contracts may be selected |
| `MISSION04_FUTURES_QUOTE_MAX_AGE_SECONDS` | Positive integer; source timestamp must exist and be within the max age | Candidate `30` seconds only | Matches existing 30-second paper-CMP monitoring design | **Required** | Too short: valid quotes rejected; too long: stale CMP may drive paper entry/monitoring |
| `MISSION04_PRICE_TICK` | Positive finite decimal; selected futures `tick_size` must equal this policy value exactly | No fixed value | Kite instrument master for the selected contract | **Required** | Tick mismatch blocks entry or permits an incorrectly aligned paper price |
| `MISSION04_QUOTE_CLOCK_SKEW_SECONDS` | Non-negative integer; rejects future-dated source/receipt timestamps beyond skew | Candidate `1` only | Existing synthetic tests; no measured host-clock evidence | **Required** | Too low: valid quotes rejected; too high: stale/future quotes may be accepted |
| `MISSION04_MAX_HISTORY_RANGE_SECONDS` | Positive integer; code maximum `22500` seconds | Candidate `22500` seconds for one regular session | Implementation ceiling is exactly 6h15m | **Required** | Above ceiling is rejected; too low can omit required recovery or setup candles |
| `MISSION04_REGULAR_SESSION_SOURCE_REFERENCE` | Non-empty string; code records it but does not validate authority | `https://www.nseindia.com/market-data/market-timings` with approved circular reference | Official NSE market-timing source | **Required** | A false source can make the operating policy unauditable |
| `REQUEST_TIMEOUT_SECONDS` | Integer `1`-`15` for the diagnostic | `10` | Existing `Settings.from_env` default | Operator latency approval if changed | Too low: timeouts; too high: diagnostic deadline risk |
| `MISSION04_CANDLE_TIMESTAMP_SEMANTICS` | Exactly `UNVERIFIED` or `CANDLE_OPEN` | `CANDLE_OPEN` | Phase 9.4B observed opening-label Kite timestamps with 15-minute OHLC evidence | Verified, but production enablement requires deployment authorization | `UNVERIFIED` blocks strategy candle use; a wrong semantics setting shifts candle boundaries |
| `MISSION04_NAIVE_TIMESTAMP_TIMEZONE` | Optional recognized IANA timezone; unset/unknown behavior is fail-closed | Unset | Observed Kite values are timezone-aware `+05:30` | No value required | Supplying it unnecessarily can reinterpret malformed or naive data |

No test fixture value is production authorization.

## 3. Futures instrument validation

The spot instrument resolver requires exactly one NIFTY 50 record matching:

- Exchange `NSE`
- Segment `INDICES`
- Instrument type `EQ`
- Exact tradingsymbol `NIFTY 50`

The futures resolver requires:

- Exchange `NFO`
- Segment `NFO-FUT`
- Instrument type `FUT`
- Canonical underlying `NIFTY`
- Contract cycle `MONTHLY`
- Positive instrument token
- Positive lot size
- Explicit positive `tick_size`
- Valid ISO expiry

Selection rule:

- Through the 23rd of a month: prefer that calendar month's monthly contract.
- From the 24th: prefer the next calendar month's monthly contract.
- Reject expired contracts.
- If the preferred month is unavailable, select the earliest unexpired monthly contract in a later month.
- Reject duplicate contracts or duplicate symbols for the same month.

Freshness:

- The master fetch timestamp must be supplied and timezone-aware.
- A future timestamp or age above the approved master-max-age rejects the master.
- Empty, malformed, duplicate, missing-lot, missing-expiry, or missing-tick rows are rejected.

Lot and tick metadata:

- Lot size is taken only from the selected instrument-master row and stored with the paper trade. Quantity must equal exactly one lot.
- Tick size is taken only from the selected instrument-master row.
- `MISSION04_PRICE_TICK` must be set to that exact decimal.
- The entry quote record must match the selected token, expiry, lot size, underlying, and cycle; a mismatch blocks paper entry.

Rollover:

- The resolver reselects the contract using the current trading date.
- Existing open paper trades retain their stored contract snapshot.
- Contract/expiry/symbol/token/lot mismatches are blocked rather than silently migrated.
- No live order or contract mutation method is involved.

## 4. Diagnostic operator secret checklist

Secret implementation:

- Secret name: `mission04_diagnostic_operator_token`
- Environment fallback: `MISSION04_DIAGNOSTIC_OPERATOR_TOKEN`
- Docker/host source in the local override: `/opt/nexus-mobile/secrets/mission04_diagnostic_operator_token.txt`
- Container mount: `/run/secrets/mission04_diagnostic_operator_token`
- Minimum: at least 32 UTF-8 bytes; application checks byte length, not entropy

Provisioning checklist:

- [ ] Generate a dedicated high-entropy token in the approved secret manager.
- [ ] Never place it in Git, `.env`, shell arguments/history, logs, tickets, or chat.
- [ ] Materialize it only at the approved host source path.
- [ ] Restrict the host directory and file to trusted administrators and UID/GID `10001:10001` or an verified equivalent.
- [ ] Use a read-only least-privilege file/mount; verify mode and owner without reading or hashing the token.
- [ ] Keep the Compose secret declaration in the active reviewed merge.
- [ ] Verify startup loads the secret; do not report the value.

Authentication behavior:

- Missing/unreadable/shorter-than-32-byte value: HTTP 503, authorization unavailable.
- Missing/wrong/malformed/duplicate bearer credential: HTTP 401.
- Private-network and operator authorization dependencies both remain mandatory.

Rotation:

1. Provision a new secret in the approved secret manager.
2. Atomically replace the host secret file with unchanged least-privilege access.
3. Recreate/restart only after deployment approval; startup-loaded settings require container refresh.
4. Update the authorized operator reference and retire the old token.
5. Never expose old or new values during validation.

## 5. Production Compose preparation

Verified local project/Compose facts:

- Active base: `/opt/nexus-mobile/compose.option-a.yaml`
- Active environment: `/opt/nexus-mobile/.env`
- Active service/container: `nexus-mobile`
- Local candidate project name: `nexus-mobile`
- Mission 04 additive override: `/opt/nexus-mobile/compose.mission04-diagnostic.override.yaml`
- The override only adds the operator secret and must be merged with the actual active base; the calendar mount and policy variables require an additional separately reviewed Compose/file change.

The active OCI Compose project name and shell/environment interpolation inputs must be confirmed by approved host evidence. They must not be inferred from a local candidate.

Future validation-only invocation:

```sh
docker compose \
  --project-directory /opt/nexus-mobile \
  --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml \
  config --quiet
```

If approved evidence establishes `nexus-mobile` as the active project name, replace `$VERIFIED_ACTIVE_COMPOSE_PROJECT` with `nexus-mobile`. If it does not, stop.

Future application invocation, only after separate deployment authorization:

```sh
docker compose \
  --project-directory /opt/nexus-mobile \
  --project-name "$VERIFIED_ACTIVE_COMPOSE_PROJECT" \
  --env-file /opt/nexus-mobile/.env \
  -f /opt/nexus-mobile/compose.option-a.yaml \
  -f /opt/nexus-mobile/compose.mission04-diagnostic.override.yaml \
  up -d nexus-mobile
```

Preflight:

- [ ] Confirm active Compose base identity and original interpolation inputs.
- [ ] Confirm active project name and exactly one `nexus-mobile` replica.
- [ ] Confirm existing image, container name, user, restart policy, network, ports, healthcheck, Kite/OpenAI secrets, and volumes.
- [ ] Confirm the additive override still changes only the operator-secret declaration plus any separately reviewed calendar mount.
- [ ] Confirm required policy values and calendar path exist, but do not print secret values.
- [ ] Confirm the image and container run as the approved application identity.
- [ ] Record rollback image and Compose/env/secret-source state without exposing secrets.

Rollback:

- Restore the verified previous Compose base and environment.
- Restore/retain the previous reviewed override and secret source.
- Preserve external volumes and auth data.
- Recreate only the existing `nexus-mobile` service with the rollback image after approved validation.
- Do not reset, clean, or delete archives/volumes.
