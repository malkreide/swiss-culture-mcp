"""Ein Fehler muss am Protokoll-Flag erkennbar sein, nicht nur am Wortlaut.

Bis 1.2.0 kamen Transportfehler, unerwartete Antwortformen und unbekannte
Slugs als gewoehnliches Ergebnis zurueck (`isError: false`), mit «Fehler: …»
im Text. Ein Client, der nur das Flag liest — eine Shell-Pipeline ueber mcpfs,
eine Wiederholungsschleife —, hielt «Fehler: ProxyError.» fuer eine Antwort.
So gemessen am 10.12.2026 gegen das veroeffentlichte Paket.

Die zwei Kontrollen halten die Grenze in beide Richtungen fest: eine leere
Trefferliste ist eine Auskunft, und `bak_get_kulturpreise` liefert ohne RSS
die feste Preisuebersicht weiter — beides bleibt ein Ergebnis.

Geprueft ueber einen echten `Client`: nur dort ist `is_error` zu sehen.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
from mcp import Client

from swiss_culture_mcp.server import mcp


async def test_transportfehler_kommt_als_fehler() -> None:
    with patch("swiss_culture_mcp.server._get", new_callable=AsyncMock) as get:
        get.side_effect = httpx.ProxyError("proxy")
        async with Client(mcp) as client:
            result = await client.call_tool("bak_search_isos", {"params": {"query": "Bern"}})

    assert result.is_error is True, "ein Proxyfehler ist keine Auskunft ueber Ortsbilder"
    assert "Fehler" in result.content[0].text


async def test_leere_trefferliste_bleibt_ergebnis() -> None:
    with patch("swiss_culture_mcp.server._get", new_callable=AsyncMock) as get:
        get.return_value = {"results": []}
        async with Client(mcp) as client:
            result = await client.call_tool("bak_isos_by_kanton", {"params": {"kanton": "BE"}})

    assert result.is_error is False


async def test_kulturpreise_ohne_rss_bleiben_ergebnis() -> None:
    with patch("swiss_culture_mcp.server._get_text", new_callable=AsyncMock) as get_text:
        get_text.side_effect = httpx.ConnectError("weg")
        async with Client(mcp) as client:
            result = await client.call_tool("bak_get_kulturpreise", {"params": {}})

    assert result.is_error is False, "die feste Preisuebersicht traegt die Antwort auch ohne Feed"
    assert "fehler_rss" in result.content[0].text
