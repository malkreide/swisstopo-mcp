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
    import json
    from pathlib import Path

    from swisstopo_mcp.oereb import OerebAtInput, oereb_at

    data = Path(__file__).resolve().parents[2] / "pruefstand" / "kantone-ergebnis.json"
    if not data.exists():
        pytest.skip("pruefstand/kantone-ergebnis.json fehlt (nur im Projektordner)")
    failed = {}
    for row in json.loads(data.read_text()):
        e, n = row["punkt"]
        r = await oereb_at(OerebAtInput(easting=e, northing=n, canton=row["kanton"]))
        if r.is_error:
            failed[row["kanton"]] = r.summary[:80]
    assert not failed, failed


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
