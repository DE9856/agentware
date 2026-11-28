"""``python -m src.safety kill|clear|status ...``: the kill switch CLI."""
from src.safety.killswitch import main

raise SystemExit(main())
