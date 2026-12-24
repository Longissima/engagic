"""
Dockets: a state regulatory commission's case-management system.

A docket system is a record system rather than a body's page: one commission,
tens of thousands of cases, each with filings (testimony, exhibits, rulings,
transcripts, reports) accumulating over years. Cases are listed by the
system's own case key, the only enumeration these systems expose without a
form postback, so a backfill walks the keys and a missing case is absence.

Each system kind is a class whose list_case(key) returns a RawDocket: the
caption the case page prints and its filings, each with its documents. The
adapter returns raw vendor identities; scripts/ingest_dockets.py mints ids and
writes dockets/docket_filings, and archives the documents as originals.

Which systems exist, their hosts, case ranges and owning bodies live in
data/docket_systems.json (git-ignored), keyed by system:

  kind      the class below that parses it
  base      the system's root URL
  body      the owning body's banana, or a jurisdiction block for
            scripts/ingest_publications.ensure_body to create
  range     [newest, oldest] case keys to walk
  per_year  for kinds whose keys restart yearly: the highest number to try

Public comments are separate endpoints on every system here and are not
collected: they are individuals' letters, not the record. ZIPs hold native
files and are skipped.
"""

import asyncio
import html
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

import aiohttp
from bs4 import BeautifulSoup, Tag

from config import config, get_logger
from database.id_generation import generate_docket_filing_id, generate_docket_id
from database.models import AttachmentInfo, Docket, DocketFiling
from exceptions import VendorBotWallError, VendorError, VendorHTTPError
from pipeline.protocols import MetricsCollector
from pipeline.utils import hash_attachments_fast
from vendors.adapters.base_adapter_async import AsyncBaseAdapter

logger = get_logger(__name__).bind(component="dockets_adapter")

# Bounded per-sync work so one Fetcher.sync_city() finishes cleanly inside the
# regular sweep cadence while steadily advancing leading-edge discovery and
# active-docket refresh across cycles.
DISCOVERY_MISS_LIMIT = 15
DISCOVERY_MAX_CASES = 50
ACTIVE_REFRESH_BATCH = 30
ACTIVE_TIERS = (
    (30, 6 * 3600),
    (180, 48 * 3600),
    (365, 7 * 24 * 3600),
)

SYSTEMS_FILE = Path(config.DB_DIR) / "docket_systems.json"
_ARCHIVES = {"zip", "7z", "rar"}
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


class BotWallError(VendorBotWallError):
    """A challenge page where a listing was expected: stop the system, record nothing."""


@dataclass
class RawDocument:
    url: str
    name: str


@dataclass
class RawFiling:
    vendor_filing_id: str
    filing_type: Optional[str]
    description: Optional[str]
    filer: Optional[str]
    filed_on: Optional[date]
    documents: List[RawDocument] = field(default_factory=list)

    @property
    def title(self) -> str:
        parts = [p for p in (self.filing_type, self.description) if p]
        if self.filer:
            parts.append(f"filed by {self.filer}")
        return " | ".join(parts)[:500] or "Filing"


@dataclass
class RawDocket:
    case_key: str
    url: str
    docket_number: Optional[str] = None
    title: Optional[str] = None
    filings: List[RawFiling] = field(default_factory=list)
    total_filings: Optional[int] = None


def load_systems() -> Dict[str, Dict[str, Any]]:
    with SYSTEMS_FILE.open() as f:
        return json.load(f)


def _text(node: Optional[Tag]) -> str:
    return _SPACE_RE.sub(" ", node.get_text(" ", strip=True)).strip() if node is not None else ""


def _date(value: str, fmt: str = "%m/%d/%Y") -> Optional[date]:
    try:
        return datetime.strptime(value.strip().split()[0], fmt).date()
    except (ValueError, IndexError):
        return None


def _kept(url: str, name: str = "") -> bool:
    ext = url.split("?", 1)[0].rsplit(".", 1)[-1].lower()
    name_ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext not in _ARCHIVES and name_ext not in _ARCHIVES


def _labelled(page_text: str, label: str) -> Optional[str]:
    """The value printed after 'Label' in a page flattened with | between cells.
    Flattening drops empty cells, so a "value" that is itself a label (ends in
    a colon) means the field was blank."""
    i = page_text.find(label)
    if i < 0:
        return None
    rest = page_text[i + len(label):].lstrip(" :|")
    value = rest.split("|", 1)[0].strip()
    return value if value and not value.endswith(":") else None


class DocketSystem(AsyncBaseAdapter):
    """Shared transport: paced per host under the 'dockets' rate-limit class."""

    def __init__(self, system: str, conf: Dict[str, Any]):
        super().__init__(system, "dockets")
        self.system = system
        self.conf = conf
        self.base = conf["base"].rstrip("/")

    @property
    def body(self):
        return self.conf["body"]

    def case_numbers(self, start: int, end: int) -> Iterator[int]:
        step = -1 if start > end else 1
        return iter(range(start, end + step, step))

    def parse_case_key(self, case_key: str) -> Optional[int]:
        s = (case_key or "").strip()
        return int(s) if s.isdigit() else None

    def discovery_starts(self, stored_keys: Iterable[str], today: date) -> List[int]:
        """Starting case keys to probe forward (+1) for newly opened dockets."""
        parsed = [k for raw in stored_keys if (k := self.parse_case_key(raw)) is not None]
        if parsed:
            return [max(parsed) + 1]
        return [int(self.conf["range"][0])]

    async def _page(self, url: str) -> Tuple[BeautifulSoup, str]:
        response = await self._get(url)
        # Older ASP systems serve cp1252 without declaring it.
        text = (await response.read()).decode(response.charset or "utf-8", errors="replace")
        head = text[:5000].lower()
        if "incapsula" in head or "captcha" in head or "cf-chl" in head:
            raise BotWallError(f"challenge page at {url}", self.vendor, status_code=response.status,
                               url=url, city_slug=self.slug)
        soup = await asyncio.to_thread(BeautifulSoup, text, "lxml")
        # Unescaped after tags are cut, so an escaped "<" in a caption stays text.
        flat = _SPACE_RE.sub(" ", re.sub(r"(\|\s*)+", "|", html.unescape(_TAG_RE.sub("|", text))))
        return soup, flat

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        raise NotImplementedError


def _yearly_discovery_starts(
    parsed: List[int], *, year_value: int, stride: int, include_prev_year: bool
) -> List[int]:
    """Forward probe starts for systems whose case keys reset every calendar year."""
    starts: List[int] = []
    cur_keys = [k for k in parsed if k // stride == year_value]
    starts.append(max(cur_keys) + 1 if cur_keys else year_value * stride + 1)
    if include_prev_year:
        prev_keys = [k for k in parsed if k // stride == year_value - 1]
        if prev_keys:
            starts.append(max(prev_keys) + 1)
    return starts


class NYDPS(DocketSystem):
    """documents.dps.ny.gov: CaseMaster/PublicDocuments/{MatterSeq} returns a
    case's filed documents as (double-encoded) JSON, one row per document with
    its filing's FilingSeq; documents download from Common/ViewDoc.aspx. The
    CaseMaster page prints the case number and title."""

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        url = f"{self.base}/CaseMaster/PublicDocuments/{key}"
        response = await self._get(url)
        text = await response.text()
        try:
            rows = json.loads(text) if text.strip() else []
            if isinstance(rows, str):
                rows = json.loads(rows) if rows.strip() else []
        except json.JSONDecodeError:
            if "<html" in text[:2000].lower():
                raise BotWallError(f"non-JSON HTML for case {key}", self.vendor, status_code=response.status,
                                   url=url, city_slug=self.slug)
            rows = []
        if not rows:
            return None
        filings: Dict[str, RawFiling] = {}
        for row in rows:
            ref = row.get("DocRefNo")
            if not ref:
                continue  # links out to the tariff system; no document here
            fid = str(row.get("FilingSeq") or row.get("FilingNo") or ref)
            name = _TAG_RE.sub("", row.get("DocTitle") or "").strip() or row.get("DocName") or "Document"
            filing = filings.setdefault(fid, RawFiling(
                vendor_filing_id=fid, filing_type=row.get("Doctype"), description=name,
                filer=row.get("FilingCompany"), filed_on=_date(row.get("DateFiled") or "")))
            filing.documents.append(RawDocument(url=f"{self.base}/Common/ViewDoc.aspx?DocRefId={ref}",
                                                name=row.get("DocName") or name))
        total = len(filings)
        page_url = f"{self.base}/MatterManagement/CaseMaster.aspx?MatterSeq={key}"
        if known_filing_ids is not None:
            new_filings = [f for fid, f in filings.items() if fid not in known_filing_ids]
            if not new_filings:
                return RawDocket(case_key=str(key), url=page_url, filings=[], total_filings=total)
            kept = new_filings
        else:
            kept = list(filings.values())
        _, flat = await self._page(page_url)
        # Incidents and filed statements are matters without a case number;
        # their matter number is what the commission cites them by.
        number = _labelled(flat, "Case Number:") or _labelled(flat, "Matter Number:")
        return RawDocket(case_key=str(key), url=page_url, docket_number=number,
                         title=_labelled(flat, "Title of Matter/Case:"), filings=kept, total_filings=total)


class TXPUC(DocketSystem):
    """interchange.puc.texas.gov: a control number's filings are one table
    (item, file stamp, party, item type, description) under its 'Style'; each
    item's page lists its files at /Documents/{control}_{item}_{id}.{ext}."""

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        url = (f"{self.base}/search/filings/?UtilityType=A&ControlNumber={key}"
               f"&ItemMatch=Equal&DocumentType=ALL&SortBy=ItemNumber&SortOrder=Ascending")
        page, flat = await self._page(url)
        rows = []
        for row in page.find_all("tr"):
            anchor = row.find("a", href=lambda h: bool(h) and "itemNumber=" in h)
            cells = [_text(c) for c in row.find_all("td")]
            if anchor and len(cells) >= 5:
                rows.append((anchor["href"], cells))
        if not rows:
            return None
        total = len(rows)
        to_fetch = (
            [(href, cells) for href, cells in rows if cells[0] not in known_filing_ids]
            if known_filing_ids is not None
            else rows
        )
        if not to_fetch:
            return RawDocket(case_key=str(key), url=url, docket_number=str(key),
                             title=_labelled(flat, "Style"), filings=[], total_filings=total)
        listed = await self._bounded_gather([self._item(href, cells) for href, cells in to_fetch],
                                            max_concurrent=2, return_exceptions=True)
        filings = []
        for result in listed:
            # A filing page that failed fails the case, so it is listed again
            # rather than checkpointed without that filing.
            if isinstance(result, BaseException):
                raise result
            filings.append(result)
        return RawDocket(case_key=str(key), url=url, docket_number=str(key), title=_labelled(flat, "Style"),
                         filings=filings, total_filings=total)

    async def _item(self, href: str, cells: List[str]) -> RawFiling:
        item, stamp, party, item_type, description = cells[:5]
        filing = RawFiling(vendor_filing_id=item, filing_type=item_type or None, description=description or None,
                           filer=party or None, filed_on=_date(stamp))
        page, _ = await self._page(self.base + href.replace("&amp;", "&"))
        for anchor in page.find_all("a", href=lambda h: bool(h) and "/Documents/" in h):
            if _kept(anchor["href"]):
                filing.documents.append(RawDocument(url=anchor["href"], name=_text(anchor)))
        return filing


class ORPUC(DocketSystem):
    """apps.puc.state.or.us/edockets: docket.asp?DocketID={n} prints the docket
    number and name, then each filing as a Date/Action row holding one
    edocs.asp link, followed by a Description row."""

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        url = f"{self.base}/docket.asp?DocketID={key}"
        page, flat = await self._page(url)
        filings: Dict[str, RawFiling] = {}
        for anchor in page.find_all("a", href=lambda h: bool(h) and "edocs.asp" in h):
            row = anchor.find_parent("tr")
            cells = row.find_all("td", recursive=False) if row is not None else []
            if len(cells) < 3:
                continue
            following = row.find_next_sibling("tr")
            description = ""
            if following is not None and "Description" in following.get_text():
                description = re.sub(r"^\s*Description\s*", "", _text(following))
            seq = re.search(r"numSequence=(\d+)", anchor["href"])
            doc_url = f"{self.base}/{anchor['href']}"
            fid = seq.group(1) if seq else doc_url
            filing = filings.setdefault(fid, RawFiling(
                vendor_filing_id=fid, filing_type=re.sub(r"^\s*Action:\s*", "", _text(cells[2])) or None,
                description=description or None, filer=None, filed_on=_date(_text(cells[1]))))
            name = re.search(r"FileName=([^&]+)", anchor["href"])
            filing.documents.append(RawDocument(url=doc_url, name=name.group(1) if name else "document"))
        if not filings:
            return None
        total = len(filings)
        kept = (
            [f for fid, f in filings.items() if fid not in known_filing_ids]
            if known_filing_ids is not None
            else list(filings.values())
        )
        return RawDocket(case_key=str(key), url=url, docket_number=_labelled(flat, "Docket No:"),
                         title=_labelled(flat, "Docket Name:"), filings=kept, total_filings=total)


class WAUTC(DocketSystem):
    """utc.wa.gov: /casedocket/{year}/{yynnnn}/docsets lists each filing as a
    row (type, date, description) holding its files, which download from
    apiproxy.utc.wa.gov/cases/GetDocument. Numbers restart each year."""

    def case_numbers(self, start: int, end: int) -> Iterator[int]:
        for yy in range(start // 10000, end // 10000 - 1, -1):
            for n in range(int(self.conf["per_year"]), 0, -1):
                key = yy * 10000 + n
                if end <= key <= start:
                    yield key

    def discovery_starts(self, stored_keys: Iterable[str], today: date) -> List[int]:
        parsed = [k for raw in stored_keys if (k := self.parse_case_key(raw)) is not None]
        return _yearly_discovery_starts(parsed, year_value=today.year % 100, stride=10000,
                                        include_prev_year=(today.month == 1))

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        yy = key // 10000
        case_url = f"{self.base}/casedocket/{2000 + yy if yy < 70 else 1900 + yy}/{key:06d}"
        page, _ = await self._page(f"{case_url}/docsets")
        filings: Dict[str, RawFiling] = {}
        for anchor in page.find_all("a", href=lambda h: bool(h) and "GetDocument" in h):
            row = anchor.find_parent("tr")
            if row is None:
                continue
            cells = row.find_all("td", recursive=False)
            box = anchor.find_parent("div", id=True)
            fid = box["id"] if box is not None else _text(row)[:120]
            description = cells[2].find(string=True, recursive=False) if len(cells) > 2 else None
            filing = filings.setdefault(fid, RawFiling(
                vendor_filing_id=fid, filing_type=(_text(cells[0]) or None) if cells else None,
                description=(description or "").strip() or None, filer=None,
                filed_on=_date(_text(cells[1])) if len(cells) > 1 else None))
            name = _text(anchor)
            if _kept(anchor["href"], name):
                filing.documents.append(RawDocument(url=anchor["href"], name=name))
        if not filings:
            return None
        total = len(filings)
        if known_filing_ids is not None:
            kept = [f for fid, f in filings.items() if fid not in known_filing_ids]
            if not kept:
                return RawDocket(case_key=f"{key:06d}", url=case_url, filings=[], total_filings=total)
        else:
            kept = list(filings.values())
        # The details page prints the prefixed number (UE-230172), the company and a summary.
        _, flat = await self._page(case_url)
        number = _labelled(flat, "Docket Number|") or f"{key:06d}"
        company = _labelled(flat, "Company|")
        summary = _labelled(flat, "Summary|")
        title = " | ".join(p for p in (company, summary) if p)[:1000] or None
        return RawDocket(case_key=f"{key:06d}", url=case_url, docket_number=number, title=title,
                         filings=kept, total_filings=total)


class KYPSC(DocketSystem):
    """psc.ky.gov: /Case/ViewCaseFilings/{yyyy}-{nnnnn} prints the case number
    and caption, then each filing as a row (received time, description, filer)
    holding files under /pscecf/ (e-filed) or /pscscf/ (Commission-issued).
    Numbers restart each year. The /Public variant is public comments."""

    def case_numbers(self, start: int, end: int) -> Iterator[int]:
        for year in range(start // 100000, end // 100000 - 1, -1):
            for n in range(int(self.conf["per_year"]), 0, -1):
                key = year * 100000 + n
                if end <= key <= start:
                    yield key

    def parse_case_key(self, case_key: str) -> Optional[int]:
        s = (case_key or "").strip()
        if "-" in s:
            parts = s.split("-", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]) * 100000 + int(parts[1])
        return int(s) if s.isdigit() else None

    def discovery_starts(self, stored_keys: Iterable[str], today: date) -> List[int]:
        parsed = [k for raw in stored_keys if (k := self.parse_case_key(raw)) is not None]
        return _yearly_discovery_starts(parsed, year_value=today.year, stride=100000,
                                        include_prev_year=(today.month == 1))

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        number = f"{key // 100000}-{key % 100000:05d}"
        url = f"{self.base}/Case/ViewCaseFilings/{number}"
        page, flat = await self._page(url)
        filings: Dict[str, RawFiling] = {}
        for anchor in page.find_all("a", href=lambda h: bool(h) and ("/pscecf/" in h or "/pscscf/" in h)):
            row = anchor.find_parent("tr")
            if row is None:
                continue
            received = _text(row.find(id="spnRcvdDt"))
            description = _text(row.find(id="pFileDesc"))
            fid = f"{received}|{description[:200]}"
            filing = filings.setdefault(fid, RawFiling(
                vendor_filing_id=fid, filing_type=None, description=description or None,
                filer=_text(row.find(id="pFiler")) or None, filed_on=_date(received)))
            if _kept(anchor["href"]):
                filing.documents.append(RawDocument(url=anchor["href"], name=_text(anchor)))
        if not filings:
            return None
        total = len(filings)
        kept = (
            [f for fid, f in filings.items() if fid not in known_filing_ids]
            if known_filing_ids is not None
            else list(filings.values())
        )
        # The caption is the cell before "Docket for Case"; only e-filed cases
        # put an "Electronic Case" label in front of it.
        head = flat.split("|Docket for Case", 1)
        caption = head[0].rsplit("|", 1)[-1].strip() if len(head) == 2 else ""
        return RawDocket(case_key=number, url=url, docket_number=number, title=caption or None,
                         filings=kept, total_filings=total)


class FLPSC(DocketSystem):
    """pscweb.floridapsc.com (the API behind floridapsc.com's Angular app):
    ClerkOffice/PSCDocketFilingsDetails pages a docket's filings as JSON
    (document number, filed date, description, files with direct links);
    DocketDetailsByDocketsNo carries the docket title. Docket numbers are
    yyyynnnn and restart each year. Letters from consumers are filed as
    'CORRESPONDENCE-Consumers & Representatives' and are not collected, for
    the same reason public comments are not."""

    API = "https://pscweb.floridapsc.com/api/ClerkOffice"
    PAGE = 500

    def case_numbers(self, start: int, end: int) -> Iterator[int]:
        for year in range(start // 10000, end // 10000 - 1, -1):
            for n in range(int(self.conf["per_year"]), 0, -1):
                key = year * 10000 + n
                if end <= key <= start:
                    yield key

    def discovery_starts(self, stored_keys: Iterable[str], today: date) -> List[int]:
        parsed = [k for raw in stored_keys if (k := self.parse_case_key(raw)) is not None]
        return _yearly_discovery_starts(parsed, year_value=today.year, stride=10000,
                                        include_prev_year=(today.month == 1))

    async def _api(self, route: str, **params: Any) -> Dict[str, Any]:
        query = "&".join(f"{k}={v}" for k, v in params.items())
        data = await self._get_json(f"{self.API}/{route}?{query}")
        if not isinstance(data, dict):
            raise BotWallError(f"non-JSON answer from {route}", self.vendor, url=self.API, city_slug=self.slug)
        return data.get("result") or {}

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        filings: List[RawFiling] = []
        page = 1
        while True:
            result = await self._api("PSCDocketFilingsDetails", pageNumber=page, pageSize=self.PAGE,
                                     sortFieldName="", sortingOrder="", docketNumber=key, documentType="")
            for row in result.get("result") or []:
                description = (row.get("description") or "").strip()
                if description.lower().startswith("correspondence-consumers"):
                    continue
                filing = RawFiling(vendor_filing_id=row.get("documentNumber") or description[:120],
                                   filing_type=None, description=description or None, filer=None,
                                   filed_on=_date((row.get("documentFiledDate") or "")[:10], "%Y-%m-%d"))
                for f in row.get("files") or []:
                    if f.get("link") and _kept(f["link"], f.get("fullName") or ""):
                        filing.documents.append(RawDocument(url=f["link"], name=f.get("fullName") or f["link"]))
                filings.append(filing)
            if not result.get("hasNextPage"):
                break
            page += 1
        if not filings:
            return None
        total = len(filings)
        url = f"https://www.floridapsc.com/clerks-office-dockets-level2?DocketNo={key}"
        if known_filing_ids is not None:
            kept = [f for f in filings if f.vendor_filing_id not in known_filing_ids]
            if not kept:
                return RawDocket(case_key=str(key), url=url, docket_number=str(key),
                                 filings=[], total_filings=total)
        else:
            kept = filings
        details = await self._api("DocketDetailsByDocketsNo", pageNumber=1, pageSize=1, sortFieldName="",
                                  sortingOrder="", docketNo=key, searchKey="")
        events = (details.get("result") or {}).get("docketEventDetails") or []
        title = events[0].get("docketTitle") if events else None
        return RawDocket(case_key=str(key), url=url, docket_number=str(key), title=title,
                         filings=kept, total_filings=total)


class GAPSC(DocketSystem):
    """psc.ga.gov FACTS: /search/service-facts-docket/?docketId={n} pages a
    docket's filings as JSON (documentId, company, filed date, description);
    each filing's page /search/facts-document/?documentId= links its files at
    services.psc.ga.gov/.../DownloadFile/{documentId}/{fileId}. The docket
    page prints the title."""

    PAGE = 1000

    async def list_case(
        self, key: int, *, known_filing_ids: Optional[Set[str]] = None
    ) -> Optional[RawDocket]:
        rows: List[Dict[str, Any]] = []
        page = 1
        while True:
            data = await self._get_json(f"{self.base}/search/service-facts-docket/?docketId={key}&sortDirection=asc"
                                        f"&sortColumn=&searchText=&pageSize={self.PAGE}&pageNumber={page}")
            if not isinstance(data, dict):
                raise BotWallError(f"non-JSON answer for docket {key}", self.vendor, url=self.base,
                                   city_slug=self.slug)
            batch = data.get("resultsItems") or []
            rows.extend(batch)
            if len(rows) >= int(data.get("resultsCount") or 0) or not batch:
                break
            page += 1
        if not rows:
            return None
        total = len(rows)
        url = f"{self.base}/search/facts-docket/?docketId={key}"
        to_fetch = (
            [row for row in rows if str(row["documentId"]) not in known_filing_ids]
            if known_filing_ids is not None
            else rows
        )
        if not to_fetch:
            return RawDocket(case_key=str(key), url=url, docket_number=str(key), filings=[], total_filings=total)
        listed = await self._bounded_gather([self._filing(row) for row in to_fetch], max_concurrent=2,
                                            return_exceptions=True)
        filings = []
        for result in listed:
            # A filing page that failed fails the case, so it is listed again
            # rather than checkpointed without that filing.
            if isinstance(result, BaseException):
                raise result
            filings.append(result)
        _, flat = await self._page(url)
        return RawDocket(case_key=str(key), url=url, docket_number=str(key), title=_labelled(flat, "Title:"),
                         filings=filings, total_filings=total)

    async def _filing(self, row: Dict[str, Any]) -> RawFiling:
        companies = ", ".join(c.get("companyName", "").strip() for c in row.get("companyDetailsVm") or []
                              if c.get("companyName"))
        filing = RawFiling(vendor_filing_id=str(row["documentId"]), filing_type=None,
                           description=(row.get("description") or "").strip() or None, filer=companies or None,
                           filed_on=_date((row.get("filedDate") or "")[:10], "%Y-%m-%d"))
        if row.get("hasAttachment") is False:
            return filing
        page, _ = await self._page(f"{self.base}/search/facts-document/?documentId={row['documentId']}")
        for anchor in page.find_all("a", href=lambda h: bool(h) and "/DownloadFile/" in h):
            name = _text(anchor)
            if _kept(anchor["href"], name):
                filing.documents.append(RawDocument(url=anchor["href"], name=name))
        return filing


KINDS = {"gapsc": GAPSC, "flpsc": FLPSC, "nydps": NYDPS, "txpuc": TXPUC, "orpuc": ORPUC, "wautc": WAUTC, "kypsc": KYPSC}


def attachment_type(name: str, url: str) -> str:
    ext = (name if "." in name else url.split("?", 1)[0]).rsplit(".", 1)[-1].lower()
    return {
        "pdf": "pdf", "doc": "doc", "docx": "doc", "rtf": "doc",
        "xls": "spreadsheet", "xlsx": "spreadsheet", "csv": "spreadsheet",
    }.get(ext, "unknown")


def docket_to_models(
    banana: str,
    system: str,
    raw: RawDocket,
    *,
    start_sequence: int = 1,
) -> Tuple[Docket, List[DocketFiling]]:
    """Build canonical Docket and DocketFiling models for repository storage."""
    docket_id = generate_docket_id(banana, system, raw.case_key)
    ordered = sorted(
        raw.filings,
        key=lambda f: (f.filed_on is None, f.filed_on or date.min, f.vendor_filing_id),
    )
    filings: List[DocketFiling] = []
    for sequence, filing in enumerate(ordered, start_sequence):
        attachments = [
            AttachmentInfo(name=d.name or "document", url=d.url, type=attachment_type(d.name, d.url))
            for d in filing.documents
        ]
        filings.append(
            DocketFiling(
                id=generate_docket_filing_id(docket_id, filing.vendor_filing_id),
                docket_id=docket_id,
                vendor_filing_id=filing.vendor_filing_id,
                sequence=sequence,
                title=filing.title,
                filing_type=filing.filing_type,
                description=filing.description,
                filer=filing.filer,
                filed_on=filing.filed_on,
                attachments=attachments,
                attachment_hash=hash_attachments_fast(attachments) or None,
            )
        )
    dates = [f.filed_on for f in ordered if f.filed_on]
    filing_count = raw.total_filings if raw.total_filings is not None else len(filings)
    docket = Docket(
        id=docket_id,
        banana=banana,
        system=system,
        case_key=raw.case_key,
        url=raw.url,
        docket_number=raw.docket_number,
        title=raw.title,
        first_filed_on=min(dates, default=None),
        last_filed_on=max(dates, default=None),
        filing_count=filing_count,
    )
    return docket, filings


def system_adapter(system: str) -> DocketSystem:
    systems = load_systems()
    if system not in systems:
        raise VendorError(f"Unknown docket system: {system}", vendor="dockets", city_slug=system)
    conf = systems[system]
    return KINDS[conf["kind"]](system, conf)


def _filings_to_meetings(
    system: str,
    collected: List[Tuple[RawDocket, List[RawFiling]]],
    *,
    start_date: date,
    end_date: date,
) -> List[Dict[str, Any]]:
    """Map commission docket filings into MeetingSchema-valid meeting dicts.

    Filings are grouped by (case_key, filed_on) so each meeting has one stable
    filing date and MeetingSyncOrchestrator links all filings across dates onto
    one city_matters row via matter_file = docket_number.
    """
    grouped: Dict[Tuple[str, date], Tuple[RawDocket, List[RawFiling]]] = {}
    for docket, filings in collected:
        for filing in filings:
            filed_on = filing.filed_on
            if filed_on is None or not (start_date <= filed_on <= end_date):
                continue
            bucket = grouped.setdefault((docket.case_key, filed_on), (docket, []))
            bucket[1].append(filing)

    meetings: List[Dict[str, Any]] = []
    for (case_key, filed_on), (docket, day_filings) in sorted(grouped.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        number = docket.docket_number or case_key
        title = f"{number}: {docket.title}"[:300] if docket.title else f"Docket {number}"
        items: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        for seq, filing in enumerate(sorted(day_filings, key=lambda f: f.vendor_filing_id), 1):
            if filing.vendor_filing_id in seen_ids:
                continue
            seen_ids.add(filing.vendor_filing_id)
            body_parts = [p for p in (docket.title, filing.filing_type, filing.filer, filing.description) if p]
            item: Dict[str, Any] = {
                "vendor_item_id": f"{case_key}:{filing.vendor_filing_id}",
                "title": filing.title,
                "sequence": seq,
                "matter_file": number,
                "matter_type": filing.filing_type or "Docket Filing",
                "attachments": [
                    {"name": d.name or "document", "url": d.url, "type": attachment_type(d.name, d.url)}
                    for d in filing.documents
                ],
            }
            if filing.filer:
                item["sponsors"] = [filing.filer]
            if body_parts:
                item["body_text"] = "\n".join(body_parts)
            items.append(item)
        if not items:
            continue
        meetings.append({
            "vendor_id": f"docket:{system}:{case_key}:{filed_on.isoformat()}",
            "title": title,
            "start": datetime.combine(filed_on, datetime.min.time()).isoformat(),
            "agenda_url": docket.url,
            "items": items,
        })
    return meetings


class AsyncDocketsAdapter(AsyncBaseAdapter):
    """Standard vendor adapter wrapping a regulatory commission's docket system.

    Runs through Fetcher -> MeetingSyncOrchestrator like every other vendor:
    each sync discovers newly opened cases past the Postgres high-water mark
    and delta-refreshes a bounded batch of stalest active dockets, emitting
    filings in the sync window as ordinary meetings/items/matters.
    """

    def __init__(self, city_slug: str, metrics: Optional[MetricsCollector] = None):
        super().__init__(city_slug, "dockets", metrics=metrics)
        self._system = system_adapter(city_slug)
        self._dockets_repo: Any = None

    def bind_dockets_repo(self, repo: Any) -> None:
        self._dockets_repo = repo

    async def _discover_new(
        self, banana: str, collected: List[Tuple[RawDocket, List[RawFiling]]]
    ) -> int:
        stored_keys = await self._dockets_repo.get_system_case_keys(self.slug)
        starts = self._system.discovery_starts(stored_keys, date.today())
        discovered = 0
        probed = 0
        for start in starts:
            misses = 0
            key = start
            while misses < DISCOVERY_MISS_LIMIT and probed < DISCOVERY_MAX_CASES:
                probed += 1
                try:
                    raw = await self._system.list_case(key)
                except BotWallError as exc:
                    raise VendorBotWallError(
                        str(exc), vendor="dockets", status_code=exc.status_code,
                        url=exc.url, city_slug=self.slug,
                    ) from exc
                except (VendorHTTPError, asyncio.TimeoutError, aiohttp.ClientError) as exc:
                    logger.warning("docket discovery failed", system=self.slug, key=key,
                                   error=f"{type(exc).__name__}: {exc}"[:200])
                    break
                if raw is None:
                    misses += 1
                    key += 1
                    continue
                misses = 0
                discovered += 1
                docket, filings = docket_to_models(banana, self.slug, raw)
                await self._dockets_repo.store_docket(docket, filings)
                collected.append((raw, raw.filings))
                key += 1
            if probed >= DISCOVERY_MAX_CASES:
                break
        return discovered

    async def _refresh_active(
        self, banana: str, collected: List[Tuple[RawDocket, List[RawFiling]]]
    ) -> int:
        due = await self._dockets_repo.list_sweep_due(
            self.slug, tiers=ACTIVE_TIERS, limit=ACTIVE_REFRESH_BATCH
        )
        updated = 0
        for row in due:
            docket_id = row["id"]
            key = self._system.parse_case_key(row["case_key"])
            if key is None:
                await self._dockets_repo.touch_synced(docket_id)
                continue
            known = await self._dockets_repo.get_known_filing_ids(docket_id)
            try:
                raw = await self._system.list_case(key, known_filing_ids=known)
            except BotWallError as exc:
                raise VendorBotWallError(
                    str(exc), vendor="dockets", status_code=exc.status_code,
                    url=exc.url, city_slug=self.slug,
                ) from exc
            except (VendorHTTPError, asyncio.TimeoutError, aiohttp.ClientError) as exc:
                logger.warning("docket refresh failed", system=self.slug, case_key=row["case_key"],
                               error=f"{type(exc).__name__}: {exc}"[:200])
                continue
            if raw is None:
                await self._dockets_repo.touch_synced(docket_id)
                continue
            new_filings = [f for f in raw.filings if f.vendor_filing_id not in known]
            if not new_filings:
                await self._dockets_repo.touch_synced(docket_id)
                continue
            updated += 1
            raw_delta = RawDocket(
                case_key=raw.case_key,
                url=raw.url,
                docket_number=raw.docket_number,
                title=raw.title,
                filings=new_filings,
                total_filings=raw.total_filings or (len(known) + len(new_filings)),
            )
            start_seq = await self._dockets_repo.get_max_filing_sequence(docket_id) + 1
            docket, filing_models = docket_to_models(banana, self.slug, raw_delta, start_sequence=start_seq)
            await self._dockets_repo.store_docket(docket, filing_models, incremental=True)
            collected.append((raw_delta, new_filings))
        return updated

    async def _fetch_meetings_impl(self, days_back: int, days_forward: int) -> List[Dict[str, Any]]:
        if self._dockets_repo is None:
            raise VendorError("dockets repository not bound", vendor="dockets", city_slug=self.slug)
        banana = self.banana or (self._system.body if isinstance(self._system.body, str) else self.slug)
        self._system.banana = banana
        start_dt, end_dt = self._date_range(days_back, days_forward)
        collected: List[Tuple[RawDocket, List[RawFiling]]] = []
        discovered = await self._discover_new(banana, collected)
        updated = await self._refresh_active(banana, collected)
        meetings = _filings_to_meetings(
            self.slug, collected, start_date=start_dt.date(), end_date=end_dt.date()
        )
        logger.info(
            "dockets adapter fetch complete",
            system=self.slug,
            banana=banana,
            discovered=discovered,
            updated_dockets=updated,
            meetings=len(meetings),
        )
        return meetings
