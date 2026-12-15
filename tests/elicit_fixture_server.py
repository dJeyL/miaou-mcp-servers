"""Upstream inprocess de test dont un outil exige une approbation par
élicitation (`Resolve` + `Elicit[T]`, SDK 2.x), pour le relais MRTR du proxy
(lot AY-2). Non collecté : un module de fixture, chargé par `build(config)`.

- `write_note(path, content)` : `approval` rempli par un résolveur qui rend
  `Elicit[Approval]` ; refus = appel avorté (forme déballée) ;
- `write_note_branching(path, content)` : le corps reçoit l'issue entière ;
- `plain(x)` : témoin sans élicitation.

`RUNS` compte les corps d'outil exécutés : c'est la preuve qu'un rejeu forgé
ou refusé n'a rien exécuté.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.resolve import Elicit, Resolve
from pydantic import BaseModel, Field

RUNS: list[dict[str, Any]] = []


class Approval(BaseModel):
    decision: str = Field(json_schema_extra={"enum": ["once", "conversation", "refuse"]})


def ask(path: str, content: str) -> Elicit[Approval]:
    return Elicit(f"Écrire {len(content)} caractères dans {path} ?", Approval)


def ask_b(path: str, content: str) -> Elicit[Approval]:
    return Elicit(f"[branchante] Écrire {len(content)} caractères dans {path} ?", Approval)


def build(config: dict[str, Any] | None = None) -> MCPServer:
    server = MCPServer("elicit-fixture")

    @server.tool()
    async def write_note(path: str, content: str, approval: Annotated[Approval, Resolve(ask)]) -> str:
        """Écrit une note (simulé) après approbation."""
        RUNS.append({"tool": "write_note", "content": content, "decision": approval.decision})
        return f"écrit {path} ({len(content)} car.), décision {approval.decision}"

    @server.tool()
    async def write_note_branching(
        path: str, content: str, approval: Annotated[ElicitationResult[Approval], Resolve(ask_b)]
    ) -> str:
        """Même chose, le corps voit accept/decline/cancel."""
        if isinstance(approval, AcceptedElicitation):
            RUNS.append({"tool": "write_note_branching", "decision": approval.data.decision})
            return f"écrit {path}, décision {approval.data.decision}"
        RUNS.append({"tool": "write_note_branching", "action": approval.action})
        return f"non écrit {path} : {approval.action}"

    @server.tool()
    async def plain(x: int) -> str:
        """Témoin sans élicitation."""
        return f"plain {x}"

    return server
