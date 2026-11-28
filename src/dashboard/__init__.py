"""Live trace dashboard (person C): ``python -m src.dashboard``, 127.0.0.1 only."""
from src.dashboard.render import block_rule, is_internal, render_event, render_lines
from src.dashboard.server import HOST, DashboardServer, make_server, read_new_lines

__all__ = ["HOST", "DashboardServer", "block_rule", "is_internal", "make_server",
           "read_new_lines", "render_event", "render_lines"]
