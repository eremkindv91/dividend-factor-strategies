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

from .build_data_foundry import Client, download_database
from .issuer_annual_reports import collect_issuer_reports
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


def public_financial_rows(tickers, year, today):
    """Read reviewed rows through the public MCP, without the bulk SQLite download."""
    end = f"{year}-12-31"
    codes = [code for code, field in METRICS.items() if field in CORE]
    rows = {}
    tickers = sorted(tickers)
    client = Client()
    try:
        for start in range(0, len(tickers), 10):
            batch = tickers[start:start + 10]
            query = {"metrics": codes, "periods": [f"{year}-FY", f"ASOF:{end}"],
                     "accounting_basis": "IFRS", "currency": "RUB", "mode": "table", "limit": 100}
            while batch:
                response = client.call("get_series", dict(query, companies=batch))
                missing = str(response.get("message") or "").removeprefix("Company selector: ")
                if response.get("status") != "not_found" or missing not in batch:
                    break
                batch.remove(missing)
            if not batch:
                continue
            series = list(response.get("items", []))
            cursor = response.get("page", {}).get("next_cursor")
            cursors = set()
            while cursor and cursor not in cursors:
                cursors.add(cursor)
                response = client.call("get_series", dict(query, companies=batch, cursor=cursor))
                series.extend(response.get("items", []))
                cursor = response.get("page", {}).get("next_cursor")
            if cursor:
                raise ValueError("Repeated cursor in Data Foundry annual batch")
            candidates = defaultdict(dict)
            duplicates = set()
            for item in series:
                dims = item.get("dimensions") or {}
                code = item.get("metric_code")
                ticker = item.get("ticker")
                if (ticker not in batch or code not in codes or item.get("accounting_basis") != "IFRS"
                        or item.get("consolidation_scope") != "consolidated"
                        or item.get("currency") != "RUB" or item.get("unit") not in {"currency", "RUB"}
                        or set(dims) - {"business_segment", "geography"}
                        or dims.get("business_segment", "all") != "all"
                        or dims.get("geography", "group") not in {"all", "group"}):
                    continue
                field = METRICS[code]
                period = f"ASOF:{end}" if field in STOCKS else f"{year}-FY"
                for fact in item.get("values", []):
                    if (fact.get("period") != period or fact.get("has_source_conflict")
                            or fact.get("status") not in (None, "canonical") or not fact.get("source_id")):
                        continue
                    value = Decimal(str(fact["value"])) / 1_000_000
                    if not value.is_finite() or (field == "assets_mln" and value <= 0):
                        continue
                    entry = (str(value), fact["source_id"])
                    if candidates[ticker].get(field, entry) != entry:
                        duplicates.add(ticker)
                    candidates[ticker][field] = entry
            complete = {ticker: fields for ticker, fields in candidates.items()
                        if fields.keys() == CORE and ticker not in duplicates}
            ids = sorted({sid for fields in complete.values() for _, sid in fields.values()})
            if not ids:
                continue
            evidence = {}
            for offset in range(0, len(ids), 20):
                items = client.pages("get_evidence", {"source_ids": ids[offset:offset + 20], "detail": "full"})
                evidence.update((item["source_id"], item) for item in items)
            for ticker, fields in complete.items():
                sources = [evidence.get(sid, {}) for _, sid in fields.values()]
                identities = {item.get("sha256") or item.get("document_id") for item in sources}
                urls = {item.get("official_url") for item in sources}
                seen = [date_value(item.get("reviewed_at")) for item in sources]
                if (len(identities) != 1 or None in identities or len(urls) != 1
                        or not str(next(iter(urls))).startswith("https://")
                        or any(item.get("kind") != "document" or not item.get("locator")
                               or item.get("review_status") not in REVIEWED for item in sources)
                        or any(day is None or not date(year, 12, 31) < day <= today for day in seen)):
                    continue
                rows[ticker] = ({key: value for key, (value, _) in fields.items()}, {
                    "source_url": next(iter(urls)), "document_id": sources[0].get("document_id"),
                    "source_ids": {key: sid for key, (_, sid) in fields.items()},
                    "locators": {key: evidence[sid]["locator"] for key, (_, sid) in fields.items()},
                    "available_by": max(seen).isoformat(), "source_provider": "public_data_foundry",
                    "period_type": "FY", "period_end": end, "basis": "IFRS",
                    "normalized_currency": "RUB", "monetary_unit": "million",
                })
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, StopIteration) as error:
        print(f"Публичный Data Foundry недоступен: {type(error).__name__}", flush=True)
    finally:
        client.session.close()
    return rows, client.dataset or {"source": "public Data Foundry unavailable"}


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
    watch = {r["ticker"] for r in artifact["tickers"]}
    issuer_reports, issuer_status = ({}, {}) if args.offline else collect_issuer_reports(watch, year, today)
    if args.database:
        direct = financial_rows(args.database, year, today)
        dataset = {"source": "local SQLite"}
    else:
        direct, dataset = public_financial_rows(watch, year, today)
        try:
            database, export = download_database(cached_only=True)
        except (OSError, ValueError, KeyError, StopIteration):
            pass
        else:
            observed = date_value(export["dataset"].get("published_at"))
            if not dataset.get("version") or dataset["version"] == export["dataset"].get("version"):
                direct.update(financial_rows(database, year, today, observed))
                dataset = export["dataset"]
    supplemental = verified_financial_export(args.verified_reports, year, today)
    moex_reports = verified_financial_export(args.moex_reports, year, today)
    supplemental = {**issuer_reports, **moex_reports, **supplemental}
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
              "public_issuer_checks":issuer_status,
              "public_data_foundry_reports":sum(
                  evidence.get("source_provider") == "public_data_foundry"
                  for _, evidence in direct.values()),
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
