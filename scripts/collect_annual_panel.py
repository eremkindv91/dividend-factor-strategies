"""Collect fiscal-year statements and independently evidenced market inputs."""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import math
from pathlib import Path
import sqlite3

from .build_data_foundry import download_database
from .moex_http import MoexHTTP, MoexTransportError
from .verified_annual_panel import ARTIFACT, MIN_SECURITIES, PANEL, ROOT, VERIFICATION, assess, digest

CACHE = ROOT / ".cache/annual-panel"
ISS = "https://iss.moex.com/iss"
METRICS = {
    "fin.revenue": "revenue_mln", "fin.net_income": "net_profit_mln",
    "fin.total_equity": "equity_mln", "fin.total_assets": "assets_mln",
    "fin.operating_cash_flow": "CFO_", "fin.cash_and_equivalents": "cash_mln",
    "fin.interest_bearing_debt": "total_debt_mln", "fin.ebitda": "ebitda_mln",
}
CORE = {"revenue_mln", "net_profit_mln", "equity_mln", "assets_mln"}
REVIEWED = {"reviewed", "reviewed_owner_approved", "reviewed_primary_source",
            "reviewed_precision_source", "reviewed_historical_snapshot"}
STOCKS = {"equity_mln", "assets_mln", "cash_mln", "total_debt_mln"}


def atomic(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def json_bytes(payload):
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def date_value(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def financial_rows(database, year, today, observed_by=None):
    """Select complete core metrics from a single reviewed document and basis."""
    end = f"{year}-12-31"
    end_date = date.fromisoformat(end)
    buckets = defaultdict(lambda: defaultdict(dict))
    editions = defaultdict(list)
    columns = ",".join("?" for _ in METRICS)
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        cursor = db.execute(f"""SELECT f.ticker,f.metric_code,f.period_key,f.payload,e.payload
            FROM facts f JOIN evidence e ON e.id=f.source_id
            WHERE f.period_end=? AND f.period_key IN (?,?) AND f.status='canonical'
              AND f.metric_code IN ({columns})""",
            (end, f"{year}-FY", f"ASOF:{end}", *METRICS))
        for ticker, code, period, raw, evidence in cursor:
            fact, source = json.loads(raw), json.loads(evidence)
            field = METRICS[code]
            dims = fact.get("dimensions") or {}
            basis = fact.get("accounting_basis")
            if (period.startswith("ASOF:") != (field in STOCKS)
                    or (field not in STOCKS and fact["period"].get("start") != f"{year}-01-01")
                    or fact.get("currency") != "RUB" or fact.get("unit") not in {"currency", "RUB"}
                    or basis != "IFRS" or fact.get("consolidation_scope") != "consolidated"
                    or fact.get("has_source_conflict") or fact.get("review_status") not in REVIEWED
                    or set(dims) - {"business_segment","geography"}
                    or dims.get("business_segment","all") != "all"
                    or dims.get("geography","group") not in {"all","group"}):
                continue
            url, doc = source.get("official_url"), source.get("document_id")
            if not isinstance(url,str) or not url.startswith("https://") or not doc:
                continue
            published = date_value(source.get("published_at"))
            available = published or date_value(source.get("reviewed_at")) or observed_by
            if (available is None or not end_date < available <= today
                    or fact.get("value") is None or not math.isfinite(float(fact["value"]))):
                continue
            identity = ("sha256",source["sha256"]) if source.get("sha256") else ("document_id",doc)
            key = (basis, identity)
            number = Decimal(str(fact["value"])) / 1_000_000
            buckets[ticker][key].setdefault(field, {})[number] = fact["source_id"]
            editions[ticker,key].append((available, url, doc, published))
    result = {}
    for ticker, documents in buckets.items():
        valid = []
        for key, fields in documents.items():
            if not CORE <= fields.keys() or any(len(fields[k]) != 1 for k in CORE):
                continue
            tags = editions[ticker,key]
            available, url, doc, _ = max(tags,key=lambda x:(x[0],x[1],x[2]))
            dates = {tag[3] for tag in tags if tag[3] is not None}
            published = next(iter(dates)) if len(dates)==1 else None
            valid.append(((available,key[0],url,doc,published),fields))
        if not valid:
            continue
        newest = max(key[0] for key, _ in valid)
        current = [item for item in valid if item[0][0] == newest]
        if len({tuple(next(iter(row[k])) for k in sorted(CORE)) for _, row in current}) != 1:
            continue
        (available, basis, url, doc, published), fields = max(
            current, key=lambda item: (len(item[1]), item[0][2], item[0][3]))
        values = {k: str(next(iter(value))) for k,value in fields.items() if len(value)==1}
        if Decimal(values["assets_mln"]) <= 0:
            continue
        result[ticker] = (values, {
            "period_end": end, "period_type": "FY", "basis": basis,
            "normalized_currency": "RUB", "monetary_unit": "million",
            "source_url": url, "document_id": doc, "available_by": available.isoformat(),
            **({"published_at": published.isoformat()} if published else {}),
            "source_ids": {k: next(iter(fields[k].values())) for k in values},
        })
    return result


def verified_financial_export(paths, year, today):
    """Import reviewed excerpts of an exact annual edition with row-level citations."""
    out, conflicts = {}, set()
    if isinstance(paths, Path):
        paths = (paths,)
    for row in (row for path in paths for row in json.loads(path.read_bytes())):
        day = date_value(row.get("published_at") or row.get("available_by"))
        if (row.get("period_end") != f"{year}-12-31" or day is None
                or not date(year,12,31) < day <= today
                or row.get("basis") != "IFRS" or row.get("scope") != "consolidated"
                or row.get("normalized_currency") != "RUB" or row.get("monetary_unit") != "million"
                or not str(row.get("source_url", "")).startswith("https://")):
            continue
        values = {k:v for k,v in row.get("values",{}).items() if k in METRICS.values()}
        locators = row.get("locators", {})
        if (not CORE <= values.keys() or not all(locators.get(k) for k in values)
                or not all(Decimal(str(v)).is_finite() for v in values.values())
                or Decimal(str(values["assets_mln"])) <= 0):
            continue
        ticker = row["ticker"]
        if ticker in out and out[ticker][0] != values:
            conflicts.add(ticker)
        evidence = {k:v for k,v in row.items() if k != "values"}
        evidence["period_type"] = "FY"
        evidence.setdefault("source_provider", "reviewed_official_report")
        out[ticker] = (values,evidence)
    return {t:v for t,v in out.items() if t not in conflicts}


def share_class_reports(statements, registry):
    """Share only issuer-level facts with an independently identified share class."""
    result = dict(statements)
    for inn, shares in registry["issuers"].items():
        sources = [r for r in shares if r["type"]=="common_share" and r["secid"] in statements]
        if len(sources) != 1:
            continue
        ordinary = sources[0]
        values, evidence = statements[ordinary["secid"]]
        for share in shares:
            ticker = share["secid"]
            if share["type"] != "preferred_share" or ticker in result:
                continue
            result[ticker] = (dict(values),dict(
                evidence, issuer_ticker=ordinary["secid"], issuer_inn=inn,
                security_isin=share["isin"], share_class_source=registry["source"]))
    return result


def moex_table(payload, name, columns):
    block = payload.get(name) or {}
    if not set(columns) <= set(block.get("columns", [])) or not isinstance(block.get("data"), list):
        raise ValueError(f"ISS returned no valid {name} table")
    return [dict(zip(block["columns"], row, strict=True)) for row in block["data"]]


def close_prices(year, tickers):
    """Read official ruble-board closes in the final seven calendar days."""
    http = MoexHTTP(attempts=2, read_timeout=12)
    end = date(year,12,31)
    url = f"{ISS}/history/engines/stock/markets/shares/boards/TQBR/securities.json"
    prices = {}
    for day in (end-timedelta(days=i) for i in range(7)):
        start = 0
        while True:
            payload = http.get_json(url, params={"date":day.isoformat(),"start":start,"iss.meta":"off"})
            rows = moex_table(payload,"history",("SECID","TRADEDATE","CLOSE"))
            if not rows:
                break
            for row in rows:
                t = row["SECID"]
                if t in tickers and t not in prices and row["TRADEDATE"] == day.isoformat() and row["CLOSE"]:
                    close = float(row["CLOSE"])
                    if math.isfinite(close) and close > 0:
                        prices[t] = {"value":close,"date":day.isoformat(),"url":url+"?date="+day.isoformat()}
            start += len(rows)
            if start > 10000:
                raise ValueError("MOEX history pagination did not end")
        if tickers <= prices.keys():
            break
    return prices


def dividends_for(ticker, year, today, splits):
    # Preserve currency and errors. The display-layer loader filters non-RUB
    # rows and cannot distinguish them from a verified zero.
    url = f"{ISS}/securities/{ticker}/dividends.json"
    payload = MoexHTTP(attempts=2, read_timeout=12).get_json(url, params={"iss.meta":"off"})
    rows = moex_table(payload,"dividends",("secid","registryclosedate","value","currencyid"))
    if len(rows) >= 100 or payload.get("dividends.cursor"):
        raise ValueError("Dividend response may be paginated")
    accepted = {}
    for row in rows:
        day = date_value(row["registryclosedate"])
        if day is None or row["secid"] != ticker:
            raise ValueError("Unidentified dividend event")
        if day.year != year:
            continue
        value = row["value"]
        if row["currencyid"] not in {"RUB","SUR"} or not math.isfinite(float(value)) or float(value)<0:
            raise ValueError("Unresolved dividend currency or amount")
        if day in accepted and accepted[day] != Decimal(str(value)):
            raise ValueError("Ambiguous dividend events for one registry date")
        accepted[day] = Decimal(str(value))
    # The caller independently confirmed trading in this exact security. A
    # successful, schema-checked empty table can therefore encode zero events.
    adjusted = []
    for day, value in accepted.items():
        for split_date, factor in splits:
            if day < split_date:
                value /= factor
        adjusted.append(value)
    return {"value":str(sum(adjusted, Decimal(0))),"observed":today.isoformat(),
            "through":f"{year}-12-31","url":url}


def year_splits(year):
    url = f"{ISS}/statistics/engines/stock/splits.json"
    payload = MoexHTTP(attempts=2, read_timeout=12).get_json(url, params={"iss.meta":"off"})
    result = defaultdict(list)
    for row in moex_table(payload,"splits",("tradedate","secid","before","after")):
        day = date_value(row["tradedate"])
        if day and day.year == year:
            factor = Decimal(str(row["after"])) / Decimal(str(row["before"]))
            if not factor.is_finite() or factor <= 0:
                raise ValueError("Invalid corporate action ratio")
            action = (day,factor)
            if action not in result[row["secid"]]:
                result[row["secid"]].append(action)
    return result


def load_market(path, year, today):
    payload = json.loads(path.read_bytes()) if path.exists() else {}
    if payload.get("year") != year:
        return {"year":year, "prices":{}, "dividends":{}}
    # Local snapshots may supplement confirmed prices and verified full dividend
    # histories. A broker observation alone cannot supply a missing zero.
    end = date(year,12,31)
    valid = {"year":year, "prices":{}, "dividends":{}}
    for ticker, price in payload["prices"].items():
        day = date_value(price["date"])
        if (day and end-timedelta(days=6) <= day <= end and
                math.isfinite(float(price["value"])) and float(price["value"]) > 0
                and (price["url"].startswith(ISS+"/history/")
                     or price["url"] == f"{ISS}/engines/stock/markets/shares/boards/TQBR/securities/{ticker}/candles.json")):
            valid["prices"][ticker] = price
    for ticker, div in payload["dividends"].items():
        seen = date_value(div["observed"])
        if (date_value(div["through"]) == end and seen and end < seen <= today
                and div["url"] == f"{ISS}/securities/{ticker}/dividends.json"
                and math.isfinite(float(div["value"])) and float(div["value"]) >= 0):
            valid["dividends"][ticker] = div
    return valid


def candidate(base, year, statements, market, dataset):
    raw = base.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(raw, newline=""))
    history, previous, prior_labels = [], {}, {}
    for row in reader:
        yr = int(row["year"])
        if yr < year:
            history.append(row)
            prior_labels[row["ticker"],yr] = row.get("div_paid_flag")
        if yr == year - 1:
            previous[row["ticker"]] = row
    reports = {}
    for ticker in sorted(statements.keys() & previous.keys()):
        values, evidence = statements[ticker]
        row = dict(values, ticker=ticker, year=year, sector=previous[ticker].get("sector") or "")
        price = market["prices"].get(ticker)
        div = market["dividends"].get(ticker)
        report = dict(evidence)
        if price:
            row["price_end"] = price["value"]
            report["price_evidence"] = price
        if div:
            row["dps_rub"] = div["value"]
            row["div_paid_flag"] = int(Decimal(div["value"]) > 0)
            streak = row["div_paid_flag"]
            cursor = year - 1
            if streak:
                while prior_labels.get((ticker,cursor)) in {"1","1.0"}:
                    streak += 1
                    cursor -= 1
                if prior_labels.get((ticker,cursor)) not in {"0","0.0"}:
                    streak = None
            row["div_streak"] = streak
            report["dividend_evidence"] = div
        history.append(row)
        reports[ticker] = report
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=reader.fieldnames, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(history)
    data = out.getvalue().encode()
    return data, {"feature_year":year, "panel_sha256":digest(data), "dataset":dataset,
                  "dividend_events_through":f"{year}-12-31" if any(
                      "dividend_evidence" in item for item in reports.values()) else None,
                  "reports":reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, help="Local Data Foundry SQLite; no download")
    parser.add_argument("--verified-reports", type=Path,
                        default=ROOT/"data/mapping/verified_annual_reports.json")
    parser.add_argument("--moex-reports", type=Path,
                        default=ROOT/"data/mapping/moex_annual_reports.json")
    parser.add_argument("--issuer-shares", type=Path,
                        default=ROOT/"data/mapping/annual_issuer_shares.json")
    parser.add_argument("--market-input",type=Path,help="Local verified MOEX export in collector cache format")
    parser.add_argument("--offline",action="store_true")
    parser.add_argument("--promote",action="store_true",help="Replace live input pair only after the readiness gate")
    parser.add_argument("--output",type=Path,default=CACHE)
    parser.add_argument("--year",type=int)
    args = parser.parse_args()
    today = datetime.now(timezone.utc).date()
    year = args.year or max(2026, today.year - 1)
    args.output.mkdir(parents=True,exist_ok=True)
    artifact = json.loads(ARTIFACT.read_bytes())
    if year < int(artifact["meta"]["feature_year"]) or date(year,12,31) >= today:
        status = {"feature_year":year,"ready":False,
                  "reason":"Год ещё не завершён или старше активного прогноза."}
        atomic(args.output / "status.json", json_bytes(status))
        print(json.dumps(status,ensure_ascii=False))
        return
    if args.offline and not args.database:
        parser.error("--offline требует --database")
    if args.database:
        database, dataset, observed = args.database, {"source":"local SQLite"}, None
    else:
        try:
            print("Получаем версию Data Foundry и проверяем кеш SQLite.", flush=True)
            database, export = download_database(download_seconds=300)
        except (OSError,ValueError,KeyError) as error:
            print(f"Экспорт Data Foundry недоступен: {type(error).__name__}", flush=True)
            database, dataset, observed = None, {"source":"unavailable"}, None
        else:
            dataset = export["dataset"]
            observed = date_value(dataset.get("published_at"))
    direct = financial_rows(database,year,today,observed) if database else {}
    supplemental = verified_financial_export(args.verified_reports, year, today)
    moex_reports = verified_financial_export(args.moex_reports, year, today)
    supplemental = {**moex_reports, **supplemental}
    statements = dict(direct)
    conflicts = set()
    for ticker, (values,evidence) in supplemental.items():
        if ticker not in direct:
            statements[ticker] = (values, evidence)
            continue
        for key in CORE:
            official = Decimal(str(values[key]))
            foundry = Decimal(str(direct[ticker][0][key]))
            # Compare at the precision of the published figure in RUB millions.
            quantum = Decimal(1).scaleb(min(0, official.as_tuple().exponent))
            if abs(official - foundry) > quantum / 2:
                conflicts.add(ticker)
                break
    for ticker in conflicts:
        statements.pop(ticker)
    before_classes = set(statements)
    statements = share_class_reports(statements,json.loads(args.issuer_shares.read_bytes()))
    watch = {r["ticker"] for r in artifact["tickers"]}
    relevant = watch & statements.keys()
    market_path = args.output / "market.json"
    market = load_market(market_path,year,today)
    if args.market_input:
        fallback = load_market(args.market_input,year,today)
        for key in ("prices","dividends"):
            for ticker, row in fallback[key].items():
                market[key].setdefault(ticker,row)
    if len(relevant) >= MIN_SECURITIES and not args.offline:
        if relevant - market["prices"].keys():
            try:
                market["prices"].update(close_prices(year,relevant-market["prices"].keys()))
            except (MoexTransportError,ValueError) as error:
                print(f"Годовые котировки недоступны: {type(error).__name__}")
        missing = sorted(t for t in relevant & market["prices"].keys()
                         if t not in market["dividends"]
                         or (today-date.fromisoformat(market["dividends"][t]["observed"])).days >= 30)
        splits = {}
        if missing:
            try:
                splits = year_splits(year)
            except (MoexTransportError,ValueError,TypeError,ArithmeticError) as error:
                print(f"Сплиты MOEX недоступны: {type(error).__name__}")
                missing = []
        def collect(ticker):
            try:
                return ticker, dividends_for(ticker,year,today,splits.get(ticker,[]))
            except (MoexTransportError, ValueError, TypeError):
                return ticker, None
        with ThreadPoolExecutor(max_workers=6) as pool:
            for start in range(0,len(missing),12):
                batch = list(pool.map(collect,missing[start:start+12]))
                market["dividends"].update((ticker,row) for ticker,row in batch if row)
                if len(batch)==12 and not any(row for _,row in batch):
                    break
    atomic(market_path,json_bytes(market))
    data, proof = candidate(PANEL,year,statements,market,dataset)
    draft, manifest = args.output / "panel.csv", args.output / "manifest.json"
    atomic(draft,data)
    atomic(manifest,json_bytes(proof))
    verdict = assess(draft,manifest,artifact,today)
    panel_universe = watch & proof["reports"].keys()
    count_prices = len(panel_universe & market["prices"].keys())
    count_dividends = len(panel_universe & market["dividends"].keys())
    status = {"financial_reports":len(relevant),
              "panel_securities":len(panel_universe), "reference_universe":len(watch),
              "input_coverage": {key: round(count / max(len(watch), 1), 6)
                                 for key, count in {**dict.fromkeys(CORE, len(panel_universe)),
                                                    "price_end":count_prices,
                                                    "div_paid_flag":count_dividends}.items()},
              "data_foundry_reports":len(watch & direct.keys()),
              "additional_reviewed_report_securities":len(watch & (before_classes - direct.keys())),
              "moex_report_securities":sum(
                  proof["reports"][t].get("source_provider") == "moex_datamcp_disclosures"
                  and not proof["reports"][t].get("issuer_ticker") for t in panel_universe),
              "additional_share_classes":len(watch & (statements.keys() - before_classes)),
              "financial_conflicts":sorted(watch & conflicts),"prices":len(relevant & market["prices"].keys()),
              "dividend_histories":len(relevant & market["dividends"].keys()), **verdict}
    atomic(args.output / "status.json",json_bytes(status))
    print(json.dumps(status,ensure_ascii=False))
    if args.promote and verdict["ready"]:
        if VERIFICATION.exists():
            prior = json.loads(VERIFICATION.read_bytes())
            if prior.get("feature_year") == year and prior["reports"].keys() - proof["reports"].keys():
                print("Новый срез потерял ранее проверенные строки. Действующая панель сохранена.")
                return
        # A digest mismatch blocks training even if execution is interrupted
        # between replacements. Git commits both files together after QA.
        atomic(PANEL,data)
        atomic(VERIFICATION,json_bytes(proof))


if __name__ == "__main__":
    main()
