"""Point d'entrée `python -m mcp_web` / `uv run --directory servers python -m mcp_web`."""
from mcp_base import utf8_console

from . import server

if __name__ == "__main__":
    utf8_console()
    server.announce_search()
    server.main()
