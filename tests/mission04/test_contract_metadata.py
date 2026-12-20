from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest

from app.mission04.contract_metadata import ContractMetadataError, load_contract_metadata


_PATH = Path("deploy/contracts/mission04-operator-contracts.json")
_AT = datetime.fromisoformat("2026-12-21T09:00:00+05:30")


def _load(path, at=_AT):
    return load_contract_metadata(path, trading_at=at, reference_at=at, max_age=timedelta(days=1))


def test_operator_metadata_selects_exact_contract_without_catalogue():
    selected = _load(_PATH)
    assert selected.symbol == "NIFTY27JANFUT"
    assert selected.expiry.isoformat() == "2027-01-25"
    assert selected.lot_size == 65
    assert selected.tick_size == Decimal("0.10")


def test_operator_metadata_remains_valid_until_expiry_without_age_limit():
    at = datetime.fromisoformat("2027-01-19T10:00:00+05:30")
    selected = load_contract_metadata(
        _PATH, trading_at=at, reference_at=at, max_age=None
    )
    assert selected.symbol == "NIFTY27JANFUT"
    assert selected.expiry.isoformat() == "2027-01-25"


def test_expired_operator_metadata_is_rejected_without_age_limit(tmp_path):
    metadata = json.loads(_PATH.read_text(encoding="utf-8"))
    metadata["contracts"][1]["expiry"] = "2027-01-18"
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps(metadata), encoding="utf-8")
    at = datetime.fromisoformat("2027-01-19T10:00:00+05:30")
    with pytest.raises(ContractMetadataError, match="expired"):
        load_contract_metadata(path, trading_at=at, reference_at=at, max_age=None)


def test_future_verification_is_rejected_without_age_limit(tmp_path):
    metadata = json.loads(_PATH.read_text(encoding="utf-8"))
    metadata["verified_at"] = "2026-12-22T09:00:00+05:30"
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ContractMetadataError, match="future-dated"):
        load_contract_metadata(path, trading_at=_AT, reference_at=_AT, max_age=None)


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.update(verified_at="2026-12-19T00:00:00+05:30"),
        lambda value: value.update(verified_at="2026-12-22T00:00:00+05:30"),
        lambda value: value.update(source=""),
        lambda value: value["contracts"][1].update(exchange="NSE"),
        lambda value: value["contracts"][1].update(lot_size=0),
        lambda value: value["contracts"][1].update(tick_size="NaN"),
        lambda value: value["contracts"][1].update(expiry="2027-02-25"),
        lambda value: value["contracts"].pop(1),
        lambda value: value["contracts"].append(deepcopy(value["contracts"][0])),
    ],
)
def test_invalid_or_stale_operator_metadata_fails_closed(tmp_path, change):
    metadata = json.loads(_PATH.read_text(encoding="utf-8"))
    change(metadata)
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ContractMetadataError):
        _load(path)


def test_oversized_or_missing_metadata_fails_closed(tmp_path):
    path = tmp_path / "contracts.json"
    with pytest.raises(ContractMetadataError):
        _load(path)
    path.write_text(" " * 16_385, encoding="utf-8")
    with pytest.raises(ContractMetadataError, match="size limit"):
        _load(path)


def test_duplicate_json_keys_are_rejected(tmp_path):
    path = tmp_path / "contracts.json"
    path.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
    with pytest.raises(ContractMetadataError):
        _load(path)


def test_unsupported_date_fails_closed(tmp_path):
    metadata = json.loads(_PATH.read_text(encoding="utf-8"))
    at = datetime.fromisoformat("2027-02-21T09:00:00+05:30")
    metadata["verified_at"] = at.isoformat()
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ContractMetadataError, match="No approved"):
        _load(path, at)
