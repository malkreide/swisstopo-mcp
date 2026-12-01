# Network Egress Policy

`swisstopo-mcp` only ever talks to a small, fixed set of Swiss federal and
cantonal geodata hosts. This is enforced at the code layer by an explicit
allow-list (audit check **SEC-021**) and complements the SSRF hardening from
**SEC-004 / SEC-005** (HTTPS-only upstreams, `follow_redirects=False`).

## Allowed hosts

| Host | Purpose | Tools |
|---|---|---|
| `api3.geo.admin.ch` | REST (SearchServer/MapServer), Geocoding, Height | swisstopo_map_query (all five operations), swisstopo_zoning_at, swisstopo_municipality_at, swisstopo_geocode, swisstopo_reverse_geocode, swisstopo_get_height, swisstopo_elevation_profile |
| `geodesy.geo.admin.ch` | REFRAME — official LV95<->WGS84 coordinate transformation | swisstopo_convert_coordinates |
| `data.geo.admin.ch` | STAC catalog | swisstopo_search_geodata, swisstopo_get_collection |
| `wmts.geo.admin.ch` | WMTS tiles | (map references) |
| `map.geo.admin.ch` | Shareable map viewer URLs | swisstopo_map_url |
| `maps.zh.ch` | OEREB cadastre — canton ZH (`/oereb/v2`, replaced `oereb.geo.zh.ch` after that name stopped resolving) | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `www.oereb2.apps.be.ch` | OEREB cadastre — canton BE | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `svc.geo.lu.ch` | OEREB cadastre — canton LU (XML only) | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `prozessor-oereb.ur.ch` | OEREB cadastre — canton UR | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `map.geo.sz.ch` | OEREB cadastre — canton SZ | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `www.gis-daten.ch` | OEREB cadastre — cantons OW and NW | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `map.geo.gl.ch` | OEREB cadastre — canton GL | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.zg.ch` | OEREB cadastre — canton ZG | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `maps.fr.ch` | OEREB cadastre — canton FR | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `geo.so.ch` | OEREB cadastre — canton SO (XML only) | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `api.oereb.bs.ch` | OEREB cadastre — canton BS | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.geo.bl.ch` | OEREB cadastre — canton BL | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.geo.sh.ch` | OEREB cadastre — canton SH (XML only) | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.ar.ch` | OEREB cadastre — canton AR | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.ai.ch` | OEREB cadastre — canton AI | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.geo.sg.ch` | OEREB cadastre — canton SG | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `oereb.geo.gr.ch` | OEREB cadastre — canton GR | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `api.geo.ag.ch` | OEREB cadastre — canton AG | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `map.geo.tg.ch` | OEREB cadastre — canton TG | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `crdpp.geo.ti.ch` | OEREB cadastre — canton TI | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `www.rdppf.vd.ch` | OEREB cadastre — canton VD | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `rdppf.apps.vs.ch` | OEREB cadastre — canton VS | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `sitn.ne.ch` | OEREB cadastre — canton NE (extract as PDF link only) | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `rdppf.app.ge.ch` | OEREB cadastre — canton GE | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `geo.jura.ch` | OEREB cadastre — canton JU | swisstopo_get_egrid, swisstopo_get_oereb_extract |
| `geodienste.ch` | Interkantonale Basisgeodaten (services catalogue + WMS/WFS/OGC API Features) | swisstopo_list_available_layers, swisstopo_query_geodata |
| `overpass.osm.ch` | OpenStreetMap Overpass API (Swiss instance) — POI queries (ODbL) | swisstopo_query_osm_features |
| `openplzapi.org` | OpenPLZ API — administrative address level (BFS + swisstopo OGD) | swisstopo_lookup_postal_code, swisstopo_find_commune, swisstopo_search_address |

## Enforcement

- **Code layer:** `ALLOWED_HOSTS` is a `frozenset` in
  [`src/swisstopo_mcp/api_client.py`](../src/swisstopo_mcp/api_client.py). It is
  **not** loaded from an environment variable, so it cannot be silently widened
  at runtime. `assert_host_allowed(url)` is called before every outbound request
  in `geo_admin_request`, `stac_request`, `request_with_retry`, and the OEREB
  handlers; a non-allowed host raises `PermissionError`. The shared
  `request_with_retry` wrapper checks the host once before the first attempt.
- **Redirects:** the shared `httpx.AsyncClient` uses `follow_redirects=False`,
  so an upstream cannot redirect a request to an off-list host.
- **Network layer (deployment):** a Kubernetes `NetworkPolicy` **is** shipped, in
  [`deploy/kubernetes.yaml`](../deploy/kubernetes.yaml). Be precise about what it
  does: it blocks egress to private CIDR ranges and permits DNS plus TCP/443.
  Not port 80 — an earlier version of this sentence said 80/443 and was wrong.
  It is a **CIDR and port restriction, not a per-host allow-list** — a
  NetworkPolicy cannot match on hostname, so it cannot mirror the table above.

  Closing that gap needs an egress proxy. The **ACL is now shipped** —
  [`deploy/smokescreen-acl.yaml`](../deploy/smokescreen-acl.yaml), generated from
  `ALLOWED_HOSTS` by `scripts/render_egress_acl.py` and checked in CI, so the
  network layer cannot drift from the code layer. CI checks two things, and it
  needs both: that the committed file matches the renderer (staleness), and that
  it *parses* with every host of `ALLOWED_HOSTS` under `allowed_domains`
  (`tests/test_egress_allowlist.py::TestGeneratedProxyAcl`). The byte-comparison
  alone was blind to a renderer bug that produced a valid-looking file enforcing
  nothing — audit `2026-07-27T162602-Z`, SEC-021.

  The **deployment manifest is shipped too**:
  [`deploy/egress-proxy.yaml`](../deploy/egress-proxy.yaml) adds the Smokescreen
  sidecar, points the server at it via `HTTPS_PROXY`, and replaces the permissive
  NetworkPolicy with one that permits DNS plus proxied HTTPS only. Applying it is
  a deliberate operator step — see the apply order in that file's header — because
  it changes how every request leaves the pod.

  Until it is applied, the code-layer list remains the only per-host control, and
  it protects the process, not a compromised image.

- **DNS pinning (SEC-005):** **on by default since 0.4.0.** The client connects
  to the address the SSRF guard vetted, keeping SNI and the Host header on the
  hostname so certificate validation is unaffected — verified against
  `api3.geo.admin.ch` and `geodesy.geo.admin.ch`, where the same connection
  *without* SNI fails with `IP address mismatch`.

  Set `SWISSTOPO_PIN_DNS=0` to turn it off. Two behaviours make the default
  safe, and both are enforced in code rather than left to the operator:

  - It is automatically inert behind a forward proxy, since the proxy resolves
    the name itself. Pinning and the egress proxy above are therefore mutually
    exclusive *by construction*, not by convention — you do not have to choose,
    and a cluster deployment behind the proxy is unaffected by this default.
  - When a hostname resolves to several addresses the transport tries them in
    order, falling through on a connect-phase failure. Before 0.4.0 only the
    first was used, so an AAAA-first answer in an IPv4-only network failed the
    request outright — a case unpinned `httpx` handles by itself. Pinning must
    not be the reason a working host becomes unreachable.

  A name that does not resolve falls through to the unpinned path, where the
  connection attempt fails with httpx's own message rather than a misleading
  one from the guard.

## Update procedure

Adding a new allowed host (e.g. a new cantonal OEREB endpoint) requires:

1. Add the canton endpoint to `OEREB_ENDPOINTS` in
   [`src/swisstopo_mcp/oereb.py`](../src/swisstopo_mcp/oereb.py) (for OEREB hosts).
2. Add the hostname to `ALLOWED_HOSTS` in `api_client.py`.
3. Add a row to the table above.
4. Add/extend the network-layer egress rule (applies to every deployment).
5. Open a PR with a justification and a CHANGELOG entry.
