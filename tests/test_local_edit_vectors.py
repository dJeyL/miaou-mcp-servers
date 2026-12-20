"""Vecteurs communs de l'édition par passages, joués contre `fswrite.plan_edit`.

La même table vit dans MIAOU (`tests/vectors/edit-vectors.json`), jouée contre
sa réimplémentation JS du contrat (`applyTextEdits`/`editTextRecord`, lot AZ-1
de MIAOU). Chaque côté vérifie l'empreinte du fichier contre la même constante :
une copie modifiée d'un seul côté rougit. Modifier la table = la recopier dans
l'autre dépôt ET changer les deux constantes.
"""

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_SERVERS = _ROOT / "servers"
for p in (_ROOT, _SERVERS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from mcp_local.fsops import FsError  # noqa: E402
from mcp_local.fswrite import EDITS_MAX, plan_edit, sha256  # noqa: E402
from mcp_local.paths import PathGuard, Root  # noqa: E402

VECTORS = Path(__file__).parent / "vectors" / "edit-vectors.json"
VECTORS_SHA256 = "b315b014d499510282ba7ab59a28a235c37da309c395fe58b57ed389ea89449d"
TABLE = json.loads(VECTORS.read_text(encoding="utf-8"))


def test_vectors_file_fingerprint():
    assert hashlib.sha256(VECTORS.read_bytes()).hexdigest() == VECTORS_SHA256


def test_edits_max_matches_table():
    assert TABLE["edits_max"] == EDITS_MAX


@pytest.mark.parametrize("vector", TABLE["vectors"], ids=[v["name"] for v in TABLE["vectors"]])
def test_vector(tmp_path, vector):
    target = tmp_path / "notes.md"
    before = vector["text"].encode("utf-8")
    target.write_bytes(before)
    guard = PathGuard([Root(os.path.realpath(tmp_path), "ask")], [])
    if "refusal" in vector:
        with pytest.raises(FsError) as exc:
            plan_edit(guard, "notes.md", vector["edits"], sha256(before))
        assert vector["refusal"] in str(exc.value)
    else:
        plan = plan_edit(guard, "notes.md", vector["edits"], sha256(before))
        assert plan.data.decode("utf-8") == vector["result"]
