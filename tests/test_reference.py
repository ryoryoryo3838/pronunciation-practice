"""Self-check of the TTS engine choice and its cache keys (no model is loaded)."""

import hashlib
import os
import sys
import tempfile
from pathlib import Path

os.environ["PRON_DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).parent.parent))
import reference  # noqa: E402

text = "Is it ready?"
ok = reference.installed()
assert reference.engine() == (ok[0] if ok else "kokoro")  # nothing chosen yet: first installed engine
# Kokoro keeps the key it had before engines existed, so earlier model readings stay valid.
assert reference.key(text, "kokoro") == hashlib.sha256(f"{reference.VOICE}\n{text}".encode()).hexdigest()[:16]
assert reference.key(text, "qwen3") != reference.key(text, "kokoro")
try:
    reference.set_engine("no-such-engine")
    raise AssertionError("accepted an unknown engine")
except ValueError:
    pass
for name in ok:
    reference.set_engine(name)
    assert reference.engine() == name and reference.key(text) == reference.key(text, name)
# The shared Qwen3 worker's protocol, with a stand-in synthesiser instead of the GPU model.
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

import numpy as np  # noqa: E402

import tts_server  # noqa: E402

reference._synth_local = lambda name, t: (np.zeros(2400, dtype=np.float32), 24000)
srv = tts_server.HTTPServer(("127.0.0.1", 0), tts_server.Handler)
reference.TTS_PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
x, sr = reference._via_worker("Is it ready?")
assert sr == 24000 and len(x) == 2400
try:  # a cross-site form post (not JSON) is refused
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{reference.TTS_PORT}/", data=b"text=hi"))
    raise AssertionError("non-JSON request accepted")
except urllib.error.HTTPError as e:
    assert e.code == 415
srv.shutdown()
print("ok")
