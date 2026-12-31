"""Export four annual IFRS figures from public filings discovered by local MOEX DataMCP."""

import argparse
from datetime import date, datetime, timezone
from decimal import Decimal
import io
import json
import logging
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile

from scripts.collect_annual_panel import ARTIFACT, atomic, date_value, digest, json_bytes

ROOT = Path(__file__).resolve().parents[1]
EXPORT = ROOT / "data/mapping/moex_annual_reports.json"
# Additional issuer hosts are added after checking that they are public IR sites.
PUBLIC_HOSTS = {
    "e-disclosure.ru", "www.e-disclosure.ru", "moex.com", "www.moex.com",
    "company.rt.ru", "www.company.rt.ru", "nornickel.ru", "www.nornickel.ru",
    "nornik-upload.storage.yandexcloud.net", "www.alrosa.ru", "www.phosagro.ru",
    "www.lukoil.ru", "lukoil.ru", "www.gazprom.ru", "www.tatneft.ru",
    "disclosure.skrin.ru",
}
LABELS = {
    "revenue_mln": r"(?:(?:всего|итого) )?выручка(?: от продаж)?",
    "net_profit_mln": r"(?:чистая )?(?:\(убыток\) / прибыль|прибыль(?: / \(убыток\))?|\(убыток\)|убыток) за (?:год|период)|чистая прибыль",
    "assets_mln": r"(?:итого|всего|совокупные) актив(?:ы|ов)",
    "equity_mln": r"(?:итого|всего) (?:собственн(?:ый|ого) )?капитал(?:а)?",
}
MAX_BYTES = 16 * 1024 * 1024


def public_url(url):
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    return (parsed.scheme == "https" and parsed.netloc == host
            and (host in PUBLIC_HOSTS or host.endswith(".e-disclosure.ru"))
            and all(key in {"id", "type", "attempt", "guid", "rid"} and
                    re.fullmatch(r"[A-Za-z0-9-]{1,48}", value) for key, value in query))


class PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise ValueError("Redirect to an unverified document host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def pdf_bytes(url):
    if not public_url(url):
        raise ValueError("Unverified document host")
    with urllib.request.build_opener(PublicRedirects()).open(url, timeout=15) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Document too large")
    if data.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [r for r in archive.infolist()
                       if r.filename.lower().endswith(".pdf") and r.file_size <= MAX_BYTES]
            # An issuer may supply the audit opinion as a separate PDF.
            reports = [r for r in members if "отчетност" in r.filename.lower().replace("ё", "е")]
            if len(reports) == 1:
                members = reports
            if len(members) != 1 or members[0].file_size > MAX_BYTES:
                raise ValueError("Archive must contain one bounded PDF")
            data = archive.read(members[0])
    if not data.startswith(b"%PDF-"):
        raise ValueError("PDF required")
    return data


def extract(data, year):
    result = subprocess.run(
        ["pdftotext", "-layout", "-f", "1", "-l", "22", "-", "-"],
        input=data, capture_output=True, check=True, timeout=20,
    )
    text = result.stdout.decode("utf-8")
    if not re.search(r"международн.{1,5} стандарт|\bмсфо\b", text, re.I):
        raise ValueError("Document has no IFRS identification")
    values, locators, conflicts = {}, {}, set()
    for page, section in enumerate(text.split("\f"), 1):
        block = section.lower()
        header = " ".join(block.splitlines()[:20])
        if "консолидирован" not in header:
            continue
        if not re.search(r"в (?:миллионах|млн\.?) (?:российских )?руб", header):
            continue
        year_columns = {}
        for line in block.splitlines()[:13]:
            for match in re.finditer(r"(?<!\d)20\d\d(?!\d)", line):
                if match.start() >= 55:
                    year_columns[match.group()] = match.start()
        years = sorted(year_columns, key=year_columns.get)
        if years[:2] != [str(year), str(year - 1)]:
            continue
        if "отчет о финансовом положении" in header.replace("ё", "е"):
            wanted = ("assets_mln", "equity_mln")
        elif re.search(r"отч[её]т о прибыл[ия]", header):
            wanted = ("revenue_mln", "net_profit_mln")
        else:
            continue
        for line in section.splitlines():
            columns = re.split(r"\s{2,}", line.strip())
            if len(columns) < 3:
                continue
            label = columns[0]
            for field in wanted:
                if not re.fullmatch(LABELS[field], " ".join(label.lower().split())):
                    continue
                numbers = columns[1:]
                # When a note column is populated, only skip it if there are
                # more columns than the period heading and it is an integer.
                periods = len(years)
                if len(numbers) == periods + 1 and re.fullmatch(r"[1-9]\d?", numbers[0]):
                    numbers = numbers[1:]
                if len(numbers) != periods:
                    continue
                if not all(re.fullmatch(r"\(?-?\d[\d ,.]*\)?", item) for item in numbers):
                    continue
                raw = numbers[0].replace(" ", "").replace(",", ".")
                value = Decimal(raw.replace("(", "-").replace(")", ""))
                if field in values and values[field] != str(value):
                    conflicts.add(field)
                values[field], locators[field] = str(value), f"PDF p. {page}: {label}"
    if conflicts or values.keys() != LABELS.keys() or Decimal(values["assets_mln"]) <= 0:
        raise ValueError("Four unambiguous same-currency annual figures required")
    return values, locators


def filings(payload, ticker, year, today):
    body = payload.get("data", {})
    resolution = body.get("resolution") or {}
    resolved = body.get("resolved_ticker") or resolution.get("resolved_ticker")
    if body.get("status") in {"unavailable", "response_too_large", "ambiguous"}:
        raise ValueError("MOEX did not return usable filings")
    rows = body.get("filings", body.get("items", body.get("rows")))
    if not isinstance(rows, list) or (resolved is not None and resolved != ticker):
        raise ValueError("Unknown MOEX disclosure response")
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = date_value(row.get("publication_date") or row.get("published_at") or row.get("published_date"))
        accession = str(row.get("accession_number") or row.get("report_id") or "")
        url = row.get("source_url") or row.get("document_url") or row.get("url")
        if ((row.get("ticker") or resolved) == ticker
                and row.get("period_code", row.get("fiscal_period")) == f"{year}Y4Q"
                and row.get("accounting_type") == "msfo-full"
                and day and date(year, 12, 31) < day <= today
                and re.fullmatch(r"[A-Za-z0-9._-]{1,96}", accession) and public_url(url)):
            yield day, accession, url


def merge(existing, additions):
    records = {(r["ticker"], r["period_end"]): r for r in existing}
    for incoming in additions:
        key = incoming["ticker"], incoming["period_end"]
        old = records.get(key)
        if old is None or incoming["published_at"] > old["published_at"]:
            records[key] = incoming
    return [records[key] for key in sorted(records)]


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

    # MOEX credentials and raw responses stay under the local connector's control.
    logging.getLogger("research_engine.connectors.moex_datamcp").disabled = True
    client = MoexDataMCPClient(timeout=25, max_retries=0)
    artifact = json.loads(ARTIFACT.read_bytes())
    existing = json.loads(args.output.read_bytes()) if args.output.exists() else []
    additions, failed, rejected = [], 0, 0
    known = {(r["ticker"], r["published_at"], r["report_id"]) for r in existing}
    try:
        for ticker in sorted({r["ticker"] for r in artifact["tickers"]}):
            try:
                response = client.call("disclosures", "list_filings", {
                    "ticker": ticker, "accounting_type": "msfo-full",
                    "period_code": f"{year}Y4Q", "limit": 20, "response_detail": "full",
                }, ttl_seconds=20 * 3600)
            except (OSError, RuntimeError, TimeoutError, ValueError):
                failed += 1
                if failed == 3:
                    break
                continue
            candidates = {}
            try:
                documents = list(filings(response["data"], ticker, year, today))
            except (ValueError, KeyError, TypeError):
                rejected += 1
                continue
            for day, accession, url in documents:
                if (ticker, day.isoformat(), accession) in known:
                    continue
                try:
                    data = pdf_bytes(url)
                    values, locators = extract(data, year)
                    row = {
                        "ticker": ticker, "period_end": f"{year}-12-31",
                        "published_at": day.isoformat(), "scope": "consolidated",
                        "basis": "IFRS", "normalized_currency": "RUB",
                        "monetary_unit": "million", "source_url": url,
                        "report_id": accession, "document_sha256": digest(data),
                        "values": values, "locators": locators,
                    }
                    candidates.setdefault(day, []).append(row)
                except (OSError, ValueError, ArithmeticError, zipfile.BadZipFile, subprocess.SubprocessError):
                    rejected += 1
            if candidates:
                latest = candidates[max(candidates)]
                if all(row["values"] == latest[0]["values"] for row in latest):
                    additions.append(min(latest, key=lambda row: row["report_id"]))
                else:
                    rejected += 1
    finally:
        client.close()
    if additions:
        atomic(args.output, json_bytes(merge(existing, additions)))
    print(json.dumps({"feature_year": year, "accepted": len(additions),
                      "unavailable_calls": failed, "rejected": rejected}), flush=True)
    if failed == 3:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
