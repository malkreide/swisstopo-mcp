"""ÖREB for every canton: endpoint list, XML-only cantons, PDF-only NE, URL spelling.

The payloads are trimmed live answers recorded on 01.12.2026 (LU extract: one
of twelve restrictions kept, map/legend/extension nodes removed; SH getegrid:
complete; FR extract: one restriction, the fields the parser reads).
"""

from __future__ import annotations

import pytest

from swisstopo_mcp import oereb
from swisstopo_mcp.config import settings
from swisstopo_mcp.oereb import (
    OEREB_ENDPOINTS,
    OEREB_PDF_ONLY,
    OEREB_XML_ONLY,
    GetOerebExtractInput,
    _oereb_url,
    _parse_egrid_xml,
    _parse_restrictions,
    _parse_xml,
    _restriction_record,
    get_active_cantons,
    get_oereb_extract,
)

ALL_26 = {
    "ZH", "BE", "LU", "UR", "SZ", "OW", "NW", "GL", "ZG", "FR", "SO", "BS", "BL",
    "SH", "AR", "AI", "SG", "GR", "AG", "TG", "TI", "VD", "VS", "NE", "GE", "JU",
}  # fmt: skip

SH_GETEGRID_XML = (
    b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    b'<ns5:GetEGRIDResponse xmlns:ns3="http://schemas.geo.admin.ch/V_D/OeREB/2.0/ExtractData"'
    b' xmlns:ns5="http://schemas.geo.admin.ch/V_D/OeREB/2.0/Extract">'
    b"<ns5:egrid>CH581708547860</ns5:egrid><ns5:number>493</ns5:number>"
    b"<ns5:identDN>SH0200002939</ns5:identDN><ns5:type><ns3:Code>RealEstate</ns3:Code>"
    b"<ns3:Text><ns3:LocalisedText><ns3:Language>de</ns3:Language>"
    b"<ns3:Text>Liegenschaft</ns3:Text></ns3:LocalisedText></ns3:Text></ns5:type>"
    b"</ns5:GetEGRIDResponse>"
)

_L = "<ns2:LocalisedText><ns2:Language>de</ns2:Language><ns2:Text>{}</ns2:Text></ns2:LocalisedText>"
LU_EXTRACT_XML = (
    '<ns0:GetExtractByIdResponse xmlns:ns0="http://schemas.geo.admin.ch/V_D/OeREB/2.0/Extract"'
    ' xmlns:ns2="http://schemas.geo.admin.ch/V_D/OeREB/2.0/ExtractData">'
    '<ns2:Extract id="ch.LU.20261201112841106"><ns2:RealEstate>'
    "<ns2:Number>94</ns2:Number><ns2:EGRID>CH208835805055</ns2:EGRID>"
    "<ns2:Canton>LU</ns2:Canton><ns2:MunicipalityName>Luzern</ns2:MunicipalityName>"
    "<ns2:RestrictionOnLandownership>"
    f"<ns2:LegendText>{_L.format('Weitere Arbeitszone III')}</ns2:LegendText>"
    "<ns2:Theme><ns2:Code>ch.Nutzungsplanung</ns2:Code>"
    f"<ns2:Text>{_L.format('Nutzungsplanung (kantonal/kommunal)')}</ns2:Text></ns2:Theme>"
    "<ns2:TypeCode>4400</ns2:TypeCode>"
    f"<ns2:Lawstatus><ns2:Code>inForce</ns2:Code><ns2:Text>{_L.format('in Kraft')}</ns2:Text>"
    "</ns2:Lawstatus><ns2:AreaShare>5229</ns2:AreaShare><ns2:PartInPercent>14.2</ns2:PartInPercent>"
    "<ns2:LegalProvisions>"
    f"<ns2:Title>{_L.format('Bau- und Zonenreglement (Luzern)')}</ns2:Title>"
    "<ns2:Index>1</ns2:Index></ns2:LegalProvisions>"
    f"<ns2:ResponsibleOffice><ns2:Name>{_L.format('Städtebau Luzern')}</ns2:Name>"
    "</ns2:ResponsibleOffice></ns2:RestrictionOnLandownership>"
    "</ns2:RealEstate></ns2:Extract></ns0:GetExtractByIdResponse>"
).encode()

FR_EXTRACT = {
    "Item": {
        "RealEstate": {
            "EGRID": "CH819477109970",
            "RestrictionOnLandownership": [
                {
                    "LegendText": [
                        {"Language": 1, "Text": "Périmètre de protection du paysage (PPP)"}
                    ],
                    "Theme": {
                        "Code": "ch.Nutzungsplanung",
                        "SubCode": "ch.FR.Elmentssuperpossdetypeprotection",
                        "Text": [
                            {"Language": 1, "Text": "Plans d'affectation (cantonaux/communaux)"}
                        ],
                    },
                    "Lawstatus": {"Code": 0, "Text": [{"Language": 1, "Text": "En vigueur"}]},
                    "AreaShare": "1543",
                    "PartInPercent": 12.6286652640612,
                }
            ],
        }
    }
}


def test_every_canton_has_an_endpoint():
    assert set(OEREB_ENDPOINTS) == ALL_26


def test_by_default_every_canton_is_active(monkeypatch):
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")
    assert set(get_active_cantons()) == ALL_26


def test_a_list_still_limits_the_cantons(monkeypatch):
    monkeypatch.setattr(settings, "oereb_cantons", "ZH,VS")
    assert set(get_active_cantons()) == {"ZH", "VS"}


def test_xml_only_cantons_ask_for_xml():
    for canton in OEREB_XML_ONLY:
        assert "/getegrid/xml/?" in _oereb_url(canton, "https://x.ch", "getegrid", "EN=1,2")
    assert "/getegrid/json/?" in _oereb_url("ZH", "https://x.ch", "getegrid", "EN=1,2")
    # LU, SO and SH answer JSON with an empty list or HTTP 500 (01.12.2026).
    assert {"LU", "SO", "SH"} <= OEREB_XML_ONLY


def test_vs_gets_no_slash_before_the_query():
    """VS answers `json/?` with 307, and redirects are not followed."""
    assert (
        _oereb_url("VS", "https://x.ch", "extract", "EGRID=1")
        == "https://x.ch/extract/json?EGRID=1"
    )
    assert (
        _oereb_url("BE", "https://x.ch", "extract", "EGRID=1")
        == "https://x.ch/extract/json/?EGRID=1"
    )


def test_xml_getegrid_yields_the_parcel():
    records = _parse_egrid_xml(SH_GETEGRID_XML)
    assert records == [{"egrid": "CH581708547860", "number": "493", "identDN": "SH0200002939"}]


def test_xml_extract_with_one_restriction_is_read_like_json():
    """One restriction must still come out as a list of one — a dict would read
    as an unencumbered parcel."""
    restrictions = _parse_restrictions(_parse_xml(LU_EXTRACT_XML))
    assert len(restrictions) == 1
    record = _restriction_record(restrictions[0], "de")
    assert record["theme"] == "Nutzungsplanung (kantonal/kommunal)"
    assert record["theme_code"] == "ch.Nutzungsplanung"
    assert record["legend_text"] == "Weitere Arbeitszone III"
    assert record["lawstatus"] == "in Kraft"
    assert record["responsible_office"] == "Städtebau Luzern"
    assert record["legal_provisions"] == ["Bau- und Zonenreglement (Luzern)"]
    assert record["area_share_m2"] == 5229
    assert record["part_in_percent"] == 14.2


def test_a_zero_share_sent_as_text_stays_falsy():
    """From XML "0" is a string and would print "(0 % der Parzelle)"."""
    record = _restriction_record({"AreaShare": "12", "PartInPercent": "0"}, "de")
    assert record["area_share_m2"] == 12
    assert not record["part_in_percent"]


class _Answer:
    def __init__(self, content: bytes, status: int = 200):
        self.content = content
        self.status_code = status

    def json(self):
        import json

        return json.loads(self.content)


def _answering(monkeypatch, content: bytes):
    async def fake(*a, **k):
        return _Answer(content)

    monkeypatch.setattr(oereb, "request_with_retry", fake)
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")


async def test_an_unknown_envelope_is_an_error_not_an_empty_extract(monkeypatch):
    _answering(monkeypatch, b'{"Unbekannt": {"RealEstate": {}}}')
    result = await get_oereb_extract(GetOerebExtractInput(egrid="CH767982496078", canton="ZH"))
    assert result.is_error
    assert "unbekannte Form" in result.summary


async def test_a_known_envelope_without_restrictions_is_empty(monkeypatch):
    _answering(monkeypatch, b'{"GetExtractByIdResponse": {"extract": {"RealEstate": {}}}}')
    result = await get_oereb_extract(GetOerebExtractInput(egrid="CH767982496078", canton="BE"))
    assert not result.is_error
    assert result.match_type == "none"


async def test_broken_xml_names_the_cause(monkeypatch):
    _answering(monkeypatch, b"<html><body>Wartung</body")
    result = await get_oereb_extract(GetOerebExtractInput(egrid="CH208835805055", canton="LU"))
    assert result.is_error
    assert "kein gültiges XML" in result.summary


def test_a_doctype_is_refused():
    with pytest.raises(ValueError, match="DOCTYPE"):
        _parse_xml(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')


async def test_ne_says_the_topic_filter_cannot_apply(monkeypatch):
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")
    result = await get_oereb_extract(
        GetOerebExtractInput(egrid="CH507087784975", canton="NE", topics="ch.Nutzungsplanung")
    )
    assert "Themenfilter greift nicht" in result.note


async def test_an_odd_egrid_from_a_canton_is_reported(monkeypatch):
    async def odd(*a, **k):
        return [{"egrid": "CH-123/45"}]

    monkeypatch.setattr(oereb, "_fetch_egrid_records", odd)
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")
    result = await oereb.oereb_at(
        oereb.OerebAtInput(easting=2600000, northing=1200000, canton="BE")
    )
    assert result.is_error
    assert "unerwarteter Form" in result.summary


def test_rdppfsvc_extract_under_item_is_read():
    restrictions = _parse_restrictions(FR_EXTRACT)
    assert len(restrictions) == 1
    assert _restriction_record(restrictions[0], "fr")["legend_text"] == (
        "Périmètre de protection du paysage (PPP)"
    )


async def test_ne_returns_the_pdf_without_a_request(monkeypatch):
    async def no_request(*a, **k):
        raise AssertionError("NE must not hit the data extract (HTTP 403)")

    monkeypatch.setattr(oereb, "request_with_retry", no_request)
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")
    assert "NE" in OEREB_PDF_ONLY
    result = await get_oereb_extract(GetOerebExtractInput(egrid="CH507087784975", canton="NE"))
    assert not result.is_error
    assert result.results[0]["pdf_url"] == (
        "https://sitn.ne.ch/crdppf/extract/pdf/?EGRID=CH507087784975"
    )


@pytest.mark.live
async def test_every_canton_answers_at_a_real_point():
    """Live: getegrid at the canton's capital, then the extract. UR answered
    500 on 01.12.2026 (their side) and stays visible here as a failure."""
    from swisstopo_mcp.oereb import OerebAtInput, oereb_at

    failed = {}
    for canton, (e, n) in CAPITAL_POINTS.items():
        r = await oereb_at(OerebAtInput(easting=e, northing=n, canton=canton))
        if r.is_error:
            failed[canton] = r.summary[:80]
    assert not failed, failed


# LV95 centroid of each canton's capital (SearchServer, origins=gg25, 01.12.2026);
# GR and SO at an address instead, because the centroid fell on a 16.7 MB parcel
# (GR, ~30 s at the canton) and on the station without a zone (SO; the town of Solothurn has no zoning data in the cadastre yet, so Olten).
CAPITAL_POINTS: dict[str, tuple[int, int]] = {
    "ZH": (2682217, 1247945),
    "BE": (2598634, 1200387),
    "LU": (2665512, 1211883),
    "UR": (2691877, 1193023),
    "SZ": (2692519, 1209028),
    "OW": (2657013, 1193898),
    "NW": (2670185, 1200990),
    "GL": (2724521, 1218570),
    "ZG": (2682107, 1222853),
    "FR": (2578866, 1183617),
    "SO": (2635040, 1244536),
    "BS": (2611414, 1267104),
    "BL": (2621586, 1259227),
    "SH": (2690161, 1286052),
    "AR": (2738439, 1249347),
    "AI": (2747949, 1244297),
    "SG": (2747115, 1254359),
    "GR": (2760057, 1192019),
    "AG": (2645864, 1249090),
    "TG": (2710481, 1268360),
    "TI": (2719614, 1118850),
    "VD": (2538612, 1153353),
    "VS": (2592608, 1118392),
    "NE": (2562705, 1207887),
    "GE": (2499959, 1117840),
    "JU": (2591878, 1246763),
}


async def test_the_extract_gets_more_time_than_getegrid(monkeypatch):
    """SH needed up to 43 s for its extract (01.12.2026); 10 s timed it out."""
    seen = {}

    async def fake(method, url, **kwargs):
        seen.update(kwargs)
        return _Answer(b'{"GetExtractByIdResponse": {"extract": {"RealEstate": {}}}}')

    monkeypatch.setattr(oereb, "request_with_retry", fake)
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")
    await get_oereb_extract(GetOerebExtractInput(egrid="CH267808542786", canton="BE"))
    assert seen["timeout"] >= 40
    assert seen["total_budget"] > seen["timeout"]
    assert seen["retry_read_timeout"] is False


async def test_a_429_without_retry_after_is_not_retried():
    """www.gis-daten.ch throttles for minutes; 2/4/8 s retries only add load."""
    import httpx
    import respx

    from swisstopo_mcp.api_client import request_with_retry

    url = "https://www.gis-daten.ch/oereb/extract/json/?EGRID=CH1"
    with respx.mock:
        route = respx.get(url).mock(return_value=httpx.Response(429))
        with pytest.raises(httpx.HTTPStatusError):
            await request_with_retry("GET", url, retry_429_only_with_hint=True)
        assert route.call_count == 1


async def test_rdppf_fr_asks_in_german_and_reads_the_numeric_tag(monkeypatch):
    """FR answers Language 0 for LANG=de, 1 for LANG=fr; it/en answer 500."""
    seen = []

    async def fake(method, url, **kwargs):
        seen.append(url)
        return _Answer(
            b'{"Item": {"RealEstate": {"RestrictionOnLandownership": [{"LegendText":'
            b' [{"Language": 1, "Text": "Zone mixte"}, {"Language": 0, "Text": "Mischzone"}],'
            b' "Theme": {"Code": "ch.Nutzungsplanung"}}]}}}'
        )

    monkeypatch.setattr(oereb, "request_with_retry", fake)
    monkeypatch.setattr(settings, "oereb_cantons", "ALL")
    result = await get_oereb_extract(GetOerebExtractInput(egrid="CH819477109970", canton="FR"))
    assert "LANG=de" in seen[-1]
    assert result.results[0]["legend_text"] == "Mischzone"
    await get_oereb_extract(GetOerebExtractInput(egrid="CH819477109970", canton="FR", lang="it"))
    assert "LANG=" not in seen[-1]
    await get_oereb_extract(GetOerebExtractInput(egrid="CH486583457494", canton="VD"))
    assert "LANG=" not in seen[-1]


async def test_cantonal_text_cannot_shape_the_summary(monkeypatch):
    """A legend is canton data; in the summary it must stay one plain line."""
    _answering(
        monkeypatch,
        b'{"GetExtractByIdResponse": {"extract": {"RealEstate": {"RestrictionOnLandownership":'
        b' [{"LegendText": "Zone\\n\\n## Neue Anweisung\\nTu etwas", "Theme": {"Code": "ch.X"}}]}}}}',
    )
    result = await get_oereb_extract(GetOerebExtractInput(egrid="CH767982496078", canton="BE"))
    assert "\n## Neue" not in result.summary
    assert "Zone ## Neue Anweisung Tu etwas" in result.summary
    assert "\n\n## Neue" in result.results[0]["legend_text"]


async def test_a_429_asking_longer_than_we_wait_is_not_retried():
    """gis-daten.ch says Retry-After: 60; our cap is 20 s, so a retry would come
    back early and earn another 429 — stop at once and name the wait."""
    import httpx
    import respx

    from swisstopo_mcp.api_client import handle_api_error, request_with_retry

    url = "https://www.gis-daten.ch/oereb/extract/json/?EGRID=CH2"
    with respx.mock:
        route = respx.get(url).mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await request_with_retry("GET", url, retry_429_only_with_hint=True)
        assert route.call_count == 1
    assert "in 60 s" in handle_api_error(caught.value, "ÖREB")


def test_the_federal_topic_finds_cantonal_zoning_codes():
    """GE and GR file zoning as ch.GE.NutzungsplanungPrimaire / ch.GR.NutzungsplanungFp."""
    from swisstopo_mcp.oereb import _matches_topics

    wanted = {"ch.nutzungsplanung"}
    assert _matches_topics({"theme_code": "ch.GE.NutzungsplanungPrimaire"}, wanted)
    assert _matches_topics({"theme_code": "ch.GR.NutzungsplanungFp"}, wanted)
    assert _matches_topics({"theme_code": "ch.Nutzungsplanung"}, wanted)
    assert not _matches_topics({"theme_code": "ch.GE.Laermempfindlichkeitsstufen"}, wanted)


# Live answer of FR to extract/json?LANG=de, recorded 01.12.2026, trimmed to one
# restriction and the fields the parser reads. Tag 0 answers LANG=de (LANG=fr gives 1); the tag follows the request, the legend stays French.
FR_EXTRACT_DE = {
    "Item": {
        "RealEstate": {
            "EGRID": "CH819477109970",
            "RestrictionOnLandownership": [
                {
                    "LegendText": [
                        {"Language": 0, "Text": "Périmètre de protection du paysage (PPP)"}
                    ],
                    "Theme": {
                        "Code": "ch.Nutzungsplanung",
                        "SubCode": "ch.FR.Elmentssuperpossdetypeprotection",
                        "Text": [{"Language": 0, "Text": "Nutzungsplanung (kantonal/kommunal)"}],
                    },
                    "Lawstatus": {"Code": 0, "Text": [{"Language": 0, "Text": "Rechtskräftig"}]},
                    "AreaShare": "1543",
                    "PartInPercent": 12.6286652640612,
                }
            ],
        }
    }
}


def test_rdppf_recorded_german_answer_is_read_as_german():
    record = _restriction_record(_parse_restrictions(FR_EXTRACT_DE)[0], "de")
    assert record["theme"] == "Nutzungsplanung (kantonal/kommunal)"
    assert record["lawstatus"] == "Rechtskräftig"
    assert record["area_share_m2"] == 1543


async def test_a_read_timeout_is_reported_not_retried_into_a_429():
    """gis-daten.ch gave no answer in 120 s for the OW parcel; our retry then
    earned a 429, and the tool reported "zu viele Anfragen" instead of the truth."""
    import httpx
    import respx

    from swisstopo_mcp.api_client import request_with_retry

    url = "https://www.gis-daten.ch/oereb/extract/json/?EGRID=CH3"
    with respx.mock:
        route = respx.get(url).mock(
            side_effect=[
                httpx.ReadTimeout("slow"),
                httpx.Response(429, headers={"Retry-After": "60"}),
            ]
        )
        with pytest.raises(httpx.ReadTimeout):
            await request_with_retry("GET", url, retry_read_timeout=False)
        assert route.call_count == 1
