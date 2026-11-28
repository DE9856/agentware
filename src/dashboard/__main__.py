"""``python -m src.dashboard [--port 8765] [--traces traces] [--kill-dir DIR]`` (live), or
``python -m src.dashboard --trace PATH.jsonl|PATH.zip [--replay-speed N]`` (replay)."""
from src.dashboard.server import main

raise SystemExit(main())
