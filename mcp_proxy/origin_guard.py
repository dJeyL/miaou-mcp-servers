"""Garde « MIAOU servi par ce proxy, sur loopback », partagée par les surfaces
qui ne doivent répondre qu'à la page `/app/` : secrets volatils (lot AU) et
relais LLM.

Deux conditions, toutes deux nécessaires :

- `Host` vaut `127.0.0.1:<port>` ou `localhost:<port>`, port d'écoute du
  proxy. C'est la défense contre le DNS rebinding : une page `evil.example`
  rebindée sur 127.0.0.1 est de même origine qu'elle-même, et ne se distingue
  que par son `Host`.
- la requête vient de la même origine (`http://<Host>`). `Origin` en est la
  preuve quand le navigateur l'envoie ; il ne l'envoie pas sur un `GET` de
  même origine, d'où `fetch_metadata` : accepter alors l'absence d'`Origin`
  accompagnée de `Sec-Fetch-Site: same-origin`, en-tête qu'une page ne peut
  pas poser elle-même. Un client hors navigateur (curl) n'envoie ni l'un ni
  l'autre, et il est refusé.
"""

from __future__ import annotations

from typing import Any

ALLOWED_HOSTS = ("127.0.0.1", "localhost")


def loopback_same_origin(headers: Any, port: int | None, *, fetch_metadata: bool = False) -> bool:
    """`headers` : tout objet à `.get(nom)` insensible à la casse (en-têtes
    Starlette). Sans port connu, refus."""
    if headers is None or not port:
        return False
    host = (headers.get("host") or "").strip().lower()
    if host not in {f"{h}:{port}" for h in ALLOWED_HOSTS}:
        return False
    origin = headers.get("origin")
    if origin is not None:
        return origin.strip().lower() == f"http://{host}"
    if not fetch_metadata:
        return False
    return (headers.get("sec-fetch-site") or "").strip().lower() == "same-origin"


LOOPBACK_PEERS = ("127.0.0.1", "::1")


def local_client(request: Any, port: int | None) -> bool:
    """Garde des outils `local` et de `miaou/local/*` (lot AY, B3) : MIAOU
    servi par ce proxy, ou un processus de la machine.

    - pair TCP loopback : une machine du réseau est refusée, quels que soient
      ses en-têtes ;
    - `Host` loopback (`127.0.0.1`/`localhost`), au port d'écoute s'il est
      connu : défense contre le DNS rebinding ;
    - `Origin` ABSENT, ou de même origine (`http://<Host>`). Un navigateur
      pose toujours `Origin` sur un POST : toute page qui n'est pas `/app/` de
      ce proxy est refusée, `file://` (`Origin: null`) compris. Un processus
      local sans `Origin` passe CETTE garde, pas la suivante : la clef
      d'appairage de MIAOU (`pairing.py`, relecture A1) — une commande `bash`
      à réseau ouvert est un processus local.

    Sans requête HTTP (transport en mémoire, appelant du même processus) :
    accepté, pour la même raison."""
    if request is None:
        return True
    client = getattr(getattr(request, "client", None), "host", None)
    if client not in LOOPBACK_PEERS:
        return False
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    host = (headers.get("host") or "").strip().lower()
    name, sep, host_port = host.rpartition(":")
    # ASCII exigé (relecture S5-2) : `²` est un « chiffre » pour `isdigit`, pas
    # pour `int` — exception au lieu d'un refus.
    # Au plus 5 chiffres (seconde relecture, n° 11) : au-delà de 4 300, `int`
    # lève (limite de conversion de Python) au lieu de refuser.
    if (not sep or name not in ALLOWED_HOSTS
            or not (host_port.isascii() and host_port.isdigit() and len(host_port) <= 5)):
        return False
    if port and int(host_port) != port:
        return False
    origin = headers.get("origin")
    return origin is None or origin.strip().lower() == f"http://{host}"
