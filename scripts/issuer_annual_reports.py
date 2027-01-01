"""Read the annual IFRS statements from verified public issuer directories."""

from datetime import date
from decimal import Decimal
import hashlib
from html.parser import HTMLParser
import io
import re
import subprocess
from urllib.parse import unquote, urljoin, urlsplit
from zipfile import BadZipFile, ZipFile

import requests

MAX_BYTES = 16 * 1024 * 1024
DIRECTORIES = {
    "RTKM": ("https://www.company.rt.ru/ir/results_and_presentations/financials/IFRS/{year}/2",
             "www.company.rt.ru", r"обобщенная консолидированная финансовая отчетность за {year}(?: г\.?)?",
             "/upload/", ".zip", r"ростелеком"),
    "WUSH": ("https://whoosh-bike.ru/ir/disclose-information",
             "data.whoosh-bike.ru", r"мсфо отчетность за {year}(?: год)?",
             "/ir/Отчетность компании/", ".pdf", r"вуш холдинг"),
}
LABELS = {
    "revenue_mln": r"выручка",
    "net_profit_mln": r"(?:\(убыток\)\s*/\s*прибыль|прибыль|убыток) за (?:отчетный )?год",
    "assets_mln": r"итого актив(?:ы|ов)",
    "equity_mln": r"итого (?:собственный )?капитал",
}


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.link = None
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.link = (dict(attrs).get("href"), [])

    def handle_data(self, data):
        if self.link:
            self.link[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            href, text = self.link
            if href:
                self.links.append((href, " ".join(" ".join(text).lower().replace("ё", "е").split())))
            self.link = None


def get_bytes(session, url, limit):
    # Issuer hosts are fixed in the directory allowlist. Do not follow cross-host redirects.
    with session.get(url, timeout=(6, 12), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"Issuer HTTP {response.status_code}")
        result = bytearray()
        for chunk in response.iter_content(64 * 1024):
            result.extend(chunk)
            if len(result) > limit:
                raise ValueError("Issuer response exceeds size limit")
    return bytes(result)


def extract_pdf(document, year, issuer):
    text = subprocess.run(
        ["pdftotext", "-layout", "-f", "1", "-l", "20", "-", "-"],
        input=document, capture_output=True, timeout=20, check=True,
    ).stdout.decode()
    cover = text.split("\f", 1)[0]
    if (not re.search(issuer, cover, re.I)
            or not re.search(rf"31\s+декабря\s+{year}\b", cover, re.I)
            or not re.search(r"мсфо|международн\w* стандарт", text, re.I)):
        raise ValueError("Issuer or IFRS identification missing")
    values, locators = {}, {}
    for page, section in enumerate(text.split("\f"), 1):
        header = " ".join(section.lower().replace("ё", "е").splitlines()[:12])
        if "консолидирован" not in header:
            continue
        if "отчет о финансовом положении" in header:
            fields = ("assets_mln", "equity_mln")
        elif re.search(r"отчет о прибыл[ия]", header):
            fields = ("revenue_mln", "net_profit_mln")
        else:
            continue
        scale = re.search(r"в (тысячах|миллионах) (?:российских )?рубл", header)
        if not scale:
            continue
        year_columns = {}
        for line in section.splitlines()[:13]:
            for match in re.finditer(r"(?<!\d)20\d\d(?!\d)", line):
                if match.start() >= 53:
                    year_columns[match.group()] = match.start()
        if sorted(year_columns, key=year_columns.get) != [str(year), str(year - 1)]:
            continue
        for line in section.splitlines():
            label, *cells = re.split(r"\s{2,}", line.strip())
            if len(cells) == 3 and re.fullmatch(r"[1-9]\d?", cells[0]):
                cells = cells[1:]
            if len(cells) != 2 or not all(re.fullmatch(r"\(?-?\d[\d ,.]*\)?", cell) for cell in cells):
                continue
            for field in fields:
                if not re.fullmatch(LABELS[field], " ".join(label.lower().replace("ё", "е").split())):
                    continue
                number = cells[0].replace(" ", "").replace(",", ".").replace("(", "-").replace(")", "")
                value = Decimal(number) / (1000 if scale.group(1) == "тысячах" else 1)
                if field in values and values[field] != str(value):
                    raise ValueError("Ambiguous values within the annual report")
                values[field], locators[field] = str(value), f"PDF p. {page}: {label}"
    if values.keys() != LABELS.keys() or Decimal(values["assets_mln"]) <= 0:
        raise ValueError("Missing or unreadable statement lines")
    return values, locators


def collect_issuer_reports(tickers, year, today):
    reports, status = {}, {}
    with requests.Session() as session:
        for ticker in sorted(tickers & DIRECTORIES.keys()):
            pattern, host, title, prefix, extension, issuer = DIRECTORIES[ticker]
            directory = pattern.format(year=year)
            try:
                parser = Links()
                parser.feed(get_bytes(session, directory, 4_000_000).decode())
                matches = {}
                for href, label in parser.links:
                    url = urljoin(directory, href)
                    path = unquote(urlsplit(url).path)
                    if (urlsplit(url).scheme == "https" and urlsplit(url).netloc == host
                            and path.startswith(prefix) and path.lower().endswith(extension)
                            and re.search(title.format(year=year) + r"$", label)):
                        matches[url] = label
                if len(matches) != 1:
                    status[ticker] = "missing_or_ambiguous_link"
                    continue
                url = next(iter(matches))
                report = get_bytes(session, url, MAX_BYTES)
                if extension == ".zip":
                    with ZipFile(io.BytesIO(report), metadata_encoding="cp866") as archive:
                        candidates = [m for m in archive.infolist() if m.filename.lower().endswith(".pdf")
                                      and "отчетност" in m.filename.lower().replace("ё", "е")
                                      and m.file_size <= MAX_BYTES]
                        if len(candidates) != 1:
                            raise ValueError("Ambiguous PDF archive")
                        report = archive.read(candidates[0])
                values, locators = extract_pdf(report, year, issuer)
                observed = re.search(r"(\d{2})\.(\d{2})\.(20\d{2})", matches[url])
                evidence = {"source_url": url, "directory_url": directory, "period_type": "FY",
                            "period_end": f"{year}-12-31", "available_by": today.isoformat(),
                            "basis": "IFRS", "normalized_currency": "RUB", "monetary_unit": "million",
                            "source_provider": "public_issuer", "locators": locators,
                            "document_sha256": hashlib.sha256(report).hexdigest()}
                if observed:
                    day, month, published_year = map(int, observed.groups())
                    published = date(published_year, month, day)
                    if date(year, 12, 31) < published <= today:
                        evidence["published_at"] = published.isoformat()
                reports[ticker], status[ticker] = (values, evidence), "accepted"
            except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError, BadZipFile) as exc:
                status[ticker] = type(exc).__name__
    return reports, status
