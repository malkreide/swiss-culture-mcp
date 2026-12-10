"""
swiss-culture-mcp: MCP-Server für Schweizer Kulturdaten des Bundesamts für Kultur (BAK)

Datenquellen:
  - geo.admin.ch REST API: ISOS (Bundesinventar schützenswerte Ortsbilder)
  - news.admin.ch RSS: BAK Medienmitteilungen und Kulturpreise
  - opendata.swiss CKAN API: BAK Open-Data-Datensätze
  - lebendige-traditionen.ch: Immaterielle Kulturgüter (JSON der Website)

Kein API-Schlüssel erforderlich. Alle Quellen sind öffentlich zugänglich.
"""

import asyncio
import difflib
import json
import os

import defusedxml.ElementTree as ET  # noqa: N817  (conventional alias)
import httpx
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
from .constants import (
    BAK_ORG,
    BAK_ORG_NR,
    BAK_WEBSITE,
    CKAN_BASE,
    GEO_ADMIN_BASE,
    GISOS_BASE,
    ISOS_LAYER,
    KANTONE,
    NSB_ID,
    PROJECT_URL,
    RSS_BASE,
    SIEDLUNGSKATEGORIEN,
)
from .http_client import (
    _assert_host_allowed,
    _get,
    _get_http_client,
    _get_text,
    _handle_error,
    logger,
)
from .models import (
    IsosDetailInput,
    IsosKantonInput,
    IsosKategorieInput,
    IsosSearchInput,
    KulturpreiseInput,
    NewsInput,
    OpendataInput,
    TraditionDetailInput,
    TraditionListInput,
)
from .traditionen import (
    LISTE_SLUG,
    TraditionenLeseError,
    parse_liste,
)
from .traditionen import api_url as traditionen_api_url
from .traditionen import buchstabe as tradition_buchstabe
from .traditionen import parse_detail as parse_tradition_detail
from .traditionen import seiten_url as traditionen_seiten_url

__all__ = [
    # Re-exports für Backwards-Kompatibilität und Test-Suite
    "KANTONE",
    "SIEDLUNGSKATEGORIEN",
    "IsosDetailInput",
    "IsosKantonInput",
    "IsosKategorieInput",
    "IsosSearchInput",
    "KulturpreiseInput",
    "NewsInput",
    "OpendataInput",
    "TraditionDetailInput",
    "TraditionListInput",
    "_assert_host_allowed",
    "_format_isos_entry",
    "_get",
    "_get_http_client",
    "_get_text",
    "_handle_error",
    "_parse_rss_items",
    "bak_get_isos_detail",
    "bak_get_kulturpreise",
    "bak_get_news",
    "bak_get_opendata",
    "bak_get_tradition_detail",
    "bak_isos_by_kanton",
    "bak_isos_by_kategorie",
    "bak_isos_statistics",
    "bak_list_traditions",
    "bak_search_isos",
    "build_http_app",
    "build_transport_security",
    "configured_origins",
    "main",
    "CORS_ALLOW_HEADERS",
    "SDK_HTTP_TRANSPORT",
    "mcp",
]

# ---------------------------------------------------------------------------
# Server-Initialisierung
# ---------------------------------------------------------------------------

# SEP-2549, Spec 2026-07-28: die auflistenden Methoden tragen `ttlMs` und
# `cacheScope`. Das SDK setzt beides auf «sofort veraltet, nie geteilt» — ein
# Server ohne `cache_hints` verhaelt sich also nicht neutral, sondern laesst
# jeden Client bei jeder Verbindung neu auflisten, fuer Verzeichnisse, die beim
# Import feststehen und sich zur Laufzeit des Prozesses nicht aendern koennen.
#
# `public` folgt aus der Sache, nicht aus Bequemlichkeit: die 10 Tools werden
# per Dekorator beim Import registriert, es gibt keine Filterung nach Aufrufer.
# Sobald eine Liste vom Aufrufer abhaengt, muss der Scope im selben Commit auf
# `private` wechseln.
#
# `resources/read` und `prompts/get` stehen bewusst nicht dabei: das waere eine
# Zusicherung ueber den INHALT statt ueber das Verzeichnis.
LIST_CACHE_TTL_MS = 300_000

# Annotiert, nicht inferiert: `MCPServer` nimmt
# `Mapping[CacheableMethod, CacheHint]`, und ein Dict-Literal ohne Annotation
# inferiert mypy als `str`. Zur Laufzeit stimmt beides — ein `mypy src/`-Gate
# meldet den Unterschied, die Tests nicht.
CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    "tools/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "resources/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "resources/templates/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    # `prompts/list` ist hier permanent leer — dieser Server registriert keinen
    # Prompt. Am Draht gemessen antwortete es dennoch `ttlMs=0`,
    # `cacheScope=private`: jeder Client fragt bei jeder Verbindung eine Liste
    # neu ab, die garantiert leer zurueckkommt. Das ist dieselbe Verschwendung,
    # gegen die der Absatz oben argumentiert, und faellt unter dieselbe Regel
    # («die auflistenden Methoden»). Kommt je ein Prompt hinzu, gilt weiterhin
    # dasselbe wie fuer die Werkzeuge: solange die Liste nicht vom Aufrufer
    # abhaengt, bleibt `public` richtig.
    "prompts/list": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
    "server/discover": CacheHint(ttl_ms=LIST_CACHE_TTL_MS, scope="public"),
}

# Spec `2026-07-28` fuehrt `serverInfo` in `_meta` JEDER Antwort mit, nicht nur
# in der einen `initialize`-Antwort der Handshake-Aera. Was hier fehlt, fehlt
# also nicht einmal, sondern bei jedem Aufruf.
#
# Am Draht gemessen, bevor das hier stand — `tools/list`, `resources/list`,
# `server/discover` und `tools/call` gaben alle dasselbe aus:
#
#     "_meta": {"io.modelcontextprotocol/serverInfo":
#               {"name": "swiss_culture_mcp", "version": ""}}
#
# Der leere String ist kein SDK-Default, den man erben muesste: `MCPServer`
# nimmt `version=""` nur an, weil niemand etwas uebergab. Der `User-Agent`
# gegenueber den Upstreams trug die Nummer die ganze Zeit korrekt — dieselbe
# `__version__` aus den Paket-Metadaten. Nur die MCP-Seite blieb blank.
#
# `__version__` und nicht ein Literal: `scripts/check_version_sync.py` weist
# jede von Hand gepflegte Versionsnummer in `src/` zurueck, und genau diese
# Drift hat im Portfolio schon falsche User-Agents erzeugt.
#
# Der NAME traegt seit dem 20.9.2026 den Bindestrich. Der Unterstrich oben ist
# der gemessene Altstand und bleibt als Zitat stehen; er beschreibt, was am
# Draht stand, nicht was dort stehen soll. Überall sonst heisst dieser Server
# `swiss-culture-mcp` — Distribution, Konsolenskript, `server.json`, Repo — und
# eine Identitaet, die sich je nach Blickwinkel anders schreibt, ist keine.
# `test_der_servername_ist_ueberall_derselbe` haelt die Schreibweisen zusammen.
#
# Der Logger heisst weiter `swiss_culture_mcp`: Das ist ein Python-Logger-Name
# und keine Server-Identitaet; ihn mitzuziehen wuerde jede Logkonfiguration
# beim Betreiber brechen, ohne irgendetwas anzugleichen.
mcp = MCPServer(
    "swiss-culture-mcp",
    title="Swiss Culture (BAK)",
    version=__version__,
    website_url=PROJECT_URL,
    description=(
        "Schweizer Kulturdaten des Bundesamts fuer Kultur (BAK): ISOS, "
        "Kulturpreise, Medienmitteilungen, Open Data, lebendige Traditionen."
    ),
    cache_hints=CACHE_HINTS,
    instructions=(
        "MCP-Server für Schweizer Kulturdaten des Bundesamts für Kultur (BAK). "
        "Enthält Tools für ISOS (Bundesinventar schützenswerte Ortsbilder), "
        "BAK Medienmitteilungen, Kulturpreise, Open-Data-Datensätze und "
        "Lebendige Traditionen. Alle Daten sind öffentlich und kein API-Schlüssel nötig."
    ),
)


# ---------------------------------------------------------------------------
# Modul-lokale Helfer (eng an die Tools gebunden)
# ---------------------------------------------------------------------------


def _format_isos_entry(attrs: dict, feature_id: str = "") -> dict:
    """Formatiert ein ISOS-Objekt einheitlich."""
    nummer = attrs.get("nummer", "–")
    return {
        "feature_id": feature_id or attrs.get("id", ""),
        "isos_nummer": nummer,
        "name": attrs.get("name", "–"),
        "kantone": attrs.get("kantone", []),
        "siedlungskategorie": attrs.get("siedlungskategorie", "–"),
        "teil_name": attrs.get("teil_name"),
        "teil_nummer": attrs.get("teil_nummer"),
        "gisos_url": attrs.get("url") or (f"{GISOS_BASE}/{nummer}" if nummer != "–" else ""),
        "isos_url": "https://www.isos.ch",
    }


def _dedup_objekte(results: list[dict]) -> list[dict]:
    """Ein ISOS-Objekt je ISOS-Nummer, nicht je Feature.

    Der `find`-Endpunkt liefert je Ortsbild mehrere Features — in ZH genau
    eines je Objekt, in GR bis zu 51. Wer nach `id` dedupliziert, zaehlt
    deshalb Features und nennt sie Objekte: `bak_isos_by_kanton` meldete fuer
    GR 507 statt der 105, die der VISOS-Anhang festsetzt. Fuer ZH (73) fielen
    beide Zaehlweisen zusammen, weshalb es lange niemandem auffiel.

    Massgebend ist die `nummer` — die Objektnummer des Bundesinventars.
    `id` bleibt als Rueckfall, falls ein Datensatz keine Nummer traegt; sonst
    fielen solche Eintraege zu einem einzigen zusammen.
    """
    seen: set[str] = set()
    unique: list[dict] = []
    for r in results:
        nummer = (r.get("attributes") or {}).get("nummer")
        schluessel = (
            f"nummer:{nummer}"
            if nummer is not None
            else f"id:{r.get('id') or r.get('featureId', '')}"
        )
        if schluessel not in seen:
            seen.add(schluessel)
            unique.append(r)
    return unique


def _parse_rss_items(xml_text: str, max_items: int = 20) -> list[dict]:
    """Parst BAK RSS-Feed und gibt strukturierte Items zurück."""
    root = ET.fromstring(xml_text)
    items = []
    for item in root.findall(".//item")[:max_items]:
        items.append(
            {
                "id": item.attrib.get(NSB_ID, ""),
                "title": item.findtext("title") or "",
                "description": item.findtext("description") or "",
                "link": item.findtext("link") or "",
                "pubDate": item.findtext("pubDate") or "",
                "author": item.findtext("author") or "BAK",
            }
        )
    return items


# ---------------------------------------------------------------------------
# Tool 1: ISOS Suche nach Ortsname
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_search_isos",
    annotations={
        "title": "ISOS: Ortsbilder nach Name suchen",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_search_isos(params: IsosSearchInput) -> str:
    """Sucht ISOS-Ortsbilder (Bundesinventar der schützenswerten Ortsbilder der Schweiz) nach Ortsname.

    Das ISOS ist das nationale Inventar bedeutender Ortsbilder der Schweiz. Es umfasst
    Städte, Kleinstädte, Dörfer und Weiler von nationaler Bedeutung. Die Daten
    stammen vom Bundesamt für Kultur (BAK) und werden via geo.admin.ch bereitgestellt.

    Args:
        params (IsosSearchInput): Suchparameter mit:
            - query (str): Ortsname oder Teilname
            - limit (int): Maximale Anzahl Resultate (Standard: 20)

    Returns:
        str: JSON mit Liste der gefundenen ISOS-Objekte, je mit:
            - feature_id: ID für bak_get_isos_detail
            - isos_nummer: ISOS-Inventarnummer
            - name: Ortsname
            - kantone: Liste der Kantonskürzel
            - siedlungskategorie: Stadt/Dorf/etc.
            - gisos_url: Link zur GISOS-Detailseite des BAK
    """
    try:
        data = await _get(
            f"{GEO_ADMIN_BASE}/find",
            params={
                "layer": ISOS_LAYER,
                "searchText": params.query,
                "searchField": "name",
                "lang": "de",
                "returnGeometry": "false",
            },
        )
        results = data.get("results", [])
        unique = _dedup_objekte(results)

        unique = unique[: params.limit]
        formatted = [_format_isos_entry(r.get("attributes", {}), r.get("id", "")) for r in unique]

        return json.dumps(
            {
                "query": params.query,
                "count": len(formatted),
                "total_before_dedup": len(results),
                "results": formatted,
                "hint": "Verwende 'feature_id' mit bak_get_isos_detail für vollständige Details.",
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 2: ISOS nach Kanton
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_isos_by_kanton",
    annotations={
        "title": "ISOS: Ortsbilder eines Kantons",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_isos_by_kanton(params: IsosKantonInput) -> str:
    """Listet alle ISOS-Ortsbilder eines Schweizer Kantons auf.

    Gibt alle im Bundesinventar erfassten schützenswerten Ortsbilder
    des angegebenen Kantons zurück. Kantonskürzel-Format: ZH, BE, GR etc.

    Args:
        params (IsosKantonInput): Parameter mit:
            - kanton (str): Kantonskürzel (z.B. 'ZH', 'GR', 'VS')
            - limit (int): Maximale Anzahl (Standard: 50, max. 500)

    Returns:
        str: JSON mit ISOS-Objekten des Kantons, sortiert nach Name, mit:
            - kanton_name: Vollständiger Kantonsname
            - count: Anzahl zurückgegebener Objekte (durch `limit` begrenzt)
            - total_in_kanton: Ortsbilder des Kantons im Bundesinventar,
              gezählt nach ISOS-Nummer. Nicht nach Features: Die Quelle
              liefert je Ortsbild mehrere, in GR bis zu 51.
            - results: Liste mit feature_id, isos_nummer, name, siedlungskategorie
    """
    try:
        data = await _get(
            f"{GEO_ADMIN_BASE}/find",
            params={
                "layer": ISOS_LAYER,
                "searchText": params.kanton,
                "searchField": "kantone",
                "lang": "de",
                "returnGeometry": "false",
            },
        )
        results = data.get("results", [])
        unique = _dedup_objekte(results)

        unique_sorted = sorted(unique, key=lambda r: r.get("attributes", {}).get("name", ""))[
            : params.limit
        ]

        formatted = [
            _format_isos_entry(r.get("attributes", {}), r.get("id", "")) for r in unique_sorted
        ]

        return json.dumps(
            {
                "kanton": params.kanton,
                "kanton_name": KANTONE.get(params.kanton, params.kanton),
                "count": len(formatted),
                "total_in_kanton": len(unique),
                "results": formatted,
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 3: ISOS Detailabfrage
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_get_isos_detail",
    annotations={
        "title": "ISOS: Objekt-Detail abrufen",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_get_isos_detail(params: IsosDetailInput) -> str:
    """Ruft vollständige Details eines ISOS-Ortsbildes anhand der Feature-ID ab.

    Die Feature-ID erhält man aus den Resultaten von bak_search_isos oder
    bak_isos_by_kanton. Liefert alle verfügbaren Attribute des Objekts inkl.
    direktem Link zur GISOS-Dokumentationsseite des BAK.

    Args:
        params (IsosDetailInput): Parameter mit:
            - feature_id (str): geo.admin.ch Feature-ID

    Returns:
        str: JSON mit vollständigen Objekt-Attributen:
            - feature_id, isos_nummer, name, kantone, siedlungskategorie
            - teil_name, teil_nummer (falls vorhanden)
            - gisos_url: Link zur detaillierten BAK-Dokumentation
            - koordinaten: Lage im Schweizer Koordinatensystem (LV03)
    """
    try:
        data = await _get(
            f"{GEO_ADMIN_BASE}/{ISOS_LAYER}/{params.feature_id}",
            params={"lang": "de"},
        )
        feature = data.get("feature", {})
        attrs = feature.get("attributes", {})
        geom = feature.get("geometry", {})

        entry = _format_isos_entry(attrs, feature.get("id", params.feature_id))
        entry["koordinaten_lv03"] = {
            "x": geom.get("x"),
            "y": geom.get("y"),
            "beschreibung": "Schweizer Koordinatensystem LV03 (EPSG:21781)",
        }

        return json.dumps(entry, ensure_ascii=False, indent=2)
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 4: ISOS nach Siedlungskategorie
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_isos_by_kategorie",
    annotations={
        "title": "ISOS: Ortsbilder nach Siedlungskategorie",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_isos_by_kategorie(params: IsosKategorieInput) -> str:
    """Filtert ISOS-Ortsbilder nach Siedlungskategorie (optional kombiniert mit Kanton).

    Ermöglicht die Suche nach spezifischen Siedlungstypen im ISOS-Inventar.
    Kategorien: 'Stadt', 'Kleinstadt/Flecken', 'Dorf', 'Weiler/Einzelsiedlung', 'Spezialfall'.
    Optional kann die Suche auf einen Kanton eingeschränkt werden.

    Args:
        params (IsosKategorieInput): Parameter mit:
            - kategorie (str): Siedlungskategorie
            - kanton (str, optional): Kantonskürzel zur Einschränkung
            - limit (int): Max. Resultate (Standard: 50)

    Returns:
        str: JSON mit gefilterten ISOS-Objekten.
    """
    try:
        # Suche über Siedlungskategorie-Feld
        data = await _get(
            f"{GEO_ADMIN_BASE}/find",
            params={
                "layer": ISOS_LAYER,
                "searchText": params.kategorie,
                "searchField": "siedlungskategorie",
                "lang": "de",
                "returnGeometry": "false",
            },
        )
        results = data.get("results", [])

        unique = _dedup_objekte(results)

        # Optional: Kanton-Filter
        if params.kanton:
            kanton_upper = params.kanton.upper()
            unique = [
                r for r in unique if kanton_upper in (r.get("attributes", {}).get("kantone") or [])
            ]

        unique = unique[: params.limit]
        formatted = [_format_isos_entry(r.get("attributes", {}), r.get("id", "")) for r in unique]

        return json.dumps(
            {
                "kategorie": params.kategorie,
                "kanton_filter": params.kanton,
                "count": len(formatted),
                "results": formatted,
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 5: ISOS Statistiken
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_isos_statistics",
    annotations={
        "title": "ISOS: Inventar-Statistiken",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_isos_statistics() -> str:
    """Gibt Übersichtsstatistiken zum ISOS-Bundesinventar zurück.

    Zeigt Anzahl ISOS-Objekte pro Kanton sowie Informationen über das Inventar.
    Nützlich für einen schnellen Überblick über den Umfang des Bundesinventars
    der schützenswerten Ortsbilder der Schweiz.

    Returns:
        str: JSON mit:
            - total: Geschätzte Gesamtzahl ISOS-Objekte
            - per_kanton: Objekte pro Kanton (aus repräsentativer Stichprobe)
            - kategorien: Überblick über Siedlungskategorien
            - quellen: Informationen zu Datenquellen und weiterführenden Links
    """
    sample_kantone = ["ZH", "BE", "GR", "VS", "VD", "AG", "SO"]

    async def _count_kanton(kanton: str) -> tuple[str, dict]:
        try:
            data = await _get(
                f"{GEO_ADMIN_BASE}/find",
                params={
                    "layer": ISOS_LAYER,
                    "searchText": kanton,
                    "searchField": "kantone",
                    "lang": "de",
                    "returnGeometry": "false",
                },
            )
            results = data.get("results", [])
            return kanton, {
                "kanton_name": KANTONE[kanton],
                "objekte": len(_dedup_objekte(results)),
            }
        except Exception:
            return kanton, {"kanton_name": KANTONE[kanton], "objekte": None}

    try:
        results = await asyncio.gather(*[_count_kanton(k) for k in sample_kantone])
        per_kanton = dict(results)

        return json.dumps(
            {
                "inventar": "ISOS – Bundesinventar der schützenswerten Ortsbilder der Schweiz",
                "betreiber": "Bundesamt für Kultur (BAK)",
                "letzte_aktualisierung": "ISOS wird laufend revidiert (ISOS II ab 2016)",
                "methodologie": "ISOS I (Original) und ISOS II (GIS-Update ab 2016) koexistieren",
                "siedlungskategorien": SIEDLUNGSKATEGORIEN,
                "sample_per_kanton": per_kanton,
                "hinweis": "Stichprobe ausgewählter Kantone. Vollständige Kantone via bak_isos_by_kanton.",
                "links": {
                    "isos_website": "https://www.isos.ch",
                    "gisos_portal": "https://www.gisos.bak.admin.ch",
                    "bak_website": BAK_WEBSITE,
                    "opendata_swiss": f"https://opendata.swiss/de/organization/{BAK_ORG}",
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 6: BAK Medienmitteilungen
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_get_news",
    annotations={
        "title": "BAK: Medienmitteilungen und Aktuelles",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def bak_get_news(params: NewsInput) -> str:
    """Ruft aktuelle Medienmitteilungen des Bundesamts für Kultur (BAK) ab.

    Datenquelle ist der offizielle RSS-Feed des News Service Bund (NSB).
    Enthält Meldungen zu Kulturpreisen, Kulturpolitik, Bundesinventaren,
    Filmförderung, Kulturgütertransfer und weiteren BAK-Themen.

    Args:
        params (NewsInput): Parameter mit:
            - limit (int): Anzahl Meldungen (Standard: 10, max. 50)
            - keyword (str, optional): Stichwort zur Filterung (z.B. 'Filmpreis')

    Returns:
        str: JSON mit Medienmitteilungen, je mit:
            - title: Titel der Meldung
            - description: Kurzbeschreibung
            - pubDate: Datum der Meldung
            - link: URL zur vollständigen Meldung
    """
    try:
        xml_text = await _get_text(
            RSS_BASE,
            params={
                "lang": "de",
                "org-nr": BAK_ORG_NR,
            },
        )
        items = _parse_rss_items(xml_text, max_items=params.limit * 3)

        # Keyword-Filter
        if params.keyword:
            keyword_lower = params.keyword.lower()
            items = [
                i
                for i in items
                if keyword_lower in i["title"].lower() or keyword_lower in i["description"].lower()
            ]

        items = items[: params.limit]

        return json.dumps(
            {
                "quelle": "News Service Bund / Bundesamt für Kultur",
                "count": len(items),
                "keyword_filter": params.keyword,
                "items": items,
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 7: Schweizer Kulturpreise
# ---------------------------------------------------------------------------


# Statische Preisübersicht (stabile Referenzdaten)
_PREISUEBERSICHT_STATIC: list[dict] = [
    {
        "name": "Schweizer Filmpreis (Quartz)",
        "sparte": "Film",
        "beschreibung": "Jährlicher Schweizer Filmpreis des BAK für Langfilm, Dokumentarfilm, Kurzfilm, Drehbuch u.a.",
        "url": "https://www.schweizerkulturpreise.ch/de/filmpreis",
        "rhythmus": "jährlich",
    },
    {
        "name": "Schweizer Grand Prix Literatur",
        "sparte": "Literatur",
        "beschreibung": "Höchste Literaturauszeichnung der Schweiz, vergeben vom BAK.",
        "url": "https://www.schweizerkulturpreise.ch/de/literaturpreise",
        "rhythmus": "jährlich",
    },
    {
        "name": "Schweizer Grand Prix Design",
        "sparte": "Design",
        "beschreibung": "Ausgezeichnet werden herausragende Designleistungen auf Empfehlung der Eidg. Designkommission.",
        "url": "https://www.schweizerkulturpreise.ch/de/design",
        "rhythmus": "jährlich",
    },
    {
        "name": "Schweizer Grand Prix Musik",
        "sparte": "Musik",
        "beschreibung": "Höchste Schweizer Auszeichnung für Musiker:innen.",
        "url": "https://www.schweizerkulturpreise.ch/de/musikpreise",
        "rhythmus": "jährlich",
    },
    {
        "name": "Schweizer Grand Prix Theater / Hans-Reinhart-Ring",
        "sparte": "Theater",
        "beschreibung": "Höchste Auszeichnung für Theaterschaffende der Schweiz.",
        "url": "https://www.schweizerkulturpreise.ch/de/theaterpreise",
        "rhythmus": "jährlich",
    },
    {
        "name": "Prix Meret Oppenheim",
        "sparte": "Architektur/Kunst/Kuratieren",
        "beschreibung": "Ausgezeichnet werden Persönlichkeiten aus Architektur, bildender Kunst und Kuratieren.",
        "url": "https://www.schweizerkulturpreise.ch/de/prix-meret-oppenheim",
        "rhythmus": "jährlich",
    },
    {
        "name": "Schweizer Tanzpreis",
        "sparte": "Tanz",
        "beschreibung": "Ausgezeichnet werden Choreograf:innen, Tänzer:innen und Tanzinstitutionen.",
        "url": "https://www.schweizerkulturpreise.ch/de/tanzpreis",
        "rhythmus": "jährlich",
    },
    {
        "name": "Schweizer Kulturpreis Manor",
        "sparte": "Nachwuchs",
        "beschreibung": "Nachwuchsförderpreis, vergeben in Partnerschaft zwischen BAK und Manor AG.",
        "url": "https://www.schweizerkulturpreise.ch",
        "rhythmus": "jährlich",
    },
]


@mcp.tool(
    name="bak_get_kulturpreise",
    annotations={
        "title": "BAK: Schweizer Kulturpreise",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def bak_get_kulturpreise(params: KulturpreiseInput) -> str:
    """Ruft Informationen zu Schweizer Kulturpreisen ab.

    Kombiniert aktuelle Preisträger-Meldungen aus dem BAK-RSS-Feed mit
    strukturierten Informationen zu den wichtigsten Kulturpreisen.
    Preise umfassen: Schweizer Filmpreis, Grand Prix Literatur, Grand Prix
    Design, Grand Prix Musik, Prix Meret Oppenheim und weitere.

    Args:
        params (KulturpreiseInput): Parameter mit:
            - sparte (str, optional): 'Film', 'Literatur', 'Design', 'Musik' etc.
            - limit (int): Maximale Anzahl Resultate

    Returns:
        str: JSON mit:
            - aktuelle_preise: Preisträger aus aktuellem/letztem Jahr (aus RSS)
            - preisuebersicht: Statische Übersicht aller BAK-Kulturpreise mit Links
    """
    preisuebersicht = list(_PREISUEBERSICHT_STATIC)

    # Sparten-Filter
    if params.sparte:
        sparte_lower = params.sparte.lower()
        preisuebersicht = [
            p
            for p in preisuebersicht
            if sparte_lower in p["sparte"].lower() or sparte_lower in p["name"].lower()
        ]

    # Aktuelle Preisträger aus RSS
    try:
        xml_text = await _get_text(RSS_BASE, params={"lang": "de", "org-nr": BAK_ORG_NR})
        all_items = _parse_rss_items(xml_text, max_items=50)

        preis_keywords = [
            "preis",
            "grand prix",
            "prix",
            "filmpreis",
            "literatur",
            "design",
            "musik",
            "theater",
            "auszeichnung",
            "preisträger",
        ]
        if params.sparte:
            preis_keywords.append(params.sparte.lower())

        preis_items = [
            i
            for i in all_items
            if any(
                kw in i["title"].lower() or kw in i["description"].lower() for kw in preis_keywords
            )
        ][: params.limit]

        return json.dumps(
            {
                "preisuebersicht": preisuebersicht,
                "aktuelle_meldungen_aus_rss": preis_items,
                "portal": "https://www.schweizerkulturpreise.ch",
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        # Fallback ohne RSS
        return json.dumps(
            {
                "preisuebersicht": preisuebersicht,
                "aktuelle_meldungen_aus_rss": [],
                "fehler_rss": _handle_error(e),
                "portal": "https://www.schweizerkulturpreise.ch",
            },
            ensure_ascii=False,
            indent=2,
        )


# ---------------------------------------------------------------------------
# Tool 8: BAK Datensätze auf opendata.swiss
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_get_opendata",
    annotations={
        "title": "BAK: Open-Data-Datensätze",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_get_opendata(params: OpendataInput) -> str:
    """Listet Open-Data-Datensätze des Bundesamts für Kultur auf opendata.swiss auf.

    Gibt Metadaten zu BAK-Datensätzen zurück, inkl. verfügbare Formate
    (WMS, WFS, API, HTML) und Download-URLs. Relevant für GIS-Integration,
    Datenanalysen und weiterführende Auswertungen.

    Args:
        params (OpendataInput): Parameter mit:
            - query (str, optional): Suchbegriff für Datensätze

    Returns:
        str: JSON mit Datensatz-Metadaten, je mit:
            - name, title, beschreibung
            - formate: Verfügbare Dateiformate
            - ressourcen: URLs für Direktzugriff
            - organisation: BAK
    """
    try:
        ckan_params: dict = {
            "fq": f"organization:{BAK_ORG}",
            "rows": 20,
        }
        if params.query:
            ckan_params["q"] = params.query

        data = await _get(f"{CKAN_BASE}/package_search", params=ckan_params)
        datasets = data.get("result", {}).get("results", [])

        formatted = []
        for ds in datasets:
            ressourcen = [
                {
                    "name": r.get("name", {}).get("de", r.get("name", "")),
                    "format": r.get("format", ""),
                    "url": r.get("download_url") or r.get("access_url") or r.get("url", ""),
                }
                for r in ds.get("resources", [])
                if r.get("download_url") or r.get("access_url") or r.get("url")
            ]
            title = ds.get("title", {})
            if isinstance(title, dict):
                title = title.get("de") or title.get("fr") or next(iter(title.values()), "")

            desc = ds.get("description", {})
            if isinstance(desc, dict):
                desc = desc.get("de") or desc.get("fr") or next(iter(desc.values()), "")

            formatted.append(
                {
                    "name": ds.get("name", ""),
                    "title": title,
                    "beschreibung": (desc or "")[:300],
                    "formate": list(
                        {r.get("format", "") for r in ds.get("resources", []) if r.get("format")}
                    ),
                    "ressourcen": ressourcen[:5],
                    "opendata_url": f"https://opendata.swiss/de/dataset/{ds.get('name', '')}",
                    "letzte_aenderung": ds.get("metadata_modified", ""),
                }
            )

        return json.dumps(
            {
                "organisation": "Bundesamt für Kultur (BAK)",
                "query": params.query,
                "count": len(formatted),
                "total": data.get("result", {}).get("count", len(formatted)),
                "datasets": formatted,
                "portal": f"https://opendata.swiss/de/organization/{BAK_ORG}",
            },
            ensure_ascii=False,
            indent=2,
        )
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


# ---------------------------------------------------------------------------
# Tool 9: Lebendige Traditionen – Übersichtsliste
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_list_traditions",
    annotations={
        "title": "BAK: Lebendige Traditionen – Liste",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_list_traditions(params: TraditionListInput) -> str:
    """Listet die lebendigen Traditionen der Schweiz aus dem offiziellen BAK-Inventar auf.

    Die «Liste der lebendigen Traditionen der Schweiz» umfasst das immaterielle
    Kulturerbe: Bräuche, Feste, Handwerk, Musik, Sprache und weiteres — zurzeit
    228 Einträge (gemessen am 7.11.2026; die aktuelle Zahl steht in 'gesamt').
    Namen und Slugs kommen offiziell aus der Quelle. Optional nach
    Anfangsbuchstabe filtern; Umlaute zählen zum Grundbuchstaben (Ä unter A).

    Args:
        params (TraditionListInput): Parameter mit:
            - buchstabe (str, optional): Anfangsbuchstabe filtern (A–Z)

    Returns:
        str: JSON mit 'gesamt', 'count' und 'traditions', je mit:
            - name: offizielle Bezeichnung
            - slug: für bak_get_tradition_detail
            - url: Seite auf lebendige-traditionen.ch
            - unesco_repraesentative_liste: auch in die Repräsentative Liste des
              immateriellen Kulturerbes der UNESCO aufgenommen
    """
    try:
        liste = parse_liste(await _get(traditionen_api_url(LISTE_SLUG)))
    except TraditionenLeseError as e:
        raise ToolError(
            f"Fehler: lebendige-traditionen.ch antwortet in unerwarteter Form ({e})."
        ) from e
    except Exception as e:
        raise ToolError(_handle_error(e)) from e

    traditionen = liste["traditionen"]
    gesamt = len(traditionen)
    if params.buchstabe:
        gesucht = tradition_buchstabe(params.buchstabe)
        traditionen = [t for t in traditionen if tradition_buchstabe(t["name"]) == gesucht]

    antwort = {
        "inventar": "Liste der lebendigen Traditionen der Schweiz",
        "betreiber": "Bundesamt für Kultur (BAK)",
        "aktualisiert": liste["aktualisiert"],
        "gesamt": gesamt,
        "buchstabe_filter": params.buchstabe,
        "count": len(traditionen),
        "traditions": traditionen,
        "hinweis": "Verwende 'slug' mit bak_get_tradition_detail für die Beschreibung.",
        "portal": traditionen_seiten_url(LISTE_SLUG),
    }
    if liste["max_elements"] is not None and gesamt >= liste["max_elements"]:
        # Die Uebersicht zeigt hoechstens `maxElements` Eintraege. Wer genau so
        # viele bekommt, weiss nicht, ob es alle sind — und soll das erfahren.
        antwort["warnung"] = (
            f"Die Übersicht der Quelle zeigt höchstens {liste['max_elements']} Einträge; "
            "diese Liste kann abgeschnitten sein."
        )
    return json.dumps(antwort, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Tool 10: Lebendige Tradition – Detailseite
# ---------------------------------------------------------------------------


@mcp.tool(
    name="bak_get_tradition_detail",
    annotations={
        "title": "BAK: Lebendige Tradition – Details",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def bak_get_tradition_detail(params: TraditionDetailInput) -> str:
    """Ruft die Beschreibung einer lebendigen Tradition aus dem BAK-Inventar ab.

    Den Slug liefert bak_list_traditions. Seit dem Umbau von
    lebendige-traditionen.ch im Herbst 2026 haben sich manche Slugs geändert
    (etwa 'fasnacht-basel' → 'basler-fasnacht'); ein unbekannter Slug bekommt
    ähnliche Vorschläge zurück.

    Bekannte Slugs (Auswahl, geprüft am 7.11.2026):
    - 'basler-fasnacht' → Basler Fasnacht
    - 'schwingen' → Schwingen
    - 'alphorn-und-buechelspiel' → Alphorn- und Büchelspiel
    - 'sgraffito' → Sgraffito
    - 'winzerfest-in-vevey' → Winzerfest in Vevey
    - 'silvesterchlausen' → Silvesterchlausen

    Args:
        params (TraditionDetailInput): Parameter mit:
            - slug (str): Slug der Tradition

    Returns:
        str: JSON mit:
            - titel, unesco_repraesentative_liste
            - beschreibung: Absätze des Beschreibungstexts
            - kategorien: etwa «Gesellschaftliche Praktiken»
            - kantone: Kürzel und Name, wie die Quelle sie zuordnet
            - ueberregional: true, wenn die Quelle keinen einzelnen Kanton nennt
              und die Tradition unter «Schweiz» führt
            - verwandte_traditionen: Name und Slug
            - detailbeschreibung_pdf: ausführliche Beschreibung als PDF
            - fehlende_abschnitte: erwartete Abschnitte, die die Seite nicht trägt
            - url
    """
    try:
        seite = await _get(traditionen_api_url(params.slug))
        return json.dumps(
            {
                **parse_tradition_detail(seite, params.slug),
                "inventar": "Liste der lebendigen Traditionen der Schweiz",
            },
            ensure_ascii=False,
            indent=2,
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 404:
            raise ToolError(_handle_error(e)) from e
        raise ToolError(await _tradition_unbekannt(params.slug)) from e
    except TraditionenLeseError as e:
        raise ToolError(
            f"Fehler: lebendige-traditionen.ch antwortet in unerwarteter Form ({e})."
        ) from e
    except Exception as e:
        raise ToolError(_handle_error(e)) from e


async def _tradition_unbekannt(slug: str) -> str:
    """Meldung zu einem unbekannten Slug — deterministisch, kein Rat, es später zu versuchen.

    Der Aufrufer wirft sie als ``ToolError``: Ein Detailabruf auf eine ID, die
    es nicht gibt, hat die Frage nicht beantwortet. Ohne ``isError`` las ein
    Client, der nur das Flag prüft, «Keine Tradition mit dem Slug …» als Treffer.
    """
    try:
        slugs = [
            t["slug"]
            for t in parse_liste(await _get(traditionen_api_url(LISTE_SLUG)))["traditionen"]
        ]
    except Exception:
        slugs = []
    aehnlich = difflib.get_close_matches(slug, slugs, n=3, cutoff=0.5)
    vorschlag = f" Ähnliche Slugs: {', '.join(aehnlich)}." if aehnlich else ""
    return (
        f"Fehler: Keine Tradition mit dem Slug «{slug}».{vorschlag} Gültige Slugs liefert "
        "bak_list_traditions; seit dem Umbau der Website im Herbst 2026 haben sich "
        "einige geändert (etwa fasnacht-basel → basler-fasnacht)."
    )


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


@mcp.resource("bak://isos/kantone")
async def resource_isos_kantone() -> str:
    """Liste aller Schweizer Kantone mit Kürzel und Name für ISOS-Abfragen."""
    return json.dumps(
        {
            "beschreibung": "Gültige Kantonskürzel für bak_isos_by_kanton",
            "kantone": [{"kuerzel": k, "name": v} for k, v in sorted(KANTONE.items())],
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.resource("bak://isos/kategorien")
async def resource_isos_kategorien() -> str:
    """Verfügbare Siedlungskategorien im ISOS-Bundesinventar."""
    return json.dumps(
        {
            "beschreibung": "Gültige Siedlungskategorien für bak_isos_by_kategorie",
            "kategorien": SIEDLUNGSKATEGORIEN,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.resource("bak://kulturpreise/uebersicht")
async def resource_kulturpreise() -> str:
    """Statische Übersicht aller Schweizer Kulturpreise des BAK."""
    return json.dumps(
        {
            "quelle": "Bundesamt für Kultur (BAK)",
            "portal": "https://www.schweizerkulturpreise.ch",
            "preise": [
                "Schweizer Filmpreis (Quartz)",
                "Schweizer Grand Prix Literatur",
                "Schweizer Grand Prix Design",
                "Schweizer Grand Prix Musik",
                "Schweizer Grand Prix Theater / Hans-Reinhart-Ring",
                "Prix Meret Oppenheim (Architektur, Kunst, Kuratieren)",
                "Schweizer Tanzpreis",
                "Schweizer Kulturpreis Manor (Nachwuchs)",
            ],
        },
        ensure_ascii=False,
        indent=2,
    )


# ---------------------------------------------------------------------------
# Einstiegspunkt
# ---------------------------------------------------------------------------


# Der Name, den `MCPServer.run()` fuer den HTTP-Transport annimmt — mit
# BINDESTRICH. Das SDK prueft ihn gegen ein `Literal` und wirft sonst
# `ValueError: Unknown transport: ...`.
#
# Hier stand `"streamable_http"`, mit Unterstrich. Gemessen, nicht geschlossen:
#
#     >>> mcp.run(transport="streamable_http", host="127.0.0.1", port=8000)
#     ValueError: Unknown transport: streamable_http
#
# Der HTTP-Transport startete damit nie — und mit ihm nichts von Spec
# `2026-07-28`: die moderne Aera wird ausschliesslich ueber den
# Streamable-HTTP-Einstieg bedient (`StreamableHTTPSessionManager` routet einen
# Request mit fremdem `mcp-protocol-version`-Header auf den modernen Pfad).
# stdio kennt nur den `initialize`-Handshake. Ein Server, dessen HTTP-Transport
# beim Start abbricht, spricht die Spec also gar nicht, so vollstaendig die
# Handler auch sein moegen.
#
# Warum es niemandem auffiel: `tests/test_server.py` patchte `mcp.run` und hielt
# den uebergebenen String gegen eine handgeschriebene Erwartung — denselben
# Tippfehler. Ein Mock nimmt jeden Namen an. Die Pruefung haengt jetzt am
# `Literal` des SDK.
SDK_HTTP_TRANSPORT = "streamable-http"

# Was `MCP_TRANSPORT` beim Operator heissen darf. Beide READMEs dokumentieren
# `streamable_http` mit Unterstrich, und so steht es in bestehenden
# Deployments; der Bindestrich ist die Schreibweise des SDK. Beide werden
# angenommen, statt eine funktionierende Konfiguration umzubenennen.
_HTTP_TRANSPORT_ALIASES = frozenset({"streamable_http", "streamable-http"})


# ---------------------------------------------------------------------------
# Transport: Host-/Origin-Pruefung und CORS (SEC-005)
# ---------------------------------------------------------------------------


def configured_origins() -> list[str]:
    """Liest `ALLOWED_ORIGINS` (kommagetrennt). Default leer — kein Browser.

    Fail-closed ist die Portfolio-Vorgabe: Wer nichts setzt, erbt keine
    durchlaessige Einstellung. Der Wildcard `*` bleibt erreichbar, muss aber
    ausdruecklich verlangt werden — und steht dann im Log.

    stdio und Nicht-Browser-Clients sind davon nicht betroffen: CORS ist eine
    Regel, die der Browser durchsetzt, kein Zugangsschutz des Servers.
    """
    return [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]


def build_transport_security(host: str, port: int) -> TransportSecuritySettings | None:
    """Host-/Origin-Allowlist fuer den HTTP-Transport (SEC-005, eingehend).

    Hier stand zuerst «ohne `transport_security` prueft das SDK weder `Host`
    noch `Origin`», belegt mit dem Kommentar in
    `mcp/server/transport_security.py`:

        # If not specified, disable DNS rebinding protection by default for
        # backwards compatibility

    Das ist zu weit gegriffen, und die Gegenprobe in
    `tests/test_transport_security.py` hat es widerlegt, bevor es hier stehen
    bleiben konnte. `Server.streamable_http_app()` schaltet den Schutz bei
    einem LOOPBACK-Bind von sich aus ein, und `mcp.run()` reicht `host` dorthin
    durch. Am Draht gemessen, `transport_security=None`:

        host=127.0.0.1   fremder Host -> 421   127.0.0.1:9999 -> 200
        host=0.0.0.0     fremder Host -> 200   127.0.0.1:9999 -> 200

    Daraus zwei Dinge, und beide tragen:

    1. Mit `MCP_HOST=0.0.0.0` — was das Container-Image setzt — gab es
       tatsaechlich keine Pruefung. Ein Angreifer, der das Opfer auf seine
       Seite lockt, laesst dessen Browser per DNS-Rebinding auf den Server
       zeigen und spricht ihn unter fremdem `Host` an.
    2. Die Vorgabe des SDK fuer Loopback lautet `127.0.0.1:*` — mit
       PORT-WILDCARD. Die Liste hier ist portgenau und damit enger als das,
       was vorher galt; `127.0.0.1:9999` faellt jetzt auch lokal durch.

    Gibt `None` zurueck, wenn sich keine Allowlist herleiten laesst: ein
    Nicht-Loopback-Bind ohne `MCP_ALLOWED_HOSTS`. Der Server ist dann unter
    einem Namen erreichbar, den dieser Prozess nicht kennt, und eine geratene
    Liste wuerde JEDE echte Anfrage mit HTTP 421 abweisen. Der Aufrufer warnt
    stattdessen — das ist die bewusste Luecke, nicht ein vergessener Fall.

    `MCP_ALLOWED_HOSTS` ist kommagetrennt und nennt die Namen OHNE Schema; ein
    Port gehoert nur dazu, wenn ihn die oeffentliche URL auch traegt (hinter
    TLS auf 443 sendet der Client `mcp.example.ch`, nicht `mcp.example.ch:443`).
    Das SDK vergleicht die Eintraege ZEICHENWEISE mit dem `Host`-Header — ein
    verirrtes `https://` passt deshalb auf nichts und faellt sonst nirgends
    auf. Darum protokolliert `_run_http()` die wirksame Liste beim Start.
    """
    allowed = [h.strip() for h in os.getenv("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    loopback = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if allowed:
        # Loopback bleibt erreichbar — der Healthcheck des Containers verbindet
        # auf 127.0.0.1, und ohne diese Ausnahme meldet er einen gesunden
        # Server als krank.
        hosts = set(allowed) | loopback
    elif host in ("127.0.0.1", "localhost", "::1"):
        hosts = loopback | {f"{host}:{port}"}
    else:
        return None

    # Die konfigurierten CORS-Origins muessen die Transport-Pruefung ebenfalls
    # bestehen, sonst weist der Server genau die Browser-Clients ab, die CORS
    # zulaesst. `*` laesst sich hier nicht ausdruecken (Origins werden
    # zeichenweise verglichen, es gibt nur einen Port-Wildcard `:*`) und wird
    # deshalb nicht uebernommen — kopiert saehe es wie ein Wildcard aus und
    # taete nichts.
    origins = {o for o in configured_origins() if o != "*"}
    origins |= {f"http://{h}" for h in hosts}
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(hosts),
        allowed_origins=sorted(origins),
    )


# Die Header, nach denen Spec `2026-07-28` eine Anfrage routet, in der
# Schreibweise des SDK (`mcp.shared.inbound`): die JSON-RPC-Methode, der
# benannte Gegenstand und die Protokollrevision.
CORS_ROUTING_HEADERS = ["Mcp-Method", "Mcp-Name", "Mcp-Protocol-Version"]

# Ausdrueckliche Liste statt `"*"`. Bei `*` schaltet Starlette auf
# `allow_all_headers` und spiegelt zurueck, was der Browser ankuendigt — das
# ist nicht eine Allowlist, sondern ihr Fehlen, und es verdeckt jede Drift:
# Faellt ein Header weg, den das Protokoll braucht, wird nichts rot, weil ein
# Wildcard nicht falsch werden kann.
#
# `Last-Event-ID` ist, womit ein Client einen abgerissenen SSE-Strom wieder
# aufnimmt (`LAST_EVENT_ID_HEADER` in `mcp.server.streamable_http`). Fehlt er,
# bricht nur die Wiederaufnahme nach Paketverlust — der unangenehmste Weg,
# einen Fehler zu finden.
#
# `Mcp-Param-*` fehlt mit Absicht: CORS kennt keinen Praefix-Wildcard, und kein
# Tool hier annotiert ein Eingabefeld mit `x-mcp-header`, es wird also nie ein
# solcher Header gesendet.
CORS_ALLOW_HEADERS = [
    "Content-Type",
    *CORS_ROUTING_HEADERS,
    "Mcp-Session-Id",
    "Last-Event-ID",
]


def build_http_app(security: TransportSecuritySettings | None = None, host: str = "127.0.0.1"):
    """Baut die Streamable-HTTP-App mit CORS.

    `MCPServer.run()` serviert die ASGI-App ohne CORS. Browser-Clients koennen
    den Antwort-Header `Mcp-Session-Id` dann nicht lesen und verlieren ihre
    Sitzung. Darum wird die App hier selbst gebaut und der Header ueber
    `expose_headers` freigegeben.

    `security` und `host` sind in `mcp` 2.x Schluesselwort-Argumente DER APP,
    keine Felder auf `mcp.settings` — dort gibt es sie nicht mehr.
    """
    from starlette.middleware.cors import CORSMiddleware

    origins = configured_origins()
    if "*" in origins:
        logger.warning(
            "cors_wildcard_origin hint=ALLOWED_ORIGINS enthaelt '*'; jede Website kann "
            "diesen Server aus dem Browser eines Besuchers aufrufen. Produktiv "
            "einzelne Origins benennen."
        )
    elif not origins:
        logger.info(
            "cors_no_origins hint=ALLOWED_ORIGINS ist nicht gesetzt, browserbasierte "
            "MCP-Clients sind damit nicht zugelassen. stdio und Nicht-Browser-Clients "
            "sind nicht betroffen."
        )

    app = mcp.streamable_http_app(transport_security=security, host=host)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=CORS_ALLOW_HEADERS,
        # Ein Browser liest einen Antwort-Header nur, wenn er hier steht — und
        # MCP-Clients brauchen `Mcp-Session-Id`, um eine Sitzung zu halten.
        expose_headers=["Mcp-Session-Id"],
    )
    return app


def _run_http(host: str, port: int) -> None:
    """Serviert die CORS-umhuellte Streamable-HTTP-App mit uvicorn.

    Eigene Schleife statt `mcp.run(transport=...)`: Nur so lassen sich
    `transport_security` und CORS ueberhaupt uebergeben. `mcp.run()` nimmt
    beides nicht entgegen.
    """
    import uvicorn

    security = build_transport_security(host, port)
    if security is None:
        logger.warning(
            "dns_rebinding_protection_off host=%s hint=MCP_ALLOWED_HOSTS auf die "
            "Hostnamen setzen, unter denen dieser Server erreichbar ist; ohne sie "
            "wird der Host-Header ueberhaupt nicht geprueft.",
            host,
        )
    else:
        # Die wirksame Liste, nicht die gesetzte Variable: Das SDK vergleicht
        # zeichenweise, ein Tippfehler oder ein mitgeschriebenes `https://`
        # faellt sonst erst als HTTP 421 auf jede einzelne Anfrage auf.
        logger.info(
            "dns_rebinding_protection_on allowed_hosts=%s", ",".join(security.allowed_hosts)
        )
    uvicorn.run(build_http_app(security, host), host=host, port=port, log_level="info")


def main() -> None:
    """Startet den MCP-Server. Transport via Umgebungsvariable konfigurierbar.

    Env-Vars:
      MCP_TRANSPORT       'stdio' (Default) oder 'streamable_http'
                          ('streamable-http' wird ebenso angenommen)
      MCP_HOST            Bind-Host für HTTP-Transport (Default: 127.0.0.1)
      MCP_PORT            Port für HTTP-Transport (Default: 8000)
      MCP_ALLOW_PUBLIC_BIND  Wenn 'true', erlaubt Bindings auf 0.0.0.0 ohne Auth
                              (sonst SystemExit zum Schutz vor offenem Proxy)
      MCP_ALLOWED_HOSTS   Kommagetrennte Hostnamen für die Host-/Origin-Prüfung
                          des HTTP-Transports, ohne Schema. Ohne sie ist bei
                          einem Nicht-Loopback-Bind KEINE Prüfung aktiv.
      ALLOWED_ORIGINS     Kommagetrennte CORS-Origins (Default leer = keine
                          browserbasierten Clients)
      LOG_LEVEL           DEBUG/INFO/WARNING/ERROR (Default: INFO)
    """
    transport = os.getenv("MCP_TRANSPORT", "stdio")
    host = os.getenv("MCP_HOST", "127.0.0.1")
    port = int(os.getenv("MCP_PORT", "8000"))
    allow_public = os.getenv("MCP_ALLOW_PUBLIC_BIND", "false").lower() == "true"

    if transport in _HTTP_TRANSPORT_ALIASES:
        if host == "0.0.0.0" and not allow_public:
            logger.error(
                "refuse_public_bind host=0.0.0.0 without auth; set MCP_ALLOW_PUBLIC_BIND=true "
                "to override (only behind an authenticating reverse proxy, e.g. Cloudflare Access)"
            )
            raise SystemExit(
                "Refusing to bind streamable_http on 0.0.0.0 without auth. "
                "Set MCP_ALLOW_PUBLIC_BIND=true to override (do this only behind an "
                "authenticating reverse proxy)."
            )
        logger.info("server_start transport=%s host=%s port=%s", SDK_HTTP_TRANSPORT, host, port)
        # Nicht `mcp.run(transport=SDK_HTTP_TRANSPORT, ...)`: dieser Weg nimmt
        # weder `transport_security` noch CORS entgegen, und ohne
        # `transport_security` schaltet das SDK die Host-Pruefung ausdruecklich
        # AB. `SDK_HTTP_TRANSPORT` bleibt trotzdem stehen und wird geprueft —
        # der Name benennt weiterhin, welche Aera hier bedient wird, und
        # `tests/test_modern_era.py` fuehrt ihn real durch `mcp.run()`.
        _run_http(host, port)
    else:
        logger.info("server_start transport=stdio")
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
