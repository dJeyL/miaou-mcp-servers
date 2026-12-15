"""Point d'entrée `python -m mcp_local` / `uv run --directory servers python -m mcp_local`.

Racines lues dans MIAOU_LOCAL_ROOTS (chemins séparés par os.pathsep), plafond
`ask` : le lancement autonome n'a pas de bloc config."""
import sys

from mcp_base import utf8_console

from . import LocalConfigError, LocalServer, standalone_config

if __name__ == "__main__":
    utf8_console()
    try:
        server = LocalServer(standalone_config())
    except LocalConfigError as e:
        print(f"Erreur : {e} (MIAOU_LOCAL_ROOTS)", file=sys.stderr)
        raise SystemExit(1)
    server.announce()
    server.checkpoints.start_pruning()
    server.main()
