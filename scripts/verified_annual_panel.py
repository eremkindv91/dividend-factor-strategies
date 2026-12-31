"""Gate scheduled forecast refresh on an independently verified annual panel."""
from __future__ import annotations

import csv
from datetime import date
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "data/panels_final/panel_russia_final.csv"
VERIFICATION = PANEL.with_name("panel_russia_verified_annual.json")
ARTIFACT = ROOT / "model_output/forecast_rf.json"
COVERAGE_FIELDS = ("revenue_mln", "net_profit_mln", "equity_mln", "assets_mln",
                   "price_end", "div_paid_flag")
MIN_COVERAGE = .80
MIN_SECURITIES = 200
# Provenance-only fields cannot trigger training. Any exact change in a model
# input, target or roster can matter, including a historical restatement.
PROVENANCE_PREFIX = ("tax_source_", "tax_imputed_", "statutory_tax_rate_fill_method",
                     "steel_russia_source_", "steel_russia_proxy_level")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def finite(value):
    try:
        return math.isfinite(float(value))
    except (ValueError, TypeError):
        return False


def assess(panel, proof, artifact, today):
    if not proof.exists():
        return {"ready": False, "reason": "Нет манифеста проверенной годовой панели."}
    raw = panel.read_bytes()
    verified = read(proof)
    if verified.get("panel_sha256") != digest(raw):
        return {"ready": False, "reason": "SHA-256 панели не совпадает с манифестом."}
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline="")))
    keys = [(row["ticker"].strip(), int(row["year"])) for row in rows]
    if not keys or len(set(keys)) != len(keys) or any(not ticker for ticker, _ in keys):
        return {"ready": False, "reason": "Пустая панель или дубли тикер–год."}
    year = max(yr for _, yr in keys)
    year_end = date(year, 12, 31)
    latest = {t: r for (t, y), r in zip(keys, rows) if y == year}
    meta = artifact["meta"]
    if (year != verified.get("feature_year") or year < int(meta["feature_year"])
            or year_end >= today
            or not year_end <= date.fromisoformat((verified.get("dividend_events_through") or "1900-01-01")) <= today):
        return {"ready": False, "reason": "Год не завершён, не совпадает с манифестом или неполны метки выплат."}
    reports = verified.get("reports", {})
    if not isinstance(reports, dict) or set(latest) != set(reports):
        return {"ready": False, "reason": "На каждую строку нового года нужен проверенный источник."}
    for report in reports.values():
        if (report.get("period_end") != year_end.isoformat()
                or report.get("period_type") != "FY"
                or report.get("basis") not in {"IFRS", "RAS"}
                or report.get("normalized_currency") != "RUB"
                or report.get("monetary_unit") != "million"
                or not str(report.get("source_url", "")).startswith("https://")
                or not year_end <= date.fromisoformat(report.get("published_at") or report.get("available_by") or "1900-01-01") <= today):
            return {"ready": False, "reason": "Есть непроверенная дата раскрытия, период, валюта или единица измерения."}
    universe = {r["ticker"] for r in artifact["tickers"]}
    overlap = set(latest) & universe
    coverage = {
        key: round(sum(finite(latest[t].get(key)) for t in overlap) / max(len(universe), 1), 6)
        for key in COVERAGE_FIELDS
    }
    context = {"feature_year": year, "forecast_year": year + 1,
               "reference_universe": len(universe), "coverage": coverage}
    if (len(latest) < MIN_SECURITIES or min(coverage.values()) < MIN_COVERAGE
            or any(r["div_paid_flag"] not in {"0", "0.0", "1", "1.0", ""} or
                   (r["div_paid_flag"] in {"1", "1.0"} and
                    (not finite(r.get("dps_rub")) or float(r["dps_rub"]) <= 0))
                   for r in latest.values())):
        return dict(context, ready=False, reason="Недостаточное покрытие или некорректные метки выплат.")
    model_rows = [{k: v for k, v in row.items() if not k.startswith(PROVENANCE_PREFIX)}
                  for _, row in sorted(zip(keys, rows))]
    model_sha = digest(json.dumps(model_rows, sort_keys=True, ensure_ascii=False).encode())
    context.update(panel_sha256=digest(raw), model_input_sha256=model_sha)
    if model_sha == (meta.get("annual_panel") or {}).get("model_input_sha256"):
        return dict(context, ready=False, reason="Входы совпадают с последним успешным обучением.")
    return dict(context, ready=True, reason="Проверенная панель готова.")


def main():
    try:
        artifact = read(ARTIFACT)
        result = assess(PANEL, VERIFICATION, artifact, date.today())
        if "--check-artifact" in sys.argv:
            meta = artifact["meta"]
            fitted = meta.get("annual_panel") or {}
            if (not fitted.get("ready") or result.get("ready") is not False
                    or not result.get("model_input_sha256")
                    or result.get("model_input_sha256") != fitted.get("model_input_sha256")
                    or result.get("panel_sha256") != fitted.get("panel_sha256")
                    or meta.get("feature_year") != result.get("feature_year")
                    or meta.get("forecast_year") != result.get("forecast_year")):
                print("Артефакт не соответствует проверенным входам.", file=sys.stderr)
                return 1
            return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        result = {"ready": False, "reason": f"Входы не прошли проверку ({type(error).__name__})."}
    raw = json.dumps(result, ensure_ascii=False, indent=2)
    print(raw)
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write(f"ready={'true' if result['ready'] else 'false'}\n")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write(f"### Проверка годовой панели\n\n```json\n{raw}\n```\n")
    return 0 if result["ready"] or not {"--require-ready", "--check-artifact"}.intersection(sys.argv) else 1


if __name__ == "__main__":
    sys.exit(main())
