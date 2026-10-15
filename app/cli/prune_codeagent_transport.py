"""Explicit, dry-run-by-default transport maintenance. Does not prune Agent facts."""
import argparse
from datetime import datetime

from app.core.config import load_settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.codeagent_retention import prune_acknowledged_stream, prune_dispatch_history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before', required=True, type=datetime.fromisoformat,
                        help='Past cutoff including timezone, e.g. 2026-09-01T00:00:00+00:00')
    parser.add_argument('--limit', type=int, default=1000)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    settings = load_settings()
    settings.validate_runtime_security()
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime), runtime.session_factory() as db:
            dispatch = prune_dispatch_history(db, before=args.before, limit=args.limit, apply=args.apply)
            stream = prune_acknowledged_stream(runtime.redis_client, settings.redis_codeagent_stream,
                before=args.before, limit=args.limit, apply=args.apply)
            print(f"{'Removed' if args.apply else 'Eligible'} dispatch={dispatch} stream={stream}; execution history and DLQ retained")
    finally:
        runtime.close()


if __name__ == '__main__':
    main()
