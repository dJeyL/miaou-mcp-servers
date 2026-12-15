"""Ce que le proxy garantit vraiment sur un fichier secret qu'il écrit (non
collecté : pas de préfixe `test_`).

POSIX : le mode 0600, posé à la création.

Windows : RIEN de plus que l'ACL du dossier. Le mode de `os.open`/`chmod` n'y
règle que l'attribut lecture seule (`stat` rend 0o666 pour 0o600), et le
fichier hérite des entrées du dossier parent. Mesuré le 2026-12-11 (Windows 11,
compte standard) : sous le profil, l'héritage réduit l'accès au compte, à
SYSTEM et aux administrateurs ; dans un dossier créé sous `C:\\`, les fichiers
écrits (`tokens.json`, `config.json` réécrit et sa `.bak`, `state/tokens.json`
déplacé) héritent de `Users:(RX)` et `Authenticated Users:(M)`. Le test
l'énonce : toutes les entrées sont héritées, aucune n'est posée par le code.
Le jour où le proxy pose une ACL propre, ce test et `docs/auth.md` changent
ensemble.
"""

import stat
import subprocess
import sys
from pathlib import Path


def _icacls_entries(path: Path) -> list[str]:
    out = subprocess.run(
        ["icacls", str(path)], capture_output=True, text=True, check=True
    ).stdout
    entries: list[str] = []
    for i, line in enumerate(out.splitlines()):
        if not line.strip():
            break  # puis la ligne de bilan, traduite selon la langue du poste
        entries.append((line[len(str(path)):] if i == 0 else line).strip())
    return entries


def assert_secret_mode(path: Path) -> None:
    if sys.platform == "win32":
        entries = _icacls_entries(path)
        assert entries, f"icacls n'a rien rendu pour {path}"
        # `(I)` : entrée héritée ; le drapeau n'est pas traduit.
        assert all("(I)" in entry for entry in entries), entries
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
