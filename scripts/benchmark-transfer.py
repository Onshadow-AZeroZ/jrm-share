#!/usr/bin/env python3
"""Run bounded measurements against the regular JRM HTTPS gateway."""
import argparse
import json
import os
from urllib.parse import urlsplit

from jrmshare import diagnostics, transfer
from jrmshare.db import local, migrate
from jrmshare.wire import MIB

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="JRM Server HTTPS origin with port")
    parser.add_argument("--ca", help="path to JRM root CA")
    parser.add_argument("--size", type=int, choices=(16, 64, 256), default=16)
    parser.add_argument("--connections", type=int, choices=range(1, 17), default=1)
    parser.add_argument("--inherit-proxy", action="store_true")
    args = parser.parse_args()
    if urlsplit(args.url).scheme != "https":
        parser.error("an HTTPS server origin is required")
    token = os.environ.get("JRM_TEST_TOKEN")
    if not token:
        parser.error("provide a JRM test account token through JRM_TEST_TOKEN")
    config = json.dumps({"upload_inherit": args.inherit_proxy, "download_inherit": args.inherit_proxy})
    from pathlib import Path
    conn = {"id": "benchmark", "url": args.url, "token": token, "timeout": 25, "upload_proxy": None,
            "download_proxy": None, "ca": Path(args.ca).read_text() if args.ca else None,
            "transfer_settings": config}
    with transfer.http(conn) as client:
        info = transfer.response(client.get("server-info")).json()
    conn.update(server_id=info["server_id"], remote_user=info["user"]["id"])
    migrate("client")
    with local() as db:
        # An isolated temporary database stores no token.
        db.execute("INSERT INTO connections(id,name,url,timeout,token) VALUES(%s,%s,%s,%s,%s)",
                   ("benchmark", "Benchmark", args.url, 25, ""))
    import threading
    diagnostics.run(conn, args.size*MIB, args.connections, "configured", threading.Event())
    result = diagnostics.report("benchmark")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["history"]:
        raise SystemExit(1)

if __name__ == "__main__":
    import tempfile
    from pathlib import Path
    from jrmshare import db
    with tempfile.TemporaryDirectory(prefix="jrm-benchmark-") as temp:
        db.DATA = Path(temp)
        main()
