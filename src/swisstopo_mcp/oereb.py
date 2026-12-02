# src/swisstopo_mcp/oereb.py
"""ÖREB Cadastre tools for cantonal ÖREB services."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import httpx
from mcp.server.mcpserver import Context
from pydantic import BaseModel, ConfigDict, Field

from swisstopo_mcp.api_client import (
    CANTON_PATTERN,
    LANG_PATTERN,
    handle_api_error,
    request_with_retry,
)
from swisstopo_mcp.config import settings
from swisstopo_mcp.coords import SwissPointInput
from swisstopo_mcp.logging_config import log_tool_call
from swisstopo_mcp.models import OEREB_LICENSE, OEREB_SOURCE, ToolResponse

# ---------------------------------------------------------------------------
# Canton Registry
# ---------------------------------------------------------------------------

# Base URLs of the cantonal ÖREB web services, as published by the Confederation
# in `ch.swisstopo-vd.stand-oerebkataster` (attribute `oereb_webservice`). That
# layer is the registry to re-check when a canton moves: ZH's previous host,
# `oereb.geo.zh.ch`, stopped resolving altogether and took both ÖREB tools down
# with it.
#
# The layer does not carry the field for every municipality, so the rest comes
# from Stefan Ziegler's multi-canton client `edigonzales/oereb-proxy`
# (application.yml) and from probing. Every entry below answered getegrid and
# extract at a real point in its canton on 01.12.2026 — except UR, whose
# extract answered HTTP 500 for every format that day (kept: the service is
# listed by the canton and the failure is theirs). Re-run
# `pruefstand/kantone_pruefen.py` in the project folder to re-measure.
OEREB_ENDPOINTS: dict[str, str] = {
    "ZH": "https://maps.zh.ch/oereb/v2",
    "BE": "https://www.oereb2.apps.be.ch",
    "LU": "https://svc.geo.lu.ch/oereb",
    "UR": "https://prozessor-oereb.ur.ch/oereb",
    "SZ": "https://map.geo.sz.ch/oereb",
    "OW": "https://www.gis-daten.ch/oereb",
    "NW": "https://www.gis-daten.ch/oereb",
    "GL": "https://map.geo.gl.ch/oereb",
    "ZG": "https://oereb.zg.ch/oereb",
    "FR": "https://maps.fr.ch/RDPPF_ws/RdppfSVC.svc",
    "SO": "https://geo.so.ch/api/oereb",
    "BS": "https://api.oereb.bs.ch",
    "BL": "https://oereb.geo.bl.ch",
    "SH": "https://oereb.geo.sh.ch",
    "AR": "https://oereb.ar.ch/ktar/wsgi/oereb",
    "AI": "https://oereb.ai.ch/ktai/wsgi/oereb",
    "SG": "https://oereb.geo.sg.ch/ktsg/wsgi/oereb",
    "GR": "https://oereb.geo.gr.ch/oereb",
    "AG": "https://api.geo.ag.ch/v2/oereb",
    "TG": "https://map.geo.tg.ch/services/oereb",
    "TI": "https://crdpp.geo.ti.ch/oereb2",
    "VD": "https://www.rdppf.vd.ch/ws/RdppfSVC.svc",
    "VS": "https://rdppf.apps.vs.ch",
    "NE": "https://sitn.ne.ch/crdppf",
    "GE": "https://rdppf.app.ge.ch/oereb",
    "JU": "https://geo.jura.ch/crdppf_server",
}

# JSON is optional in the ÖREB web-service spec, XML is mandatory. These
# cantons answer getegrid/json with an empty list or HTTP 500 but serve XML
# (measured 01.12.2026).
OEREB_XML_ONLY: frozenset[str] = frozenset({"LU", "SO", "SH"})

# NE answers getegrid but refuses the data extract (json and xml: HTTP 403) and
# only hands out the PDF. The tool returns that PDF's address instead.
OEREB_PDF_ONLY: frozenset[str] = frozenset({"NE"})

# Shown when no cantonal service can answer. `oereb.cadastre.ch` does not
# resolve (01.12.2026); this federal map links every municipality to its
# cantonal ÖREB portal.
OEREB_MANUAL_URL = "https://map.geo.admin.ch/?layers=ch.swisstopo-vd.stand-oerebkataster"

# Where OEREB_ENDPOINTS knowingly differs from the federal registry, and why.
# The live registry test skips these instead of failing on them.
OEREB_REGISTRY_DEVIATIONS: dict[str, str] = {
    "JU": (
        "Die Registry nennt https://geo.jura.ch/crdppf; dort antwortet getegrid "
        "mit HTTP 500, crdppf_server liefert (gemessen 01.12.2026)."
    ),
}


# VS answers `…/getegrid/json/?…` with 307 to `…/getegrid/json?…`. Redirects
# are not followed (SEC-004/005), so the URL is built in the form VS wants.
OEREB_NO_SLASH_BEFORE_QUERY: frozenset[str] = frozenset({"VS"})


def _oereb_format(canton: str) -> str:
    return "xml" if canton in OEREB_XML_ONLY else "json"


def _oereb_url(canton: str, base: str, operation: str, query: str) -> str:
    """`{base}/{operation}/{format}/?{query}`, in the spelling the canton accepts."""
    slash = "" if canton in OEREB_NO_SLASH_BEFORE_QUERY else "/"
    return f"{base}/{operation}/{_oereb_format(canton)}{slash}?{query}"


# Per-attempt timeout for the cantonal hosts, below the retry budget on purpose.
#
# These are the only upstreams here that are neither operated by the
# Confederation nor fronted by a CDN — one canton, one machine — and they are
# the ones that go slow. Until this constant existed, ÖREB was also the only
# upstream that bypassed `request_with_retry` entirely: one attempt, no backoff,
# and a blip came back as a hard tool error.
#
# Retries alone would not have fixed that. `REQUEST_TIMEOUT` is 30s and
# `TOTAL_BUDGET_S` is 25s, so one hanging request exhausts the whole budget and
# the ladder never runs — which is exactly the failure mode a degraded cantonal
# host produces, and exactly what took a BE probe down for 30s at a stretch. A
# per-attempt bound *below* the budget is what makes the retries reachable: two
# attempts and a backoff fit inside 25s. Healthy ZH and BE answer `getegrid` and
# `extract` in 0.6-2.2s, so 10s is roughly five times the worst honest response.
OEREB_ATTEMPT_TIMEOUT = 10.0

# The extract is the slow call outside ZH and BE: SH took 6-43 s for a 1.2 MB
# answer and GR once ran past 60 s (measured 01.12.2026). With 10 s per attempt
# and the shared 25 s budget, SH timed out on a parcel that answers in 16 s.
# getegrid stays on the short bound above.
OEREB_EXTRACT_TIMEOUT = 40.0
OEREB_EXTRACT_BUDGET = 55.0


def get_active_cantons() -> dict[str, str]:
    """Return ÖREB endpoints filtered by the configured cantons.

    Reads the shared Settings object rather than os.environ directly, so the
    value is validated once at startup and config.py stays the single source
    for every setting, as its own docstring claims (ARCH-004).
    """
    active = settings.oereb_cantons_list
    if "ALL" in active:
        return dict(OEREB_ENDPOINTS)
    return {k: v for k, v in OEREB_ENDPOINTS.items() if k in active}


def get_oereb_endpoint(canton: str) -> str | None:
    """Get ÖREB endpoint URL for a canton, or None if not available."""
    return get_active_cantons().get(canton.upper())


# ---------------------------------------------------------------------------
# Input Models
# ---------------------------------------------------------------------------

# `swisstopo_get_oereb_extract` and `swisstopo_oereb_at` take the same themes
# filter. It was spelled out twice, which is exactly how the charset below got
# fixed on one of them and left broken on the other — one definition, two uses.
#
# The dot is not decoration: every ÖREB theme code carries one
# (`ch.Nutzungsplanung`, `ch.BE.Gewaesserschutzbereiche`). Without it the field
# rejected every valid code and accepted only `Nutzungsplanung`, which matches
# no theme — the filter could not work for any canton, and the rejection
# happened before a request was ever made. The space is here for the same
# reason: `_parse_topics` strips it from each entry, so 'a, b' parses fine, and
# a validator stricter than the code behind it buys nothing. The value no
# longer reaches any URL (see `get_oereb_extract`), so it is a pure lookup key;
# `max_length` still bounds it.
TOPICS_PATTERN = r"^[\w.,\- ]+$"
TOPICS_DESCRIPTION = (
    "Themenfilter: ÖREB-Themencode oder -Subcode, kommagetrennt "
    "(z.B. 'ch.Nutzungsplanung'). Wird clientseitig angewendet; ohne Treffer "
    "nennt die Antwort die tatsächlich vorhandenen Themen."
)


class GetEgridInput(SwissPointInput):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", strict=True)

    canton: str = Field(
        ...,
        min_length=2,
        max_length=2,
        pattern=CANTON_PATTERN,
        description="Kantonskürzel (z.B. 'ZH', 'BE')",
    )


class GetOerebExtractInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", strict=True)

    egrid: str = Field(
        ...,
        min_length=5,
        max_length=30,
        pattern=r"^[A-Za-z0-9]+$",
        description="EGRID (z.B. 'CH767982496078')",
    )
    canton: str = Field(
        ...,
        min_length=2,
        max_length=2,
        pattern=CANTON_PATTERN,
        description="Kantonskürzel (z.B. 'ZH', 'BE')",
    )
    topics: str | None = Field(
        default=None, max_length=200, pattern=TOPICS_PATTERN, description=TOPICS_DESCRIPTION
    )
    lang: str = Field(
        default="de",
        pattern=LANG_PATTERN,
        description=(
            "Bevorzugte Sprache (de, fr, it, en). Gilt, wenn der Kanton sie im "
            "Auszug liefert, sonst kommt die Sprache des Kantons."
        ),
    )


# ---------------------------------------------------------------------------
# Async Handler Functions
# ---------------------------------------------------------------------------


# The RdppfSVC family (VD, GE, FR) tags language as an integer. Measured on FR
# only (01.12.2026): LANG=de answers Language 0, LANG=fr answers Language 1.
# The tag follows the request: FR's German answer still carries some French
# legends under 0. VD and GE send one language, so the mapping does not decide
# anything there.
_RDPPF_LANGUAGE: dict[object, str] = {0: "de", 1: "fr"}

# Cantons whose service honours LANG, with the languages it accepts. FR is
# bilingual and answers in the language asked for; without LANG it answers
# French, and LANG=it/en answer HTTP 500 (measured 01.12.2026). Every other
# canton breaks on LANG or ignores it (see the extract URL).
OEREB_SEND_LANG: dict[str, frozenset[str]] = {"FR": frozenset({"de", "fr"})}


def _localized_text(value: object, lang: str = "de") -> str:
    """Pull a plain string out of an ÖREB multilingual value.

    The data-extract schema wraps almost every human-readable field as a list of
    `{"Language": ..., "Text": ...}` pairs, but cantons emit the same field as a
    bare dict or a bare string often enough that only reading the list shape
    loses text. Prefer the requested language; fall back to whatever is there.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _localized_text(value.get("Text"), lang) if "Text" in value else ""
    if isinstance(value, list):
        for item in value:
            if (
                isinstance(item, dict)
                and _RDPPF_LANGUAGE.get(item.get("Language"), item.get("Language")) == lang
                and item.get("Text")
            ):
                return str(item["Text"])
        for item in value:
            if isinstance(item, str):
                return item
            if isinstance(item, dict) and item.get("Text"):
                return str(item["Text"])
    return ""


def _lower_keys(entry: dict) -> dict:
    """Lower the key casing of one parcel entry.

    The cantonal ÖREB services disagree on casing — `egrid`/`EGRID`,
    `identDN`/`IdentDN`, `municipality`/`MunicipalityName` all occur. Reading
    each spelling with its own literal means one assumption per canton, and all
    of them only happen to hold today: a service that ships `IDENTDN` or
    `Egrid` tomorrow returns a parcel without an identifier, which reads to the
    caller like a parcel that has none (FID-006).

    This is the single place where the casing question is answered. What comes
    out of here is lower-case, and everything downstream may assume it.

    Only the **casing** is folded, never the name. `municipality` and
    `MunicipalityName` collapse into one key here; `gemeindename` stays a
    different field and is still read separately below — normalising until
    something matches would merge two fields that mean different things.
    """
    return {str(k).lower(): v for k, v in entry.items()}


def _egrid_record(entry: dict) -> dict | None:
    """Normalise one parcel entry to `{egrid, number, identDN, municipality}`.

    Reads lower-case keys only; `_lower_keys` has already run. The **output**
    keys keep their original spelling — `identDN` is this server's own contract
    with its callers and has nothing to do with how the canton spelled it.
    """
    egrid = entry.get("egrid")
    if not egrid:
        return None
    record: dict = {"egrid": str(egrid)}
    number = entry.get("number")
    if number:
        record["number"] = str(number)
    ident = entry.get("identdn")
    if ident:
        record["identDN"] = str(ident)
    municipality = (
        entry.get("gemeindename") or entry.get("municipality") or entry.get("municipalityname")
    )
    if municipality:
        record["municipality"] = str(municipality)
    return record


def _parse_egrid_payload(data: object) -> list[dict]:
    """Flatten a getegrid answer into parcel records.

    Two shapes reach this. `GetEGRIDResponse` is what both live cantonal
    services return today — it is the shape the ÖREB data-extract 2.0 spec
    defines. The GeoJSON `features` list is what ZH served before it moved to
    `/oereb/v2`; reading it costs three lines and is the difference between a
    canton that lags the migration working and returning nothing at all.
    """
    if not isinstance(data, dict):
        return []
    # `Item` is the RdppfSVC family (VD, GE, FR) — same records, other envelope.
    entries = data.get("GetEGRIDResponse", data.get("Item"))
    if isinstance(entries, list):
        candidates = [e for e in entries if isinstance(e, dict)]
    else:
        features = data.get("features")
        candidates = [
            f.get("properties", {})
            for f in (features if isinstance(features, list) else [])
            if isinstance(f, dict) and isinstance(f.get("properties"), dict)
        ]
    return [r for r in (_egrid_record(_lower_keys(c)) for c in candidates) if r]


# Tags that the extract schema allows more than once. Listed rather than
# inferred from the document: a parcel with a single restriction must still
# yield a list, or `_parse_restrictions` sees a dict and reports no restrictions.
_XML_REPEATABLE = frozenset(
    {
        "RestrictionOnLandownership",
        "LegalProvisions",
        "LocalisedText",
        "LocalisedMText",
        "ConcernedTheme",
        "NotConcernedTheme",
        "ThemeWithoutData",
    }
)


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml_to_obj(element: ET.Element) -> object:
    """Turn an ÖREB XML element into the shape the JSON answer has.

    A multilingual wrapper (`<Text><LocalisedText>…</LocalisedText></Text>`)
    becomes the list of `{"Language", "Text"}` pairs that JSON carries, so
    `_localized_text` reads both formats the same way.
    """
    children = list(element)
    if not children:
        return (element.text or "").strip()
    if all(_xml_local(c.tag) in ("LocalisedText", "LocalisedMText") for c in children):
        return [_xml_to_obj(c) for c in children]
    out: dict = {}
    for child in children:
        key = _xml_local(child.tag)
        value = _xml_to_obj(child)
        if key in _XML_REPEATABLE:
            out.setdefault(key, []).append(value)
        elif key in out:
            if not isinstance(out[key], list):
                out[key] = [out[key]]
            out[key].append(value)
        else:
            out[key] = value
    return out


def _parse_xml(content: bytes) -> dict:
    """Parse an ÖREB XML answer into `{root_tag: body}`, like the JSON envelope.

    stdlib expat resolves no external entities; ÖREB answers carry no DTD, so
    one is refused outright and entity expansion cannot happen at all.
    """
    root = _xml_root(content)
    return {_xml_local(root.tag): _xml_to_obj(root)}


def _xml_root(content: bytes) -> ET.Element:
    """Parse cantonal XML, turning every failure into a readable ValueError.

    A broken body or an HTML error page is deterministic — "try again later"
    would be the wrong advice, so the message names the cause instead.
    """
    if b"<!DOCTYPE" in content[:2048].upper():
        raise ValueError("Die Antwort des Kantons enthält eine DOCTYPE-Angabe — abgelehnt.")
    try:
        return ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError(
            "Die Antwort des Kantons ist kein gültiges XML (Dienst geändert oder "
            f"Fehlerseite): {exc}"
        ) from exc


def _parse_egrid_xml(content: bytes) -> list[dict]:
    """Read a getegrid XML answer.

    Unlike JSON, XML lists several parcels as one flat run of siblings
    (`egrid, number, identDN, type, egrid, …`), so a new record starts at each
    `egrid`.
    """
    root = _xml_root(content)
    entries: list[dict] = []
    for child in root:
        key = _xml_local(child.tag)
        if key.lower() == "egrid":
            entries.append({})
        if entries and not list(child):
            entries[-1][key] = (child.text or "").strip()
    return [r for r in (_egrid_record(_lower_keys(e)) for e in entries) if r]


async def _fetch_egrid_records(
    base: str, easting: float, northing: float, ctx: Context | None = None, canton: str = ""
) -> list[dict]:
    """Resolve an LV95 point to its parcel record(s) at a cantonal ÖREB endpoint.

    Shared by `swisstopo_get_egrid` and `swisstopo_oereb_at` so the one-call
    aggregate does not re-enter the tool layer to reach it (ARCH-007).
    """
    fmt = _oereb_format(canton)
    url = _oereb_url(canton, base, "getegrid", f"EN={easting},{northing}")
    response = await request_with_retry(
        "GET", url, timeout=OEREB_ATTEMPT_TIMEOUT, ctx=ctx, retry_429_only_with_hint=True
    )
    # A point with no parcel under it answers `204 No Content` with an empty
    # body rather than a 200 carrying an empty list — and an empty body is
    # not JSON, so parsing it would turn a legitimate miss into an error.
    if response.status_code == 204 or not response.content.strip():
        return []
    if fmt == "xml":
        return _parse_egrid_xml(response.content)
    return _parse_egrid_payload(response.json())


def _first_egrid(records: list[dict]) -> str | None:
    """Pull the EGRID out of the first record that carries one."""
    for record in records:
        egrid = record.get("egrid")
        if egrid:
            return str(egrid)
    return None


@log_tool_call("swisstopo_get_egrid")
async def get_egrid(params: GetEgridInput) -> ToolResponse:
    """Return the EGRID (parcel identifier) for a WGS84 coordinate in a given canton."""
    canton = params.canton.upper()
    base = get_oereb_endpoint(canton)
    if base is None:
        available = list(get_active_cantons().keys())
        return ToolResponse.error(
            f"⚠️ Kanton {canton} wird nicht unterstützt. "
            f"Verfügbar: {available}. "
            f"Manueller Auszug: {OEREB_MANUAL_URL}",
            source=OEREB_SOURCE,
        )

    try:
        lat, lon = params.as_wgs84
        records = await _fetch_egrid_records(base, *params.as_lv95, canton=canton)
        if not records:
            return ToolResponse.ok(
                f"Kein EGRID gefunden für Koordinaten ({lat}, {lon}) in Kanton {canton}.",
                [],
                match_type="none",
                note=(
                    "Die Koordinate liegt womöglich ausserhalb des Kantons oder auf "
                    "einer Parzellengrenze. Kanton via swisstopo_municipality_at "
                    "prüfen, oder den Punkt leicht verschieben."
                ),
                source=OEREB_SOURCE,
                license=OEREB_LICENSE,
            )

        lines = []
        for record in records:
            # getegrid identifies the parcel, not its municipality: the 2.0
            # answer carries the parcel number and the land-registry district
            # and no municipality name at all. Report what is actually there
            # instead of the "Gemeinde: ?" the old formatter printed.
            detail = ", ".join(
                part
                for part in (
                    f"Parzelle {record['number']}" if record.get("number") else "",
                    f"Gemeinde: {record['municipality']}" if record.get("municipality") else "",
                )
                if part
            )
            lines.append(f"EGRID: {record['egrid']}" + (f" ({detail})" if detail else ""))

        return ToolResponse.ok(
            "\n".join(lines),
            records,
            match_type="exact",
            source=OEREB_SOURCE,
            license=OEREB_LICENSE,
        )

    except Exception as e:
        return ToolResponse.error(
            handle_api_error(e, f"EGRID-Abfrage Kanton {canton}"), source=OEREB_SOURCE
        )


def _find_real_estate(data: object) -> dict | None:
    """Reach the `RealEstate` node of a data-extract answer, or None.

    The envelope is nested three deep and the middle key is not spelled the same
    everywhere: ZH answers `GetExtractByIdResponse.Extract`, BE answers
    `GetExtractByIdResponse.extract`. A `.get("RealEstate", extract)` fallback
    silently descended into the wrong node and reported every parcel in
    Switzerland as unencumbered, so each level is matched explicitly here.

    None means "shape not recognised" — the caller must report that as an
    error, never as an empty extract (it happened for FR and VD on 01.12.2026
    until the `Item` envelope was read).
    """
    if not isinstance(data, dict):
        return None
    # `Item` is the RdppfSVC family (VD, GE, FR): the extract sits directly
    # under it, without the `Extract` level.
    node = data.get("GetExtractByIdResponse", data.get("Item", data))
    if not isinstance(node, dict):
        return None
    for key in ("Extract", "extract"):
        inner = node.get(key)
        if isinstance(inner, dict):
            node = inner
            break
    real_estate = node.get("RealEstate")
    return real_estate if isinstance(real_estate, dict) else None


def _parse_restrictions(data: object) -> list[dict]:
    """Reach `RestrictionOnLandownership` inside a data-extract answer."""
    real_estate = _find_real_estate(data)
    if real_estate is None:
        return []
    restrictions = real_estate.get("RestrictionOnLandownership")
    if isinstance(restrictions, dict):
        return [restrictions]
    return restrictions if isinstance(restrictions, list) else []


def _parse_topics(raw: str | None) -> set[str]:
    """Split the comma-separated topics filter into normalised theme codes."""
    if not raw:
        return set()
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _matches_topics(record: dict, wanted: set[str]) -> bool:
    """True when a restriction belongs to one of the requested themes.

    Matched against both the theme code and its sub-code, because cantons
    disagree on which level carries the distinction: ZH leaves `SubCode` unset
    entirely, while BE files three different sub-codes under the single code
    `ch.Nutzungsplanung`. Filtering on the code alone would make the sub-codes
    unreachable; filtering on the sub-code alone would break ZH outright.
    """
    candidates = {
        value.lower() for value in (record.get("theme_code"), record.get("theme_subcode")) if value
    }
    if candidates & wanted:
        return True
    # Cantonal codes carry the federal theme after the canton: GE files zoning
    # as `ch.GE.NutzungsplanungPrimaire`, GR as `ch.GR.NutzungsplanungFp`
    # (measured 01.12.2026). A filter on the federal `ch.Nutzungsplanung` has
    # to find those too, or it reports zoning-free parcels in two cantons.
    federal = {"ch." + c.split(".", 2)[2] for c in candidates if re.match(r"^ch\.[a-z]{2}\.", c)}
    return any(f.startswith(w) for f in federal for w in wanted)


def _restriction_record(restriction: dict, lang: str = "de") -> dict:
    """Reduce one restriction to the fields a caller can act on.

    Deliberately not the raw object: a single ZH restriction carries a
    fully URL-encoded WMS GetMap request plus the complete legend of its theme,
    and eighteen of those would fill the answer with markup nobody reads.
    """
    theme = restriction.get("Theme")
    theme_text = _localized_text(theme, lang)
    theme_code = ""
    theme_subcode = ""
    if isinstance(theme, dict):
        # `Code` in the spec, `code` as ZH serves it.
        theme_code = str(theme.get("Code") or theme.get("code") or "")
        theme_subcode = str(theme.get("SubCode") or theme.get("subCode") or "")

    office = restriction.get("ResponsibleOffice")
    office_name = _localized_text(office.get("Name"), lang) if isinstance(office, dict) else ""

    provisions = restriction.get("LegalProvisions")
    titles = [
        title
        for p in (provisions if isinstance(provisions, list) else [])
        if isinstance(p, dict)
        for title in [_localized_text(p.get("Title"), lang)]
        if title
    ]

    return {
        "theme": theme_text or theme_code or "Unbekannt",
        "theme_code": theme_code,
        "theme_subcode": theme_subcode,
        "legend_text": _localized_text(
            restriction.get("LegendText") or restriction.get("Information"), lang
        ),
        "lawstatus": _localized_text(restriction.get("Lawstatus"), lang),
        "responsible_office": office_name,
        "legal_provisions": titles,
        "area_share_m2": _number(restriction.get("AreaShare")),
        "part_in_percent": _number(restriction.get("PartInPercent")),
    }


def _one_line(text: str) -> str:
    """Cantonal text as one plain line for the Markdown summary.

    The summary is what the model reads. A line break, a leading `#` or `>` in
    a legend would open a new heading or block there — text from 26 services
    we do not control must not be able to shape that. `results` keeps the
    original.
    """
    flat = " ".join(str(text).split())
    return flat.lstrip("#>-*| ").replace("**", "")


def _number(value: object) -> float | int | None:
    """XML and some JSON cantons send numbers as text; "0" would read as true."""
    if isinstance(value, (int, float)) or value is None:
        return value
    try:
        number = float(str(value))
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


@log_tool_call("swisstopo_get_oereb_extract")
async def get_oereb_extract(
    params: GetOerebExtractInput, ctx: Context | None = None
) -> ToolResponse:
    """Return ÖREB restrictions for a parcel identified by EGRID."""
    canton = params.canton.upper()
    if ctx is not None:
        await ctx.info(f"Rufe ÖREB-Auszug für {params.egrid} (Kanton {canton}) ab …")
    base = get_oereb_endpoint(canton)
    if base is None:
        available = list(get_active_cantons().keys())
        return ToolResponse.error(
            f"⚠️ Kanton {canton} wird nicht unterstützt. "
            f"Verfügbar: {available}. "
            f"Manueller Auszug: {OEREB_MANUAL_URL}",
            source=OEREB_SOURCE,
        )

    if canton in OEREB_PDF_ONLY:
        pdf_url = f"{base}/extract/pdf/?EGRID={params.egrid}"
        note = (
            f"Der Datendienst von {canton} verweigert den strukturierten Auszug "
            "(HTTP 403); das PDF ist der amtliche Auszug. Der EGRID wurde hier "
            "nicht beim Kanton geprüft — swisstopo_oereb_at ermittelt ihn am Punkt."
        )
        if params.topics:
            note += " Der Themenfilter greift nicht: das PDF enthält alle Themen."
        return ToolResponse.ok(
            f"## ÖREB-Auszug für {params.egrid}\n\n"
            f"Kanton {canton} gibt den Auszug nur als PDF heraus: {pdf_url}",
            [{"egrid": params.egrid, "pdf_url": pdf_url}],
            match_type="exact",
            note=note,
            source=OEREB_SOURCE,
            license=OEREB_LICENSE,
        )

    try:
        # No TOPICS on the wire, on purpose. The parameter is honoured by some
        # cantons and ignored by others — BE filters on it, ZH returns the same
        # eighteen restrictions whatever is passed, including a nonsense value.
        # Sending it would make the filter's behaviour depend on which canton
        # the caller happens to ask about, and would leave the "your filter
        # matched nothing" case indistinguishable from "this parcel carries no
        # restrictions" wherever it *did* work. Fetching everything and
        # filtering below is uniform and keeps the full theme list in hand to
        # report back. The extra payload is ~90-210 KB, already the size of an
        # unfiltered extract.

        # LANG only where OEREB_SEND_LANG allows it (FR, de/fr): TI rejects
        # `LANG=de` (400), VD, GE and JU answer it with 500 (measured
        # 01.12.2026). Every other canton answers without it, and the answer
        # carries the languages it has — `_localized_text` picks `params.lang`
        # from those and falls back to what is there.
        fmt = _oereb_format(canton)
        query = f"EGRID={params.egrid}&GEOMETRY=false"
        if params.lang in OEREB_SEND_LANG.get(canton, frozenset()):
            query += f"&LANG={params.lang}"
        url = _oereb_url(canton, base, "extract", query)

        # An unknown EGRID is a 204 with an empty body on ZH and a 404
        # elsewhere. Both mean "no such parcel here", and neither is JSON.
        # `request_with_retry` raises on a 404 rather than returning it — that is
        # right for every other caller and wrong for this one, where the 404 is
        # an answer, so it is caught back into the same reply the 204 produces.
        try:
            response = await request_with_retry(
                "GET",
                url,
                timeout=OEREB_EXTRACT_TIMEOUT,
                total_budget=OEREB_EXTRACT_BUDGET,
                ctx=ctx,
                retry_429_only_with_hint=True,
                retry_read_timeout=False,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            response = exc.response
        if response.status_code in (204, 404) or not response.content.strip():
            return ToolResponse.ok(
                f"EGRID '{params.egrid}' nicht gefunden in Kanton {canton}.",
                [],
                match_type="none",
                note=(
                    f"Der EGRID {params.egrid} ist im Kanton {canton} unbekannt. "
                    "Kanton prüfen — EGRIDs sind kantonal geführt — oder den "
                    "EGRID via swisstopo_get_egrid neu ermitteln."
                ),
                source=OEREB_SOURCE,
                license=OEREB_LICENSE,
            )

        payload = _parse_xml(response.content) if fmt == "xml" else response.json()
        if _find_real_estate(payload) is None:
            # Never "no restrictions": an unread answer is not an empty extract.
            return ToolResponse.error(
                f"Die Antwort des ÖREB-Dienstes von Kanton {canton} hat eine "
                "unbekannte Form (kein RealEstate) — der Auszug ist nicht lesbar. "
                f"Amtlicher Auszug von Hand: {OEREB_MANUAL_URL}",
                source=OEREB_SOURCE,
            )
        restriction_measures = _parse_restrictions(payload)

        if not restriction_measures:
            return ToolResponse.ok(
                f"## ÖREB-Auszug für {params.egrid}\n\nKeine Eigentumsbeschränkungen gefunden.",
                [],
                match_type="none",
                note=(
                    "Kein Treffer heisst hier: für dieses Grundstück sind gar "
                    "keine Beschränkungen eingetragen — der Auszug ist leer, "
                    "unabhängig von einem Themenfilter."
                ),
                source=OEREB_SOURCE,
                license=OEREB_LICENSE,
            )

        records = [
            _restriction_record(r, params.lang) for r in restriction_measures if isinstance(r, dict)
        ]

        wanted = _parse_topics(params.topics)
        if wanted:
            matched = [r for r in records if _matches_topics(r, wanted)]
            if not matched:
                # An empty filter result must not read like an unencumbered
                # parcel — that is the same silent-wrong-answer the envelope
                # parsing produced. Name the codes that are actually on this
                # extract so the next call can be right.
                offered = sorted({code for r in records for code in (r["theme_code"],) if code})
                return ToolResponse.ok(
                    f"## ÖREB-Auszug für {params.egrid}\n\n"
                    f"Keine Beschränkung im Thema '{params.topics}'. "
                    f"Das Grundstück trägt {len(records)} Beschränkung(en) in "
                    "anderen Themen.",
                    [],
                    match_type="none",
                    note=(
                        f"Verfügbare Themen für diesen EGRID: {offered}. "
                        "Der Filter vergleicht Themencode und Subcode exakt "
                        "(Gross-/Kleinschreibung egal) — ohne `topics` erneut "
                        "abfragen, um alles zu sehen."
                    ),
                    source=OEREB_SOURCE,
                    license=OEREB_LICENSE,
                )
            records = matched

        topics_grouped: dict[str, list[dict]] = {}
        for record in records:
            topics_grouped.setdefault(record["theme"], []).append(record)

        lines = [f"## ÖREB-Auszug für {params.egrid}", ""]
        for topic_name, grouped in topics_grouped.items():
            lines.append(f"### {_one_line(topic_name)}")
            for r in grouped:
                # One bullet per restriction, its own attributes nested under
                # it. A theme routinely carries five or more restrictions, and
                # a flat list of `Beschreibung/Rechtsstatus/…` lines leaves no
                # way to tell which authority goes with which zone.
                head = _one_line(r["legend_text"] or topic_name)
                if r["lawstatus"]:
                    head += f" — {_one_line(r['lawstatus'])}"
                lines.append(f"- **{head}**")
                if r["area_share_m2"] is not None:
                    share = f"  - Fläche: {r['area_share_m2']} m²"
                    # Only when it carries information: cantons that do not
                    # compute the share still send the field, as a zero.
                    if r["part_in_percent"]:
                        share += f" ({r['part_in_percent']} % der Parzelle)"
                    lines.append(share)
                if r["responsible_office"]:
                    lines.append(f"  - Zuständige Stelle: {_one_line(r['responsible_office'])}")
                provisions = r["legal_provisions"]
                for provision in provisions[:3]:
                    lines.append(f"  - Rechtliche Grundlage: {_one_line(provision)}")
                # The summary shows the first three; `results` carries them all.
                # Say so rather than let the shortened list read as complete.
                if len(provisions) > 3:
                    lines.append(
                        f"  - … {len(provisions) - 3} weitere Rechtsgrundlagen "
                        "(vollständig in `results`)"
                    )
            lines.append("")

        return ToolResponse.ok(
            "\n".join(lines).rstrip(),
            records,
            match_type="exact",
            source=OEREB_SOURCE,
            license=OEREB_LICENSE,
        )

    except Exception as e:
        return ToolResponse.error(
            handle_api_error(e, f"ÖREB-Auszug Kanton {canton}"), source=OEREB_SOURCE
        )


class OerebAtInput(SwissPointInput):
    """Input for `swisstopo_oereb_at` — a point plus the canton."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", strict=True)

    canton: str = Field(
        ...,
        min_length=2,
        max_length=2,
        pattern=CANTON_PATTERN,
        description="Kantonskürzel (z.B. 'ZH', 'BE')",
    )
    topics: str | None = Field(
        default=None, max_length=200, pattern=TOPICS_PATTERN, description=TOPICS_DESCRIPTION
    )
    lang: str = Field(
        default="de",
        pattern=LANG_PATTERN,
        description=(
            "Bevorzugte Sprache (de, fr, it, en). Gilt, wenn der Kanton sie im "
            "Auszug liefert, sonst kommt die Sprache des Kantons."
        ),
    )


@log_tool_call("swisstopo_oereb_at")
async def oereb_at(params: OerebAtInput, ctx: Context | None = None) -> ToolResponse:
    """Return ÖREB restrictions at a coordinate, resolving the EGRID internally.

    The two-step chain (coordinate → EGRID → extract) was the shape the audit
    flags: the intermediate EGRID is an upstream identifier, not something the
    caller asked for (ARCH-007).
    """
    canton = params.canton.upper()
    base = get_oereb_endpoint(canton)
    if base is None:
        available = list(get_active_cantons().keys())
        return ToolResponse.error(
            f"⚠️ Kanton {canton} wird nicht unterstützt. "
            f"Verfügbar: {available}. "
            f"Manueller Auszug: {OEREB_MANUAL_URL}",
            source=OEREB_SOURCE,
        )

    try:
        lat, lon = params.as_wgs84
        records = await _fetch_egrid_records(base, *params.as_lv95, ctx=ctx, canton=canton)
        egrid = _first_egrid(records)
    except Exception as e:
        return ToolResponse.error(
            handle_api_error(e, f"ÖREB-Abfrage Kanton {canton}"), source=OEREB_SOURCE
        )

    if egrid is None:
        return ToolResponse.ok(
            f"Kein Grundstück an ({lat}, {lon}) in Kanton {canton} gefunden.",
            [],
            match_type="none",
            source=OEREB_SOURCE,
            license=OEREB_LICENSE,
            note=(
                "Die Koordinate liegt womöglich ausserhalb des Kantons oder auf "
                "einer Parzellengrenze. Kanton via swisstopo_municipality_at "
                "prüfen, oder den Punkt leicht verschieben."
            ),
        )

    try:
        extract_input = GetOerebExtractInput(
            egrid=egrid, canton=canton, topics=params.topics, lang=params.lang
        )
    except ValueError:
        # A canton may hand back an EGRID outside the input pattern; that is an
        # answer to report, not a crash.
        return ToolResponse.error(
            f"Kanton {canton} lieferte einen EGRID in unerwarteter Form: {egrid!r}.",
            source=OEREB_SOURCE,
        )
    return await get_oereb_extract(extract_input, ctx=ctx)
