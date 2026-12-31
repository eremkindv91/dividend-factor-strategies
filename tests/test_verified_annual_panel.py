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


def test_collector_candidate_preserves_history_and_never_zeros_missing_dividends():
    import csv
    import io

    from scripts.collect_annual_panel import candidate
    with gate.PANEL.open(encoding="utf-8") as file:
        historical = next(row for row in csv.DictReader(file)
                          if row["year"] == "2024" and row["ticker"] == "DELI")
    # Verified monetary figures from DELI's FY 2025 statement, in RUB mln.
    values = {"revenue_mln":"30832","net_profit_mln":"-3734","assets_mln":"35967","equity_mln":"2454"}
    evidence = {"period_end":"2025-12-31","basis":"IFRS","available_by":"2026-03-11"}
    payload, proof = candidate(gate.PANEL,2025,{"DELI":(values,evidence)},
                               {"prices":{}, "dividends":{}},{})
    rows = list(csv.DictReader(io.StringIO(payload.decode())))
    assert [row for row in rows if row["year"] == "2024" and row["ticker"] == "DELI"] == [historical]
    assert rows[-1]["div_paid_flag"] == "" and rows[-1]["price_end"] == ""
    assert proof["panel_sha256"] == gate.digest(payload)
    assert proof["dividend_events_through"] is None


def test_official_report_fallback_is_dated_and_excludes_other_years():
    from scripts.collect_annual_panel import verified_financial_export
    path = gate.ROOT / "data/mapping/verified_annual_reports.json"
    assert "ALRS" not in verified_financial_export(path, 2025, date(2026, 12, 30))
    rows = verified_financial_export(path, 2025, date(2026, 12, 31))
    assert rows["ALRS"][0]["assets_mln"] == "699482"
    assert rows["ALRS"][1]["period_type"] == "FY"
    assert not verified_financial_export(path, 2026, date(2027, 6, 1))
