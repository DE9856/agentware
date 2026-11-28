"""``python -m src.safety kill|clear|status ...``: the kill switch CLI.

``python -m src.safety.killswitch ...`` is an alias with the same arguments.
"""
from src.safety.killswitch import main

raise SystemExit(main())
