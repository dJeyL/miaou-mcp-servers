"""Appairage de MIAOU pour les suites qui parlent au vrai proxy (relecture A1).

Non collecté. Le proxy exige la clef `Miaou-Local-Key` sur les outils `local`
et `miaou/local/*` : les fixtures construisent l'app avec `pairing()` et
leurs clients envoient `HEADERS` (`transport(url)` pour un `Client` du SDK).
"""

from __future__ import annotations

import contextlib
from typing import Any, AsyncIterator

from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from mcp_proxy.pairing import Pairing

KEY = "cle-de-test-appairage"
HEADERS = {"Miaou-Local-Key": KEY}


def pairing() -> Pairing:
    """Appairage en mémoire, qui connaît `KEY`, sans journal."""
    p = Pairing(None, log=lambda _line: None)
    p.add_key(KEY)
    return p


@contextlib.asynccontextmanager
async def transport(url: str, headers: dict[str, str] | None = None) -> AsyncIterator[Any]:
    """`streamable_http_client` dont chaque requête porte la clef (ou
    `headers`, pour un client NON appairé : `headers={}`)."""
    async with create_mcp_http_client(headers=HEADERS if headers is None else headers) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams
