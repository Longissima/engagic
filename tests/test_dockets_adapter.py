"""Tests for AsyncDocketsAdapter on Engagic's unified Fetcher/MeetingSync spine."""

from datetime import date, timedelta
from unittest.mock import AsyncMock

from bs4 import BeautifulSoup
import pytest

from exceptions import VendorBotWallError
from vendors.adapters.custom.dockets_adapter_async import (
    AsyncDocketsAdapter,
    BotWallError,
    FLPSC,
    GAPSC,
    KYPSC,
    RawDocket,
    RawDocument,
    RawFiling,
    TXPUC,
    WAUTC,
    docket_to_models,
)
from vendors.factory import VENDOR_ADAPTERS, get_async_adapter


def test_dockets_adapter_registered_in_factory():
    assert VENDOR_ADAPTERS["dockets"] is AsyncDocketsAdapter
    adapter = get_async_adapter("dockets", "txpuc")
    assert isinstance(adapter, AsyncDocketsAdapter)
    assert adapter.vendor == "dockets"
    assert adapter.slug == "txpuc"


def test_discovery_starts_sequential_and_yearly_rollover():
    tx = TXPUC("txpuc", {"base": "https://interchange.puc.texas.gov", "range": [60500, 1], "body": "puctTX"})
    assert tx.discovery_starts(["60398", "59001"], date(2026, 12, 24)) == [60399]
    assert tx.discovery_starts([], date(2026, 12, 24)) == [60500]

    wa = WAUTC("wautc", {"base": "https://www.utc.wa.gov", "range": [261300, 1], "per_year": 1300, "body": "utcWA"})
    assert wa.discovery_starts(["260847", "250900"], date(2026, 12, 24)) == [260848]
    assert wa.discovery_starts(["260847", "250900"], date(2027, 1, 5)) == [270001, 260848]

    ky = KYPSC("kypsc", {"base": "https://psc.ky.gov", "range": [202600650, 200800001], "per_year": 650, "body": "kypscKY"})
    assert ky.parse_case_key("2026-00307") == 202600307
    assert ky.discovery_starts(["2026-00307"], date(2027, 1, 2)) == [202700001, 202600308]

    fl = FLPSC("flpsc", {"base": "https://www.floridapsc.com", "range": [20260450, 19900001], "per_year": 1300, "body": "flpscFL"})
    assert fl.discovery_starts(["20260152"], date(2027, 1, 3)) == [20270001, 20260153]


@pytest.mark.asyncio
async def test_txpuc_and_gapsc_skip_known_filing_detail_fetches(monkeypatch):
    tx = TXPUC("txpuc", {"base": "https://interchange.puc.texas.gov", "range": [60500, 1], "body": "puctTX"})
    html_page = """
        <html><body>
        <div>Style | Application of Oncor |</div>
        <table>
            <tr><td>1</td><td>10/01/2026</td><td>Oncor</td><td>App</td><td><a href="/search/filings/?itemNumber=1">Init</a></td></tr>
            <tr><td>2</td><td>10/20/2026</td><td>Staff</td><td>Order</td><td><a href="/search/filings/?itemNumber=2">Final</a></td></tr>
        </table>
        </body></html>
    """
    monkeypatch.setattr(tx, "_page", AsyncMock(return_value=(BeautifulSoup(html_page, "lxml"), "Style|Application of Oncor|")))
    item_spy = AsyncMock(side_effect=lambda href, cells: RawFiling(cells[0], cells[3], cells[4], cells[2], date(2026, 10, 20)))
    monkeypatch.setattr(tx, "_item", item_spy)

    unchanged = await tx.list_case(60398, known_filing_ids={"1", "2"})
    assert unchanged is not None and unchanged.filings == [] and unchanged.total_filings == 2
    item_spy.assert_not_awaited()

    delta = await tx.list_case(60398, known_filing_ids={"1"})
    assert delta is not None and [f.vendor_filing_id for f in delta.filings] == ["2"]
    assert item_spy.await_count == 1

    ga = GAPSC("gapsc", {"base": "https://psc.ga.gov", "range": [57400, 1], "body": "gapscGA"})
    monkeypatch.setattr(
        ga, "_get_json",
        AsyncMock(return_value={"resultsCount": 1, "resultsItems": [{"documentId": 999, "description": "Order"}]}),
    )
    ga_filing_spy = AsyncMock()
    ga_page_spy = AsyncMock()
    monkeypatch.setattr(ga, "_filing", ga_filing_spy)
    monkeypatch.setattr(ga, "_page", ga_page_spy)
    ga_res = await ga.list_case(57399, known_filing_ids={"999"})
    assert ga_res is not None and ga_res.filings == []
    ga_filing_spy.assert_not_awaited()
    ga_page_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_dockets_adapter_emits_schema_valid_meetings_and_surfaces_bot_wall(monkeypatch):
    today = date.today()
    recent = today - timedelta(days=2)
    stale = today - timedelta(days=90)
    stored_calls = []
    touched = []

    class FakeDocketsRepo:
        async def get_system_case_keys(self, system):
            return ["90094"]

        async def store_docket(self, docket, filings, *, incremental=False):
            stored_calls.append((docket.case_key, [f.vendor_filing_id for f in filings], incremental))

        async def list_sweep_due(self, system, **kwargs):
            return [
                {"id": "nypscNY_dk_old", "banana": "nypscNY", "case_key": "90090", "last_filed_on": recent, "filing_count": 1},
                {"id": "nypscNY_dk_hot", "banana": "nypscNY", "case_key": "90094", "last_filed_on": recent, "filing_count": 1},
            ]

        async def get_known_filing_ids(self, docket_id):
            return {"f1"}

        async def get_max_filing_sequence(self, docket_id):
            return 1

        async def touch_synced(self, docket_id):
            touched.append(docket_id)

    adapter = AsyncDocketsAdapter("nydps")
    adapter.banana = "nypscNY"
    adapter.bind_dockets_repo(FakeDocketsRepo())

    async def fake_list_case(key, *, known_filing_ids=None):
        if key == 90095:
            return RawDocket(
                case_key="90095", url="https://example.test/90095", docket_number="26-E-0001",
                title="ConEd Rate Case",
                filings=[
                    RawFiling("new1", "Petition", "Rate filing", "ConEd", recent,
                              [RawDocument("https://example.test/d1.pdf", "d1.pdf")]),
                    # Older than the 28-day window: stored in dockets, omitted from sync window meetings.
                    RawFiling("old0", "Notice", "Old notice", "PSC", stale, []),
                ],
                total_filings=2,
            )
        if key == 90090:
            return RawDocket(case_key="90090", url="https://example.test/90090", filings=[], total_filings=1)
        if key == 90094:
            return RawDocket(
                case_key="90094", url="https://example.test/90094", docket_number="26-E-0000",
                title="Hot Case",
                filings=[RawFiling("f2", "Order", "Final order", "PSC", recent,
                                   [RawDocument("https://example.test/order.pdf", "order.pdf")])],
                total_filings=2,
            )
        return None

    monkeypatch.setattr(adapter._system, "list_case", fake_list_case)
    monkeypatch.setattr("vendors.adapters.custom.dockets_adapter_async.DISCOVERY_MISS_LIMIT", 2)

    result = await adapter.fetch_meetings(days_back=28, days_forward=28)
    assert result.success is True
    assert len(result.meetings) == 2
    by_vid = {m["vendor_id"]: m for m in result.meetings}
    m1 = by_vid[f"docket:nydps:90095:{recent.isoformat()}"]
    assert m1["title"] == "26-E-0001: ConEd Rate Case"
    assert m1["items"][0]["matter_file"] == "26-E-0001"
    assert m1["items"][0]["sponsors"] == ["ConEd"]
    assert m1["items"][0]["attachments"][0]["url"] == "https://example.test/d1.pdf"
    assert touched == ["nypscNY_dk_old"]
    assert stored_calls == [
        ("90095", ["old0", "new1"], False),
        ("90094", ["f2"], True),
    ]

    # Bot wall surfaces as VendorBotWallError so Fetcher never retries it.
    monkeypatch.setattr(adapter._system, "list_case", AsyncMock(side_effect=BotWallError("blocked", "nydps")))
    wall = await adapter.fetch_meetings(days_back=28, days_forward=28)
    assert wall.success is False
    assert wall.error_type == VendorBotWallError.__name__


def test_docket_to_models_respects_start_sequence_and_total_filings():
    raw = RawDocket(
        case_key="60398", url="https://example.test/60398", docket_number="60398", title="Test",
        filings=[RawFiling("51", "Order", "Final", "PUCT", date(2026, 12, 24), [])],
        total_filings=51,
    )
    docket, filings = docket_to_models("puctTX", "txpuc", raw, start_sequence=51)
    assert docket.filing_count == 51
    assert filings[0].sequence == 51
