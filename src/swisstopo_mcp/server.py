"""
swisstopo-mcp — MCP-Server fuer schweizerische Bundesgeodaten.

20 Tools aus 10 Quellen-Familien: REST, Geocoding, Hoehe, REFRAME
(Koordinatenumrechnung), STAC, WMTS, OEREB, die konsolidierte Geodaten-Fassade
(Strassenverzeichnis, geodienste.ch, OEREB-Verfuegbarkeit), OpenStreetMap-POIs
via Overpass, plus die administrative Adressebene via OpenPLZ
(PLZ -> Gemeinde/BFS-Nr -> Bezirk -> Kanton).
Alle Endpunkte sind offen (kein API-Schluessel erforderlich, ausser OEREB-Kanton).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from mcp import types
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from swisstopo_mcp import __version__
from swisstopo_mcp.api_client import create_shared_client, set_shared_client
from swisstopo_mcp.config import settings
from swisstopo_mcp.logging_config import configure_logging, get_logger
from swisstopo_mcp.models import ToolResponse
from swisstopo_mcp.observability import setup_tracing, shutdown_tracing

configure_logging(settings.log_level)
_log = get_logger("swisstopo_mcp.server")


# Process-wide resources (shared httpx client + tracing), reference-counted.
#
# The MCPServer lifespan is *not* a per-process hook: under streamable-http the
# SDK runs it once per MCP **session** (measured — three `initialize` POSTs
# produced three startups, and a `DELETE /mcp` on one of three open sessions
# produced one shutdown). Owning the client directly in that lifespan meant each
# new session clobbered the previous session's client, and the first session to
# disconnect closed the client and tore down tracing for everyone still
# connected — leaving them on a fresh client per tool call (audit SDK-001).
#
# A refcount makes the lifespan safe to enter any number of times: the resources
# are built on the first entry and released on the last exit. `build_http_app`
# additionally holds one reference for the whole ASGI app lifetime, so on the
# HTTP transport the count never reaches zero while the process is serving.
#
# No lock: the refcount is read and written with no `await` in between, so
# within one event loop the sequence is atomic. The single await (`aclose`)
# happens after the globals are already cleared.
_resource_refs = 0
_resource_client = None


@asynccontextmanager
async def server_resources():
    """Acquire the shared httpx client and tracing for the caller's lifetime.

    Idempotent and reference-counted — see the note above. Safe to nest.
    """
    global _resource_refs, _resource_client

    if _resource_refs == 0:
        # Before create_shared_client(): the httpx auto-instrumentation patches
        # the client class, so a client built earlier would never be traced
        # (OBS-006).
        setup_tracing()
        _resource_client = create_shared_client()
        set_shared_client(_resource_client)
        _log.info("server_started")
    _resource_refs += 1

    try:
        yield
    finally:
        _resource_refs -= 1
        if _resource_refs == 0:
            client, _resource_client = _resource_client, None
            set_shared_client(None)
            if client is not None:
                await client.aclose()
            shutdown_tracing()
            _log.info("server_stopped")


@asynccontextmanager
async def lifespan(server: MCPServer):
    """MCP session lifespan.

    On stdio this runs once, because the process serves one session. On
    streamable-http the SDK runs it per session, which is why the resources it
    needs live behind `server_resources()` rather than in here (SDK-001).
    """
    async with server_resources():
        yield


class _SwisstopoMCP(MCPServer):
    """MCPServer that maps the envelope's `is_error` onto the protocol flag.

    Handled execution errors are returned as a `ToolResponse` with
    `is_error: true` rather than raised, which is what keeps them out of the
    JSON-RPC error channel — the separation OBS-001 asks for. But the SDK builds
    a `CallToolResult` with `isError=False` for any tool that returns normally,
    so the payload field was the *only* signal: a spec-conformant client reading
    `CallToolResult.is_error` saw success for every handled error and would pass
    a German error string downstream as though it were geodata (audit OBS-001).

    mcp 2.x changed the seam, and the 1.x version of this override would have
    become a silent pass-through: it matched on the `(content, structured)`
    tuple 1.x returned, while 2.x hands back a `CallToolResult` that never
    matches — so every handled error would again have reported `is_error:
    false` with no test noticing. (The signature would also have broken
    outright: the SDK now calls `call_tool(name, arguments, context)`.)

    Since 2.x already returns a validated `CallToolResult`, the flag is flipped
    on a copy instead of rebuilding the result. That is strictly better than
    the 1.x approach, which bypassed the SDK's output-schema validation on the
    error path; nothing is reconstructed here, so nothing skips validation.
    `tests/test_protocol_errors.py` asserts the structured content still
    validates.
    """

    async def call_tool(  # type: ignore[override]
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context | None = None,
    ) -> Any:
        result = await super().call_tool(name, arguments, context)
        if isinstance(result, types.CallToolResult) and not result.is_error:
            structured = result.structured_content
            if isinstance(structured, dict) and structured.get("is_error") is True:
                return result.model_copy(update={"is_error": True})
        return result


def _transport_security() -> TransportSecuritySettings:
    """Host/Origin allow-list for the HTTP transport (audit SDK-004 / SEC-005).

    Without this the SDK keeps its localhost-only default list and rejects
    every MCP request behind an ingress: 403 on a configured Origin, 421 on
    the forwarded Host, while /healthz stays 200 so the readiness probe hides
    it. DNS-rebinding protection stays ON — the fix is to feed it the
    deployment's real hosts and origins, never to disable it (SEC-005 depends
    on it).

    Under mcp 2.x this is a per-app kwarg rather than a constructor argument.
    """
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.allowed_hosts_list,
        allowed_origins=settings.transport_origins_list,
    )


# SEP-2549, Spec 2026-07-28: die auflistenden Methoden tragen `ttlMs` und
# `cacheScope`. Das SDK setzt beides auf «sofort veraltet, nie geteilt» — ein
# Server ohne `cache_hints` verhaelt sich also nicht neutral, sondern laesst
# jeden Client bei jeder Verbindung neu auflisten, fuer Listen, die beim Import
# feststehen und sich zur Laufzeit des Prozesses nicht aendern koennen.
#
# `public` folgt aus der Sache, nicht aus Bequemlichkeit: die 20 Tools werden
# per Dekorator beim Import registriert, es gibt keine Filterung nach Aufrufer.
# Sobald eine Liste vom Aufrufer abhaengt, muss der Scope im selben Commit auf
# `private` wechseln.
#
# `resources/read` und `prompts/get` stehen bewusst nicht dabei: das waere eine
# Zusicherung ueber den INHALT statt ueber das Verzeichnis. Der Layer-Katalog
# unter `swisstopo://catalogue/layers` zaehlt die Kantone mit, die ein Thema
# frei anbieten — eine Zahl, die sich aendert, ohne dass der Prozess neu
# startet.
LIST_CACHE_TTL_MS = 300_000

# Annotiert, nicht inferiert: `MCPServer` nimmt
# `Mapping[CacheableMethod, CacheHint]`, und ein Literal ohne Annotation
# inferiert mypy als `str`. Der Gate `mypy src/` meldet das, die Tests nicht —
# die laufen zur Laufzeit einwandfrei.
CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    "tools/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "resources/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "resources/templates/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "prompts/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "server/discover": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
}

# Die Identitaet des Servers — auf der 2026-07-28-Wire der einzige Kanal, ueber
# den ein Client erfaehrt, mit wem er spricht.
#
# Die Handshake-Aera traegt sie im `initialize`-Resultat; `2026-07-28` hat kein
# `initialize` mehr. Stattdessen stempelt das SDK `serverInfo` in das `_meta`
# jeder Antwort, und `server/discover` liefert Capabilities und Instructions.
# Gemessen vor dieser Aenderung: jede Antwort trug
# `{"name": "swisstopo_mcp", "version": ""}` — `MCPServer` defaultet `version`
# auf den Leerstring und erfindet nie eine. Ein Client konnte also nicht sagen,
# welche Fassung dieses Servers ihm antwortet, und ein Bug-Report konnte es
# nicht nennen.
#
# `version` kommt aus den Paket-Metadaten (`scripts/check_version_sync.py`
# verbietet ein Literal in `src/`), die uebrigen Felder spiegeln `server.json`,
# damit Registry-Eintrag und Wire-Identitaet dieselbe Auskunft geben.
#
# `name` bleibt `swisstopo_mcp`: daran haengt das Tool-Praefix
# (`tests/test_tool_namespace.py`), nicht die Anzeige. Der Anzeigename ist
# `title`.
SERVER_TITLE = "Swisstopo — Schweizer Bundesgeodaten"
SERVER_DESCRIPTION = "Swiss federal geodata: geocoding, height, STAC, WMTS, OEREB and more"
SERVER_WEBSITE_URL = "https://github.com/malkreide/swisstopo-mcp"

mcp = _SwisstopoMCP(
    "swisstopo_mcp",
    title=SERVER_TITLE,
    description=SERVER_DESCRIPTION,
    website_url=SERVER_WEBSITE_URL,
    version=__version__,
    cache_hints=CACHE_HINTS,
    lifespan=lifespan,
    instructions=(
        "Swiss federal geodata server with 20 tools. "
        "swisstopo_map_query is the national map catalogue (api3.geo.admin.ch) and "
        "takes one `operation` per call: search_layers to discover layer IDs, "
        "layer_info for a layer's queryable fields, then features_at_point (spatial) "
        "or features_by_attribute (by value), and feature_by_id for one full record. "
        "PRECEDENCE for point questions — prefer the direct tool over the generic one: "
        "Bauzone → swisstopo_zoning_at (use swisstopo_map_query with "
        "operation='features_at_point' on ch.are.bauzonen only when raw layer "
        "attributes are needed; swisstopo_query_geodata with "
        "geodienste:nutzungsplanung:<kanton> only for "
        "cantonal Nutzungsplanung beyond the harmonised ARE layer). "
        "Gemeinde/BFS-Nummer → swisstopo_municipality_at. "
        "ÖREB-Beschränkungen → swisstopo_oereb_at (swisstopo_get_egrid only when the "
        "parcel ID itself is wanted). "
        "swisstopo_geocode converts addresses to coordinates. "
        "swisstopo_get_height returns elevation. "
        "Point-based tools (swisstopo_get_height, swisstopo_map_query with "
        "operation='features_at_point', "
        "swisstopo_get_egrid) take EITHER lat/lon (WGS84) OR easting/northing "
        "(LV95, EPSG:2056) — pass one pair, not both. swisstopo_elevation_profile "
        "takes coordinate_system='lv95' for LV95 support points. "
        "swisstopo_convert_coordinates converts explicitly via the official "
        "REFRAME service when a caller needs the numbers themselves "
        "(note its axis order: easting=lon, northing=lat). "
        "swisstopo_search_geodata finds downloadable datasets (orthophotos, 3D models, etc.). "
        "swisstopo_map_url generates shareable map links. "
        "ÖREB tools (swisstopo_get_egrid, swisstopo_get_oereb_extract) require a canton parameter. "
        "For interkantonale/OSM data use the consolidated façade: "
        "swisstopo_list_available_layers → swisstopo_query_geodata (strassenverzeichnis, "
        "geodienste:<topic>:<canton>, oereb-verfuegbarkeit). "
        "swisstopo_query_osm_features returns OpenStreetMap POIs (schools, playgrounds, …) "
        "around a point via Overpass (ODbL, separate rate-limited source). "
        "For the administrative address level (PLZ → Gemeinde → Bezirk → Kanton) "
        "use swisstopo_lookup_postal_code, swisstopo_find_commune and swisstopo_search_address (OpenPLZ, "
        "separate BFS/swisstopo OGD source). These return the amtliche "
        "BFS-Gemeindenummer (bfs_commune_number) — the join key to BFS statistics "
        "(swiss-statistics-mcp) and zurich-opendata-mcp."
    ),
)

# --- Geocoding Tools ---
from swisstopo_mcp.geocoding import (  # noqa: E402
    GeocodeInput,
    ReverseGeocodeInput,
    geocode,
    reverse_geocode,
)


@mcp.tool(
    name="swisstopo_geocode",
    annotations=ToolAnnotations(
        title="Adresse geocodieren",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_geocode(params: GeocodeInput) -> ToolResponse:
    """Wandelt eine Adresse, einen Ortsnamen oder eine PLZ in Koordinaten um (Geocoding).

    <use_case>Startpunkt für ortsbezogene Abfragen: Adresse → Koordinaten, die danach
    an swisstopo_get_height, swisstopo_map_query (operation='features_at_point')
    oder swisstopo_get_egrid übergeben werden.</use_case>
    """
    return await geocode(params)


@mcp.tool(
    name="swisstopo_reverse_geocode",
    annotations=ToolAnnotations(
        title="Koordinaten zu Adresse",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_reverse_geocode(params: ReverseGeocodeInput) -> ToolResponse:
    """Findet die nächstgelegene Adresse zu gegebenen WGS84-Koordinaten (Reverse Geocoding).

    <use_case>Koordinaten aus Karte oder GPS in eine lesbare Adresse auflösen.</use_case>
    """
    return await reverse_geocode(params)


# --- REST API Tools ---
from swisstopo_mcp.rest_api import (  # noqa: E402
    MapQueryInput,
    MunicipalityAtInput,
    ZoningAtInput,
    map_query,
    municipality_at,
    zoning_at,
)


@mcp.tool(
    name="swisstopo_map_query",
    annotations=ToolAnnotations(
        title="Nationaler Kartenkatalog: Layer und Features",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_map_query(params: MapQueryInput, ctx: Context | None = None) -> ToolResponse:
    """Fragt den nationalen Swisstopo-Kartenkatalog ab (500+ Layer): Layer finden, Felder ansehen, Features abfragen.

    <use_case>Der übliche Ablauf ist eine Kette: operation='search_layers' liefert
    Layer-IDs, operation='layer_info' zeigt deren abfragbare Felder, danach
    operation='features_at_point' (räumlich) oder 'features_by_attribute'
    (nach Attributwert), und operation='feature_by_id' holt ein einzelnes
    Feature vollständig.</use_case>
    <important_notes>Genau eine operation pro Aufruf. Felder, die zu einer anderen
    operation gehören, werden abgelehnt statt ignoriert — die Fehlermeldung nennt
    die zulässigen.</important_notes>
    <important_notes>Für Bauzone bzw. Gemeinde gibt es direkte Tools
    (swisstopo_zoning_at, swisstopo_municipality_at). 'features_at_point' nur nutzen,
    wenn zusätzliche Rohattribute gebraucht werden oder ein anderer Layer gefragt
    ist.</important_notes>
    <important_notes>Das ist der nationale Katalog von api3.geo.admin.ch. Für
    interkantonale und kantonale Quellen ist swisstopo_list_available_layers →
    swisstopo_query_geodata zuständig, für herunterladbare Datensätze
    swisstopo_search_geodata.</important_notes>
    """
    return await map_query(params, ctx)


# --- STAC Tools ---
from swisstopo_mcp.stac import (  # noqa: E402
    GetCollectionInput,
    SearchGeodataInput,
    get_collection,
    search_geodata,
)


@mcp.tool(
    name="swisstopo_search_geodata",
    annotations=ToolAnnotations(
        title="Geodaten suchen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_search_geodata(params: SearchGeodataInput) -> ToolResponse:
    """Durchsucht den STAC-Katalog nach herunterladbaren Geodaten.

    <use_case>Findet Orthophotos, Höhenmodelle (swissALTI3D), 3D-Gebäude und
    historische Karten zum Download.</use_case>
    <important_notes>Liefert Collections/Metadaten; Download-Links via
    swisstopo_get_collection.</important_notes>
    """
    return await search_geodata(params)


@mcp.tool(
    name="swisstopo_get_collection",
    annotations=ToolAnnotations(
        title="Geodaten-Details abrufen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_get_collection(params: GetCollectionInput) -> ToolResponse:
    """Ruft Detailinformationen und Download-Links einer STAC-Collection ab.

    <use_case>Zweiter Schritt nach swisstopo_search_geodata, um Assets/Download-URLs
    einer Collection zu erhalten.</use_case>
    """
    return await get_collection(params)


# --- WMTS Tools ---
from swisstopo_mcp.wmts import MapUrlInput, build_map_url  # noqa: E402


@mcp.tool(
    name="swisstopo_map_url",
    annotations=ToolAnnotations(
        title="Karten-URL generieren",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_map_url(params: MapUrlInput) -> ToolResponse:
    """Generiert eine teilbare map.geo.admin.ch-URL zum Öffnen im Browser.

    <use_case>Einen Kartenausschnitt mit optionalen Layern als Link bereitstellen
    (kein Datenabruf).</use_case>
    """
    return await build_map_url(params)


# --- Height Tools ---
from swisstopo_mcp.height import (  # noqa: E402
    ElevationProfileInput,
    HeightInput,
    elevation_profile,
    get_height,
)


@mcp.tool(
    name="swisstopo_get_height",
    annotations=ToolAnnotations(
        title="Höhe abfragen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_get_height(params: HeightInput) -> ToolResponse:
    """Gibt die Höhe über Meer (m ü. M.) an einer Koordinate zurück.

    <use_case>Punkthöhe für eine Adresse/Koordinate; für Linien siehe
    swisstopo_elevation_profile.</use_case>
    <important_notes>Koordinaten entweder als lat/lon (WGS84) ODER als
    easting/northing (LV95) angeben — nicht beides.</important_notes>
    """
    return await get_height(params)


@mcp.tool(
    name="swisstopo_elevation_profile",
    annotations=ToolAnnotations(
        title="Höhenprofil berechnen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_elevation_profile(params: ElevationProfileInput, ctx: Context) -> ToolResponse:
    """Berechnet ein Höhenprofil entlang einer Linie aus mehreren Koordinatenpaaren.

    <use_case>Höhenverlauf z.B. für Wander-/Schulweg-Analysen.</use_case>
    <important_notes>Benötigt ≥2 Koordinatenpaare. Standard ist WGS84
    ('lat1,lon1;lat2,lon2;…'); für LV95 coordinate_system='lv95' setzen und die
    Paare als 'easting,northing' übergeben.</important_notes>
    """
    return await elevation_profile(params, ctx=ctx)


@mcp.tool(
    name="swisstopo_zoning_at",
    annotations=ToolAnnotations(
        title="Bauzone an Koordinate",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_zoning_at(params: ZoningAtInput) -> ToolResponse:
    """Gibt die harmonisierte Bauzone an einer Koordinate zurück (ch.are.bauzonen, ARE).

    <use_case>«Welche Bauzone gilt hier?» in einem Aufruf — ohne vorher die
    Layer-ID via swisstopo_map_query erst suchen zu müssen.</use_case>
    <important_notes>Der harmonisierte ARE-Layer ist eine Synthese für die
    schweizweite Vergleichbarkeit und NICHT rechtsverbindlich — verbindlich ist
    allein die kantonale/kommunale Nutzungsplanung. Der Hinweis steht in jedem
    Resultat. Koordinaten als lat/lon (WGS84) oder easting/northing (LV95).</important_notes>
    """
    return await zoning_at(params)


@mcp.tool(
    name="swisstopo_municipality_at",
    annotations=ToolAnnotations(
        title="Gemeinde an Koordinate",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_municipality_at(params: MunicipalityAtInput) -> ToolResponse:
    """Gibt Gemeinde, BFS-Nummer und Kanton an einer Koordinate zurück (swissBOUNDARIES3D).

    <use_case>Koordinate → amtliche BFS-Gemeindenummer, der Join-Key zu
    swiss-statistics-mcp und zurich-opendata-mcp.</use_case>
    <important_notes>Der Layer führt eine Fläche pro historischem Jahrgang; es
    wird der aktuelle Stand zurückgegeben. Auf einer Gemeindegrenze oder
    ausserhalb der Schweiz bleibt das Resultat leer.</important_notes>
    """
    return await municipality_at(params)


# --- Coordinate Tools ---
from swisstopo_mcp.coords import (  # noqa: E402
    ConvertCoordinatesInput,
    convert_coordinates,
)


@mcp.tool(
    name="swisstopo_convert_coordinates",
    annotations=ToolAnnotations(
        title="Koordinaten umrechnen (REFRAME)",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_convert_coordinates(params: ConvertCoordinatesInput) -> ToolResponse:
    """Rechnet Koordinaten amtlich zwischen WGS84 und LV95 um (swisstopo REFRAME).

    <use_case>Wenn Koordinaten in LV95 (EPSG:2056) vorliegen und für die übrigen
    Tools nach WGS84 gebracht werden müssen — oder umgekehrt für den
    Katasterbezug, wo Zentimeter zählen.</use_case>
    <important_notes>Achsenreihenfolge beachten: REFRAME benennt beide Eingaben
    easting/northing. Bei wgs84_to_lv95 ist easting der LÄNGENgrad und northing
    der BREITENgrad — umgekehrt zur lat/lon-Reihenfolge der übrigen Tools.
    Vertauschte Achsen werden abgewiesen, nicht stillschweigend umgerechnet.</important_notes>
    """
    return await convert_coordinates(params)


# --- ÖREB Tools ---
from swisstopo_mcp.oereb import (  # noqa: E402
    GetEgridInput,
    GetOerebExtractInput,
    OerebAtInput,
    get_egrid,
    get_oereb_extract,
    oereb_at,
)


@mcp.tool(
    name="swisstopo_get_egrid",
    annotations=ToolAnnotations(
        title="Grundstück-ID (EGRID) ermitteln",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_get_egrid(params: GetEgridInput) -> ToolResponse:
    """Ermittelt die EGRID (Grundstück-ID) aus Koordinaten für einen bestimmten Kanton.

    <use_case>Grundstück-ID (EGRID) zu einer Koordinate, wenn die ID selbst
    gebraucht wird. Für die Beschränkungen direkt swisstopo_oereb_at nutzen — das
    löst den EGRID intern auf.</use_case>
    <important_notes>Alle 26 Kantone. Ein Kantonsdienst kann zeitweise
    ausfallen — dann kommt eine Fehlermeldung, kein leeres Ergebnis.</important_notes>
    """
    return await get_egrid(params)


@mcp.tool(
    name="swisstopo_get_oereb_extract",
    annotations=ToolAnnotations(
        title="ÖREB-Auszug abrufen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_get_oereb_extract(params: GetOerebExtractInput, ctx: Context) -> ToolResponse:
    """Ruft öffentlich-rechtliche Eigentumsbeschränkungen (ÖREB) für ein Grundstück (EGRID) ab.

    <use_case>ÖREB-Auszug zu einem bereits bekannten EGRID. Wer von einer
    Koordinate ausgeht, nimmt swisstopo_oereb_at — das erledigt beide Schritte
    in einem Aufruf.</use_case>
    <important_notes>Alle 26 Kantone. NE liefert nur den Link zum amtlichen
    PDF. Ein Kantonsdienst kann zeitweise ausfallen — dann kommt eine
    Fehlermeldung, kein leeres Ergebnis.</important_notes>
    """
    return await get_oereb_extract(params, ctx=ctx)


@mcp.tool(
    name="swisstopo_oereb_at",
    annotations=ToolAnnotations(
        title="ÖREB-Auszug an Koordinate",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def swisstopo_oereb_at(params: OerebAtInput, ctx: Context) -> ToolResponse:
    """Gibt die ÖREB-Eigentumsbeschränkungen an einer Koordinate zurück (ein Aufruf).

    <use_case>«Welche Beschränkungen gelten auf diesem Grundstück?» — löst den
    EGRID intern auf. Das ist der normale Weg; swisstopo_get_egrid braucht es
    nur, wer die Parzellen-ID selbst benötigt.</use_case>
    <important_notes>Alle 26 Kantone; NE liefert nur den Link zum amtlichen
    PDF. Ein Kantonsdienst kann zeitweise ausfallen — dann kommt eine
    Fehlermeldung, kein leeres Ergebnis. Koordinaten als lat/lon (WGS84) oder
    easting/northing (LV95).</important_notes>
    """
    return await oereb_at(params, ctx=ctx)


# --- Consolidated Geodata Façade (Phase-2 Geodaten-Erweiterung) ---
from swisstopo_mcp.geodata import (  # noqa: E402
    ListLayersInput,
    QueryGeodataInput,
    list_available_layers,
    query_geodata,
)


@mcp.tool(
    name="swisstopo_list_available_layers",
    annotations=ToolAnnotations(
        title="Verfügbare Geodaten-Layer auflisten",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def list_available_layers_tool(params: ListLayersInput) -> ToolResponse:
    """Discovery-Tool: listet die Layer-Kennungen, die swisstopo_query_geodata akzeptiert.

    <use_case>Erster Schritt vor swisstopo_query_geodata: herausfinden, welche Datensätze
    (Strassenverzeichnis, ÖREB-Verfügbarkeit, interkantonale geodienste.ch-Topics)
    verfügbar und ohne Vertrag frei nutzbar sind. Für konkrete
    geodienste-Kennungen einen Kanton angeben (z.B. canton='ZH').</use_case>
    """
    return await list_available_layers(params)


@mcp.tool(
    name="swisstopo_query_geodata",
    annotations=ToolAnnotations(
        title="Geodaten abfragen (Fassade)",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def query_geodata_tool(params: QueryGeodataInput) -> ToolResponse:
    """Einheitliche Fassade über mehrere Geodaten-Quellen anhand einer Layer-Kennung.

    <use_case>Ein Tool für drei Quellen: 'strassenverzeichnis' (Strassen um einen
    Punkt), 'oereb-verfuegbarkeit' (ÖREB-Status/Zuständigkeit an einem Punkt) und
    'geodienste:&lt;topic&gt;:&lt;KANTON&gt;' (interkantonale Basisgeodaten via OGC API
    Features). Genau eine Ortsangabe (point | bbox | commune) übergeben.</use_case>
    <important_notes>Gültige Layer-Kennungen via swisstopo_list_available_layers.
    geodienste-Layer erfordern bbox oder point (mit radius_m).</important_notes>
    """
    return await query_geodata(params)


# --- OpenStreetMap POIs via Overpass (separate tool, ODbL) ---
from swisstopo_mcp.overpass import QueryOsmFeaturesInput, query_osm_features  # noqa: E402


@mcp.tool(
    name="swisstopo_query_osm_features",
    annotations=ToolAnnotations(
        title="OpenStreetMap-POIs abfragen (Overpass)",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def query_osm_features_tool(
    params: QueryOsmFeaturesInput, ctx: Context | None = None
) -> ToolResponse:
    """Findet OpenStreetMap-POIs (Schulen, Spielplätze, Apotheken …) im Umkreis.

    <use_case>Beantwortet «Welche Schulhäuser/Spielplätze liegen im Umkreis von R
    Metern um diesen Punkt/diese Adresse?». Ergänzt die amtlichen swisstopo-Daten
    um Points-of-Interest aus OpenStreetMap.</use_case>
    <important_notes>Quelle OpenStreetMap (ODbL, © OpenStreetMap contributors),
    nicht swisstopo. Overpass hat Rate-Limits/Timeouts — kleiner Radius bevorzugt;
    bei Überlastung kommt eine sprechende Fehlermeldung statt Daten.</important_notes>
    """
    return await query_osm_features(params, ctx)


# --- OpenPLZ: administrative address level (PLZ → Gemeinde/BFS → Bezirk → Kanton) ---
from swisstopo_mcp.openplz import (  # noqa: E402
    FindCommuneInput,
    LookupPostalCodeInput,
    SearchAddressInput,
    find_commune,
    lookup_postal_code,
    search_address,
)


@mcp.tool(
    name="swisstopo_lookup_postal_code",
    annotations=ToolAnnotations(
        title="PLZ zu Gemeinde/BFS-Nummer auflösen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def lookup_postal_code_tool(params: LookupPostalCodeInput) -> ToolResponse:
    """Löst eine Schweizer PLZ in Ort, Gemeinde, Bezirk und Kanton auf (OpenPLZ, amtlich).

    <use_case>Beantwortet «Zu welcher Gemeinde/welchem Kanton gehört PLZ 8001?» und
    liefert die BFS-Gemeindenummer (`bfs_commune_number`).</use_case>
    <important_notes>`bfs_commune_number` ist der amtliche Join-Schlüssel zu
    BFS-Statistikdaten (swiss-statistics-mcp) und zu zurich-opendata-mcp. Quelle
    OpenPLZ (BFS/swisstopo OGD), nicht die swisstopo-Geodaten. Eine unbekannte PLZ
    liefert eine leere Trefferliste mit erklärendem Hinweis.</important_notes>
    """
    return await lookup_postal_code(params)


@mcp.tool(
    name="swisstopo_find_commune",
    annotations=ToolAnnotations(
        title="Gemeinde auflösen (Name ↔ BFS-Nummer, Kanton/Bezirk)",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def find_commune_tool(params: FindCommuneInput, ctx: Context | None = None) -> ToolResponse:
    """Löst Gemeinden auf: Name→BFS-Nummer, BFS-Nummer→Name, oder alle Gemeinden eines Kantons/Bezirks.

    <use_case>Vier Modi (genau einen Parameter angeben): `name` (Name →
    BFS-Nummer), `bfs_number` (BFS-Nummer → Gemeinde), `canton` (alle Gemeinden
    eines Kantons) oder `district` (alle Gemeinden eines Bezirks). Beantwortet
    z.B. «Welche Gemeinden liegen im Bezirk Uster und wie lauten ihre
    BFS-Nummern?».</use_case>
    <important_notes>`bfs_commune_number` ist der amtliche Join-Schlüssel zu
    BFS-Statistikdaten (swiss-statistics-mcp). `canton` akzeptiert Kürzel ('ZH')
    oder BFS-Nummer ('1') — die Kürzel→Schlüssel-Auflösung erfolgt serverseitig,
    weil der Pfad sonst still eine leere Liste liefert. Gemeindelisten sind
    vollständig (interne Pagination), nicht auf 10 Einträge gekürzt.</important_notes>
    """
    return await find_commune(params, ctx)


@mcp.tool(
    name="swisstopo_search_address",
    annotations=ToolAnnotations(
        title="Adressen/Orte per Volltext suchen",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def search_address_tool(params: SearchAddressInput) -> ToolResponse:
    """Volltextsuche über Schweizer Strassen und Ortschaften (OpenPLZ FullTextSearch).

    <use_case>Findet Strassen und Orte zu einem freien Suchbegriff und liefert je
    Treffer Gemeinde und BFS-Nummer, wenn vorhanden.</use_case>
    <important_notes>Quelle OpenPLZ (BFS/swisstopo OGD). Ergebnisse sind paginiert
    (max. 50/Abfrage); die Gesamttrefferzahl wird ausgewiesen. Für die exakte
    PLZ→Gemeinde-Auflösung ist swisstopo_lookup_postal_code präziser.</important_notes>
    """
    return await search_address(params)


# ---------------------------------------------------------------------------
# Resources & Prompts (audit ARCH-008)
#
# ARCH-008 *passes* on the documented-justification route — every tool takes
# parameters that make its result non-addressable by a static URI, and the
# READMEs say so. But the passing check named two gaps, and both are real:
#
# 1. The façade layer catalogue is deterministic, idempotent and already served
#    with `provenance="cached"`. It is the one thing here that behaves like a
#    document rather than a query, so it is exposed as a Resource *in addition
#    to* the tool. The tool still answers filtered questions; the resource is
#    for a client that wants the catalogue itself, addressably.
# 2. Two recurring workflows are prompt-shaped, and ARCH-007 showed that the
#    precedence rule does not reliably reach the model through tool descriptions
#    alone. A prompt is a place to state it where the model reads it as guidance.
# ---------------------------------------------------------------------------


@mcp.resource(
    "swisstopo://catalogue/layers",
    name="swisstopo_layer_catalogue",
    title="Verfügbare Layer der Geodaten-Fassade",
    description=(
        "Der vollständige Katalog der Layer, die swisstopo_query_geodata "
        "akzeptiert: die statischen Fassaden-Layer plus die geodienste.ch-Themen "
        "mit der Zahl der Kantone, die sie frei anbieten. Entspricht "
        "swisstopo_list_available_layers ohne Filter."
    ),
    mime_type="application/json",
)
async def layer_catalogue_resource() -> str:
    """Serve the façade catalogue as an addressable document.

    Deliberately the *unfiltered* catalogue: a resource has no parameters, and
    the filtered views are what the tool is for.

    An upstream failure raises rather than returning a document. The tool this
    wraps degrades gracefully — it returns an envelope with `is_error: true` and
    no results, which is right for a tool call. Serialising that same envelope's
    *results* into a resource would publish `count: 0` and an empty list as
    ordinary JSON, so a geodienste outage would be indistinguishable from a
    genuinely empty catalogue. A resource is a document; when there is no
    document, the honest answer is an error, not an empty one.
    """
    import json

    from swisstopo_mcp.geodata import ListLayersInput, list_available_layers

    result = await list_available_layers(ListLayersInput())
    if result.is_error:
        raise RuntimeError(result.summary)
    return json.dumps(
        {
            "source": result.source,
            "license": result.license,
            "provenance": result.provenance,
            "retrieved_at": result.retrieved_at,
            "count": result.count,
            "layers": result.results,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.prompt(
    name="swisstopo_feature_lookup",
    title="Kartenobjekte an einem Ort finden",
    description=(
        "Führt durch die Layer-Suche zur Feature-Abfrage und nennt dabei die "
        "Präzedenzregel: für Bauzone und Gemeinde gibt es direkte Tools."
    ),
)
def feature_lookup_prompt(ort: str, was: str) -> str:
    """The chain plus the precedence rule, stated where a model reads it as
    guidance rather than as one tool description among 24 (ARCH-007/ARCH-008)."""
    return f"""Finde heraus: {was} bei «{ort}».

Vorgehen:

1. Wenn nötig, `swisstopo_geocode` für die Koordinaten des Orts.
2. PRÄZEDENZ — nimm das direkte Tool, bevor du das generische nimmst:
   - Bauzone → `swisstopo_zoning_at` (nicht rechtsverbindlich; die verbindliche
     Nutzungsplanung liefert `swisstopo_query_geodata` mit
     `geodienste:nutzungsplanung:<KANTON>`)
   - Gemeinde/BFS-Nummer → `swisstopo_municipality_at`
   - ÖREB-Beschränkungen → `swisstopo_oereb_at` (ein Aufruf; `swisstopo_get_egrid`
     nur, wenn die Parzellen-ID selbst gebraucht wird)
3. Sonst `swisstopo_map_query`, eine `operation` pro Aufruf:
   `search_layers` für die Layer-ID, `layer_info` für die abfragbaren Felder,
   dann `features_at_point` (Punkt) oder `features_by_attribute` (Attribut).

Nenne bei jedem Resultat Quelle und Lizenz aus dem Envelope. Liefert ein Aufruf
`match_type: "none"`, folge dem `note`-Hinweis, statt die Frage als
unbeantwortbar zu melden."""


@mcp.prompt(
    name="swisstopo_geodata_download",
    title="Herunterladbare Geodatensätze finden",
    description="Führt von der STAC-Suche zu den Download-Links einer Collection.",
)
def geodata_download_prompt(thema: str) -> str:
    """The second documented workflow (README 'Tool workflows')."""
    return f"""Finde herunterladbare Geodaten zum Thema «{thema}».

Vorgehen:

1. `swisstopo_search_geodata` mit dem Thema als Suchbegriff.
2. Für den passenden Treffer `swisstopo_get_collection` mit der `collection_id`
   aus Schritt 1 — Collection-IDs sind vollqualifiziert (z.B.
   `ch.swisstopo.swissalti3d`), rate sie nicht.
3. Gib Download-Links, Aktualität und Lizenz an.

Für kantonale Datensätze statt Bundesdaten zeigt
`swisstopo_list_available_layers`, welche Themen geodienste.ch je Kanton frei
anbietet."""


def _session_idle_timeout() -> float | None:
    """Der Idle-Timeout fuer Streamable-HTTP-Sessions (Audit SEC-009).

    Jeder Client, der ohne `DELETE /mcp` verschwindet — ein Absturz, ein
    zugeklapptes Notebook, ein getoeteter Container — hinterlaesst sonst eine
    Session fuer die Lebensdauer des Pods. Vertraulich ist daran nichts (alle
    20 Tools sind zustandslose Lesezugriffe auf oeffentliche Daten), aber
    unbegrenztes Wachstum bleibt unbegrenzt.

    `SWISSTOPO_SESSION_IDLE_TIMEOUT=0` gibt weiterhin das unbegrenzte
    Verhalten zurueck: `None` heisst am SDK «nie ablaufen lassen».

    Hier stand bis zuletzt ein Nachbau des Session-Managers, der ihn nach dem
    Bau der App an zwei privaten Stellen einwechselte —
    `StreamableHTTPASGIApp.session_manager` und die App-Lifespan. Begruendet
    war das mit «es gibt dafuer keine Einstellung». Die gibt es:
    `streamable_http_app(session_idle_timeout=...)` reicht den Wert an genau
    den Manager durch, der die Anfragen bedient (gemessen mit mcp 2.2.0: 900.0
    hinein, 900.0 am bedienenden Manager, und `None` bleibt `None`). Der
    Nachbau liess ausserdem `max_sessions`, `json_response` und
    `max_request_body_size` fallen und traf sie nur deshalb richtig, weil die
    Konstruktor-Vorgaben zufaellig dieselben sind — die Sorte Uebereinstimmung,
    die ein SDK-Update still aufloest.
    """
    timeout = settings.session_idle_timeout
    return timeout if timeout > 0 else None


# Die Header, nach denen Spec 2026-07-28 eine Streamable-HTTP-Anfrage routet —
# in der Schreibweise des SDK (`mcp.shared.inbound`). Ein Browser darf einen
# nicht safelisteten Header gar nicht erst senden, wenn der Server ihn nicht in
# `Access-Control-Allow-Headers` nennt: ohne sie stirbt jede Cross-Origin-
# Anfrage am Preflight, vor dem ersten MCP-Byte. stdio- und Python-Clients
# kennen keinen Preflight und merken davon nichts — deshalb fiel es nicht auf.
#
# `Mcp-Param-*` fehlt bewusst: CORS kennt keinen Praefix-Wildcard, und kein
# Tool-Schema dieses Servers traegt eine `x-mcp-header`-Annotation.
CORS_ROUTING_HEADERS = ["Mcp-Method", "Mcp-Name", "Mcp-Protocol-Version"]


# `DELETE` beendet auf streamable-http eine Session ausdruecklich. Es fehlte
# hier, und der Preflight wies die Methode mit 400 ab — ein Browser-Client
# konnte Sessions oeffnen, aber nie schliessen; sie liefen erst am Timeout aus.
# Das SDK bedient sie sehr wohl: `_handle_delete_request` in
# `mcp.server.streamable_http`, und dessen eigene 405-Antwort wirbt mit
# `Allow: GET, POST, DELETE`. Die Freigabeliste war schmaler als der Server.
#
# `OPTIONS` bleibt gelistet, obwohl Starlette den Preflight selbst beantwortet:
# so nennt die Liste vollstaendig, was am Endpunkt zulaessig ist.
CORS_ALLOW_METHODS = ["GET", "POST", "DELETE", "OPTIONS"]


def build_http_app(allowed_origins: list[str] | None = None):
    """Build the Streamable-HTTP ASGI app with CORS configured (SDK-004).

    `expose_headers=["Mcp-Session-Id"]` is required so browser-based MCP
    clients can read the session id and send it on follow-up requests.
    Origins must be passed explicitly (no wildcard) — by default none are
    allowed, which is the safe choice when credentials are involved.

    A `/healthz` route is added for container/orchestrator liveness probes.

    The app's lifespan is wrapped so the process holds one reference to the
    shared client and tracing for as long as it is serving. Without it those
    resources would be owned by whichever MCP session happened to open first,
    and released when it disconnected (SDK-001).
    """
    from starlette.middleware.cors import CORSMiddleware
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def _healthz(_request):
        return JSONResponse({"status": "ok"})

    # mcp 2.x: transport_security is a per-app kwarg, not a constructor arg.
    app = mcp.streamable_http_app(
        transport_security=_transport_security(),
        host=settings.http_host,
        session_idle_timeout=_session_idle_timeout(),
    )

    sdk_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _process_lifespan(scoped_app):
        async with server_resources():
            async with sdk_lifespan(scoped_app):
                yield

    app.router.lifespan_context = _process_lifespan
    app.router.routes.append(Route("/healthz", _healthz, methods=["GET"]))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins or [],
        allow_methods=CORS_ALLOW_METHODS,
        allow_headers=["Content-Type", "Authorization", *CORS_ROUTING_HEADERS, "Mcp-Session-Id"],
        expose_headers=["Mcp-Session-Id"],
    )
    return app


if __name__ == "__main__":
    import sys

    # The CLI flag still wins so existing invocations keep working; the
    # setting is the deployment path (ARCH-004).
    use_http = "--http" in sys.argv or settings.transport == "streamable-http"
    if use_http:
        import uvicorn

        # An explicit --port overrides the configured default.
        port_idx = sys.argv.index("--port") + 1 if "--port" in sys.argv else None
        port = int(sys.argv[port_idx]) if port_idx else settings.http_port
        uvicorn.run(
            build_http_app(settings.origins_list),
            host=settings.http_host,
            port=port,
        )
    else:
        mcp.run()
