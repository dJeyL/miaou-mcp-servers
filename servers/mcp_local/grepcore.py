"""Recherche de `grep`, exécutée dans un SOUS-PROCESSUS (`python -I grepcore.py`,
JSON sur stdin et stdout), bibliothèque standard seule.

Pourquoi pas un thread : une expression à retour arrière catastrophique
(`(a+)+$`) garde le GIL pendant tout son calcul ; sous `asyncio.to_thread`,
c'est la boucle du proxy entier qui se figeait (relecture d'AY-1, vérifié).
Un processus se tue à l'échéance ; un thread, non.

Entrée : {"pattern", "flags", "context", "files": [[chemin, affiché]…],
"grep_cap", "max_bytes", "line_max"}. Les chemins ont déjà passé la garde.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _lines(text: str) -> list[str]:
    """Lignes comme `read` les numérote (relecture S1-3) : coupées au seul
    `\n`, `\r` final retiré d'un fichier CRLF. `splitlines()` coupait aussi sur
    `\f`, `\v`, `\x85`, `\u2028`… et `\r` seul : le numéro rendu par `grep` ne
    désignait plus la ligne de `read` ni celle d'un éditeur."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if "\r\n" in text:
        lines = [line[:-1] if line.endswith("\r") else line for line in lines]
    return lines


def search(job: dict) -> dict:
    regex = re.compile(job["pattern"], job["flags"])
    context = job["context"]
    out: list[str] = []
    matches = files_with = 0
    skipped = {"binary": 0, "big": 0, "other": 0}
    capped = False
    for full, shown in job["files"]:
        if capped:
            break
        try:
            st = os.stat(full)
        except OSError:
            skipped["other"] += 1
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > job["max_bytes"]:
            skipped["big"] += 1
            continue
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            skipped["other"] += 1
            continue
        if b"\x00" in data[:8192]:
            skipped["binary"] += 1
            continue
        lines = _lines(_decode(data))
        hits = [i for i, line in enumerate(lines) if regex.search(line)]
        if not hits:
            continue
        hit_set = set(hits)
        files_with += 1
        last = -1
        for i in hits:
            if matches >= job["grep_cap"]:
                capped = True
                break
            lo, hi = max(0, i - context), min(len(lines) - 1, i + context)
            if context and last >= 0 and lo > last + 1:
                out.append("--")
            for j in range(max(lo, last + 1), hi + 1):
                sep = ":" if j in hit_set else "-"
                line = lines[j]
                if len(line) > job["line_max"]:
                    line = line[: job["line_max"]] + " […]"
                out.append(f"{shown}{sep}{j + 1}{sep}{line}")
            last = max(last, hi)
            matches += 1
        if context:
            out.append("--")
    if context and out and out[-1] == "--":
        out.pop()
    return {"lines": out, "matches": matches, "files_with": files_with, "skipped": skipped, "capped": capped}


if __name__ == "__main__":
    result = search(json.loads(sys.stdin.buffer.read().decode("utf-8")))
    sys.stdout.buffer.write(json.dumps(result).encode("ascii"))
