"""``python -m src.dashboard [--port 8765] [--traces traces] [--kill-dir DIR]``."""
from src.dashboard.server import main

raise SystemExit(main())
