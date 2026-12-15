"""Texte montré à l'humain dans une question d'approbation : rien d'invisible
(relecture croisée d'AY, A4 et A5).

Un diff, une commande, un message de commit ou un nom de fichier passent dans
le message d'une question (client générique) et dans la carte de MIAOU. Un
caractère de contrôle, de direction (bidi) ou de largeur nulle y cache ou
réordonne ce qui sera exécuté : `\\r` qui ramène le curseur et réécrit la
ligne, U+202E qui retourne l'affichage, U+200B qui sépare deux mots en
apparence identiques, `\\n` dans un nom de fichier qui ajoute de fausses lignes
au message. `visible` les remplace par une marque lisible, `⟨U+202E⟩`, et laisse
le texte ordinaire (tabulation et saut de ligne compris) tel quel.
"""

from __future__ import annotations

import re

# C0 sauf tabulation et saut de ligne ; DEL ; C1 ; marques de direction et
# isolats ; largeur nulle ; séparateurs de ligne et de paragraphe Unicode ;
# BOM en milieu de texte. Seconde relecture, n° 6 : aussi ce qui s'affiche
# vide ou se fond dans le mot voisin — trait d'union conditionnel (U+00AD),
# CGJ (U+034F), séparateurs et sélecteurs mongols (U+180B-U+180F), voyelles
# khmères inhérentes (U+17B4-U+17B5), braille vide (U+2800), remplissages
# hangûl (U+115F, U+1160, U+3164, U+FFA0), sélecteurs de variante (U+FE00-
# U+FE0F, U+E0100-U+E01EF), étiquettes (U+E0000-U+E007F). Miroir :
# `LOCAL_HIDDEN_RE` de MIAOU (`mcp-local-card.js`), même liste.
_HIDDEN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f"
    "\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u206f\u2800\u3164\ufe00-\ufe0f\ufeff"
    "\uffa0\ufff9-\ufffb\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)
_NAMES = {"\r": "CR", "\x1b": "ESC", "\x00": "NUL", "\x7f": "DEL"}


def _mark(match: re.Match) -> str:
    ch = match.group(0)
    return f"⟨{_NAMES.get(ch) or f'U+{ord(ch):04X}'}⟩"


def visible(text: str, *, newlines: bool = True) -> str:
    """`newlines=False` : un saut de ligne est marqué lui aussi (nom de
    fichier, ligne unique)."""
    if not newlines:
        text = text.replace("\n", "⟨LF⟩").replace("\t", "⟨TAB⟩")
    return _HIDDEN.sub(_mark, text)


def has_hidden(text: str) -> bool:
    return bool(_HIDDEN.search(text))


def crlf_lines(text: str) -> tuple[str, bool]:
    """Retire le `\\r` d'une fin de ligne CRLF (signalé une fois par
    l'appelant) ; un `\\r` ailleurs reste, `visible` le marquera."""
    if "\r\n" not in text:
        return text, False
    return text.replace("\r\n", "\n"), True


def visible_line(text: str) -> str:
    """Une ligne de message : un saut de ligne inclus est marqué (il
    ajouterait une fausse ligne), la tabulation reste."""
    return visible(text.replace("\n", "⟨LF⟩"))


def capped(lines: list[str], cap: int, what: str = "lignes") -> list[str]:
    """Coupe MARQUÉE (relecture A5) : jamais de lignes omises en silence."""
    if len(lines) <= cap:
        return lines
    return lines[:cap] + [f"… et {len(lines) - cap} {what} de plus, non montrées ici"]


def visible_name(name: str) -> str:
    """Un chemin ou un nom, sur une ligne : tout caractère caché marqué, saut
    de ligne compris."""
    return visible(name, newlines=False)
