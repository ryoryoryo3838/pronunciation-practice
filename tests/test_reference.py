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
print("ok")
