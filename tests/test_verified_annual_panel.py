import json
from datetime import date

from scripts import verified_annual_panel as gate
from scripts.deli_valuation import deli_valuation


def test_gate_lifecycle(tmp_path, monkeypatch):
    # Exercise the gate using the actual DELI row from the existing 2025 panel.
    monkeypatch.setattr(gate, "MIN_SECURITIES", 1)
    panel = tmp_path / "panel.csv"
    import csv
    with gate.PANEL.open(encoding="utf-8") as file:
        reader = csv.DictReader(file)
        row = next(r for r in reader if r["year"] == "2025" and r["ticker"] == "DELI")
    with panel.open("w", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=row)
        writer.writeheader()
        writer.writerow(row)
    proof = tmp_path / "verification.json"
    today = date(2026, 12, 31)
    artifact = {"meta": {"feature_year": 2024}, "tickers": [{"ticker": "DELI"}]}
    assert not gate.assess(panel, proof, artifact, today)["ready"]
    verified = {
        "panel_sha256": gate.digest(panel.read_bytes()), "feature_year": 2025,
        "dividend_events_through": "2025-12-31", "reports": {},
    }
    proof.write_text(json.dumps(verified))
    assert not gate.assess(panel, proof, artifact, today)["ready"]
    verified["reports"]["DELI"] = {
        "period_end": "2025-12-31", "period_type": "FY", "basis": "IFRS",
        "normalized_currency": "RUB", "monetary_unit": "million", "published_at": "2026-03-11",
        "source_url": "https://delimobil.ru/media/IFRS-2025_Carsharing_Russia_PJSC_Financial_statements.pdf",
    }
    proof.write_text(json.dumps(verified))
    first = gate.assess(panel, proof, artifact, today)
    assert first["ready"] and first["forecast_year"] == 2026
    # Failed training writes no fingerprint, so the exact same input can retry.
    assert gate.assess(panel, proof, artifact, today) == first
    artifact["meta"].update(annual_panel=first, feature_year=2025)
    assert not gate.assess(panel, proof, artifact, today)["ready"]


def test_deli_lease_cash_bridge():
    result = deli_valuation()
    assert result["fair_price"] is None
    assert result["assumptions"]["ttm_cfo_less_cash_capex"] == 6619
    assert result["assumptions"]["ttm_cash_after_interest_and_lease_principal"] == -5217
    assert result["assumptions"]["net_debt_including_leases"] == 34649
