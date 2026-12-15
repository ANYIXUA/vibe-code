"""Auto-loaded in worker and MCP subprocess via PYTHONPATH; gated by env."""
import os

if os.environ.get("SOAK_ENABLED") == "1":
    try:
        import soak_patch

        soak_patch.install()
    except Exception:
        import traceback

        traceback.print_exc()
        raise
