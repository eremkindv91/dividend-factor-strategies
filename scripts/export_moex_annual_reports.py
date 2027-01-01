"""Export four annual IFRS figures from the local MOEX DataMCP disclosure catalog."""

import argparse
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
import re
import sys

from scripts.collect_annual_panel import ARTIFACT, ISS, ROOT, atomic, date_value, json_bytes

EXPORT = ROOT / "data/mapping/moex_annual_reports.json"
FIELDS = {
    "revenue": ("revenue_mln", "income_statement", "20100"),
    "net_income": ("net_profit_mln", "income_statement", "21700"),
    "total_assets": ("assets_mln", "balance_sheet", "11000"),
    "total_equity": ("equity_mln", "balance_sheet", "12300"),
}
CURRENCY = {"руб.", "RUB"}
BASIS = "msfo-full"


def latest_filing(body, ticker, year, today):
    if body.get("reason_code") == "source_report_not_available":
        return None
    if body.get("resolved_ticker") != ticker or not isinstance(body.get("filings"), list):
        return None
    candidates = []
    for row in body["filings"]:
        accession = str(row.get("accession_number") or "")
        path = f"/iss/apps/nsd_corp_info/v1/accounting/{BASIS}/reports/{accession}"
        day = date_value(row.get("filing_date"))
        if (row.get("ticker") == ticker
                and row.get("fiscal_period") == f"{year}Y4Q"
                and row.get("period") == "annual"
                and row.get("accounting_type") == BASIS
                and row.get("filing_type") == "financial_report"
                and row.get("company_profile") not in {"bank", "insurance"}
                and row.get("currency") in CURRENCY
                and row.get("audited") is True
                and row.get("is_latest_revision") is True
                and day and date(year, 12, 31) < day <= today
                and re.fullmatch(r"[0-9]{1,16}", accession)
                and row.get("filing_url") == path):
            candidates.append((day, accession, ISS.removesuffix("/iss") + path))
    return candidates[0] if len(candidates) == 1 else None


def filing_values(body, ticker, year, accession):
    if (body.get("contract") != "normalized_financial_filing_items_v1"
            or body.get("resolved_ticker") != ticker
            or (body.get("pagination") or {}).get("next_cursor")
            or not isinstance(body.get("items"), list)):
        return None
    values, locators = {}, {}
    for item in body["items"]:
        field = item.get("normalized_field")
        if field not in FIELDS:
            continue
        key, statement, code = FIELDS[field]
        if (key in values or item.get("ticker") != ticker
                or item.get("accession_number") != accession
                or item.get("accounting_type") != BASIS
                or item.get("fiscal_period") != f"{year}Y4Q"
                or item.get("report_period") != f"{year}-12-31"
                or item.get("period") != "annual"
                or item.get("currency") not in CURRENCY
                or item.get("statement") != statement
                or item.get("source_line_code") != code):
            return None
        try:
            value = Decimal(str(item.get("normalized_value"))) / 1_000_000
        except ArithmeticError:
            return None
        if not value.is_finite() or (key == "assets_mln" and value <= 0):
            return None
        values[key] = format(value.normalize(), "f")
        locators[key] = f"MOEX CCI {statement}, строка {code}"
    return (values, locators) if len(values) == len(FIELDS) else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-system", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=EXPORT)
    parser.add_argument("--year", type=int)
    args = parser.parse_args()
    today = datetime.now(timezone.utc).date()
    year = args.year or today.year - 1
    if date(year, 12, 31) >= today:
        parser.error("Fiscal year has not closed")
    if args.year is None and year < 2026:
        print("FY2026 is still open; scheduled export skipped.")
        return
    sys.path.insert(0, str(args.research_system.resolve()))
    from research_engine.connectors.moex_datamcp import MoexDataMCPClient

    # The existing local helper handles credentials and caches the raw responses.
    logging.getLogger("research_engine.connectors.moex_datamcp").disabled = True
    client = MoexDataMCPClient(timeout=25, max_retries=0)
    artifact = json.loads(ARTIFACT.read_bytes())
    existing = json.loads(args.output.read_bytes()) if args.output.exists() else []
    records = {(r["ticker"], r["period_end"]): r for r in existing}
    period_end = f"{year}-12-31"
    accepted, failed, missing, rejected = 0, 0, 0, 0
    try:
        for ticker in sorted({r["ticker"] for r in artifact["tickers"]}):
            query = {"ticker": ticker, "accounting_type": BASIS, "period_code": f"{year}Y4Q",
                     "limit": 20, "response_detail": "full"}
            try:
                filing = latest_filing(
                    client.call("disclosures", "list_filings", query, ttl_seconds=72000)["data"]["data"],
                    ticker, year, today,
                )
                if filing is None:
                    missing += 1
                    continue
                day, accession, url = filing
                previous = records.get((ticker, period_end), {})
                if previous.get("report_id") == accession or previous.get("published_at", "") > day.isoformat():
                    continue
                result = filing_values(
                    client.call("disclosures", "list_filing_items", {
                        **query, "accession_number": accession, "normalized_fields": list(FIELDS),
                    }, ttl_seconds=72000)["data"]["data"],
                    ticker, year, accession,
                )
            except (OSError, RuntimeError, TimeoutError, ValueError, KeyError, TypeError):
                failed += 1
                if failed == 3:
                    break
                continue
            if result is None:
                rejected += 1
                continue
            values, locators = result
            records[ticker, period_end] = {
                "ticker": ticker, "period_end": period_end, "published_at": day.isoformat(),
                "scope": "consolidated", "basis": "IFRS", "normalized_currency": "RUB",
                "monetary_unit": "million", "source_url": url, "report_id": accession,
                "source_provider": "moex_datamcp_disclosures", "values": values, "locators": locators,
            }
            accepted += 1
    finally:
        client.close()
    if accepted:
        atomic(args.output, json_bytes([records[key] for key in sorted(records)]))
    print(json.dumps({"feature_year": year, "accepted": accepted, "missing_filing": missing,
                      "unavailable_calls": failed, "rejected": rejected}), flush=True)
    if failed == 3:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
