from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from aria2deck.domain.torrents import _Parser
from tests.download_fakes import bencode, make_torrent


def main() -> int:
    rpc_url = os.environ["ARIA2DECK_ARIA2_RPC_URL"]
    secret = os.environ["ARIA2DECK_ARIA2_RPC_SECRET"]
    probe_root = Path(os.environ["ARIA2DECK_PROBE_DIR"])
    probe_root.mkdir(parents=True, exist_ok=True)
    gid = ""

    def call(method: str, *params: object) -> object:
        request = urllib.request.Request(  # noqa: S310
            rpc_url,
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": method,
                    "method": method,
                    "params": [f"token:{secret}", *params],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {error.code}: {detail}") from error
        if "error" in payload:
            raise RuntimeError(payload["error"])
        return payload["result"]

    try:
        with tempfile.TemporaryDirectory(dir=probe_root) as download_dir:
            root = _Parser(
                base64.b64decode(make_torrent([("a.bin", 1024), ("b.bin", 1024)]))
            ).parse()
            root[b"info"][b"piece length"] = 16_384
            root[b"info"][b"pieces"] = b"\0" * 20
            torrent = base64.b64encode(bencode(root)).decode()
            gid = str(
                call(
                    "aria2.addTorrent",
                    torrent,
                    [],
                    {"pause": "true", "dir": download_dir},
                )
            )
            try:
                if call("aria2.changeOption", gid, {"select-file": "1"}) != "OK":
                    return 3
                call("aria2.unpause", gid)
                time.sleep(2)
                options = call("aria2.getOption", gid)
                snapshot = call("aria2.tellStatus", gid, ["files"])
                files = snapshot["files"]
                print(f"select-file={options['select-file']}")
                print(f"files[0].selected={files[0]['selected']}")
                print(f"files[1].selected={files[1]['selected']}")
                if (
                    options["select-file"] != "1"
                    or files[0]["selected"] != "true"
                    or files[1]["selected"] != "false"
                ):
                    return 4
            finally:
                call("aria2.forceRemove", gid)
    except RuntimeError as error:
        print(str(error))
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
