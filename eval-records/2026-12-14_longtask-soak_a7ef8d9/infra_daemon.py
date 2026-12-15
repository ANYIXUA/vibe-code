"""Fallback infra after VM replacement: embedded PostgreSQL (pgserver) +
fakeredis TcpFakeServer on 6399. Writes soak_dsn.txt + infra_ready.json."""
import json
import os
import sys
import threading
from pathlib import Path as _P

_sp = _P(sys.executable).parent.parent / "lib/python3.12/site-packages"
_libs = str(_sp / "pgserver.libs") + ":" + str(_sp / "pgserver/pginstall/lib")
os.environ["LD_LIBRARY_PATH"] = str(_libs) + ":" + os.environ.get("LD_LIBRARY_PATH", "")
import time
from pathlib import Path

import pgserver
import psycopg
from fakeredis import TcpFakeServer

SOAK_DIR = Path(__file__).resolve().parent


def main():
    server = pgserver.get_server("/tmp/codeagent-soak-pgdata", cleanup_mode=None)
    uri = server.get_uri()  # postgresql://postgres:@/postgres?host=/tmp/...
    with psycopg.connect(uri, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname='codeagent_soak'")
            if not cur.fetchone():
                cur.execute("CREATE DATABASE codeagent_soak")
            cur.execute("SELECT version()")
            version = cur.fetchone()[0]
    soak_uri = uri.replace("/postgres?", "/codeagent_soak?").replace("postgres:@", "postgres:<local-test-value-redacted>@")
    (SOAK_DIR / "soak_dsn.txt").write_text(soak_uri)
    redis_server = TcpFakeServer(("127.0.0.1", 6399))
    threading.Thread(target=redis_server.serve_forever, daemon=True).start()
    (SOAK_DIR / "infra_ready.json").write_text(json.dumps(
        {"postgres": version, "redis": "fakeredis TcpFakeServer", "dsn_file": "soak_dsn.txt"}))
    print("infra ready", version, flush=True)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
