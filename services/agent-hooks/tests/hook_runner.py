"""Run one native hook through the real publisher and hand back what it would have sent."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from clients import get_adapter  # noqa: E402
from core import publisher  # noqa: E402


def published(cli: str, hook: str, payload: dict) -> dict:
    """The one envelope `hook` publishes for `cli`; no broker, hub or real session file is touched."""
    sent: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        adapter = get_adapter(cli)
        adapter.sessions_dir = Path(tmp) / "archive"
        adapter.error_log = Path(tmp) / "errors.log"
        env = {"BB_HOOK_HUB": "off", "BLOODBANK_ENABLED": "true", "BLOODBANK_ASM": "false",
               "BLOODBANK_HOOK_STRICT": "1", "XDG_STATE_HOME": tmp}
        with patch.dict(os.environ, env), \
                patch.object(publisher, "publish_stored", lambda _subject, body, **_: sent.append(json.loads(body))), \
                patch.object(type(adapter), "get_session_path", lambda *_: Path(tmp) / "session.json"), \
                patch.object(sys, "stdin", io.StringIO(json.dumps({"cwd": tmp, **payload}))):
            code = publisher.run(adapter, ["publish.py", hook])
    assert code == 0 and len(sent) == 1, (cli, hook, code, len(sent))
    return sent[0]
