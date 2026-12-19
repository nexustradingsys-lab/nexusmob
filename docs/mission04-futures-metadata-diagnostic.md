# Mission 04 futures metadata diagnostic

The diagnostic is an operator-triggered, read-only Kite operation. It is not
run by FastAPI startup, the reminder scheduler, or the paper worker. Do not run
it without explicit approval for a Kite profile verification and instrument
master request.

## Invocation

```powershell
python -m app.mission04 futures-metadata-check --confirm-read-only-kite-request
```

The acknowledgement flag is checked before Kite authentication or network
access. The command uses the existing profile-verified, read-only Kite adapter
in diagnostic-only mode and calls only `instruments()`. It does not need the
trading calendar or trading thresholds, and does not place, modify, or cancel
orders. Kite API credentials and an authenticated persisted/bootstrap session
must be available through the approved local secret/session loader. Missing
credentials or session state are reported as a configuration requirement
without attempting authentication.

## Output

The command emits deterministic JSON with a UTC capture timestamp, the NFO
futures and NIFTY record counts, and an aggregate count of NFO futures that
lack usable explicit classification metadata. For each explicitly identified
NIFTY future, it reports presence and sanitized values only for exchange,
segment, instrument type, trading symbol, expiry, lot size, tick size,
underlying, and contract cycle. Instrument-token presence is a boolean; the
token value is never emitted.

Missing/invalid fields and classification conflicts are reported per record.
Inconsistent duplicate-token classifications are also reported as an aggregate
count across NFO futures, with conflicts marked on any relevant NIFTY records.
Only explicit `underlying` or exact `name` metadata can identify NIFTY;
`tradingsymbol` is never used for identity or monthly/weekly classification.
Unrelated instrument rows, unknown fields, credentials, and session data are
never included in the output.
