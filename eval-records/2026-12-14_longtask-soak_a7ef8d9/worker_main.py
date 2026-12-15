"""Soak worker entry: install doubles, then run the real worker loop."""
import soak_patch

soak_patch.install()

from app.workers.codeagent_worker import main

if __name__ == "__main__":
    main()
