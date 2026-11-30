"""Self-check of the script commands an agent drives through pron.py, against temporary dirs."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
os.environ["PRON_DATA_DIR"] = tempfile.mkdtemp()
os.environ["PRON_SLIDES_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, str(ROOT))
import reference  # noqa: E402


def pron(*args, stdin=None, code=0):
    p = subprocess.run([sys.executable, str(ROOT / "pron.py"), *args], input=stdin, capture_output=True, text=True)
    assert p.returncode == code, (args, p.returncode, p.stdout, p.stderr)
    return json.loads(p.stdout)


(s,) = pron("script", "add", "03-method", "-", "--json", stdin="First, the data. Then the model.\n")["saved"]
assert (s["slide_id"], s["title"], s["lines"], len(s["revision"])) == ("03-method", None, 2, 8)

talk = Path(os.environ["PRON_DATA_DIR"]) / "talk.md"
talk.write_text("# Talk\n\n## 1. Cover（約0:36）\nThank you, chair. Let me begin.\n\n## メモ\n日本語だけ。\n\n"
                "## 2. Outline\nHere is the plan.\n\n## 2. Outline\nAnd again.\n", encoding="utf-8")
saved = pron("script", "add", "--by-headings", str(talk), "--json")["saved"]
assert [(s["slide_id"], s["lines"]) for s in saved] == [("01-cover", 2), ("02-outline", 1), ("02-outline-2", 1)]
# the heading is kept as a note, as the GUI does, so presentation mode can read its target time
assert (Path(os.environ["PRON_SLIDES_DIR"]) / "01-cover.txt").read_text().startswith("# 1. Cover（約0:36）\n")
assert pron("script", "add", "one", str(talk), "--json")["saved"][0]["lines"] == 4  # a file, not split by headings

listed = {s["slide_id"]: s for s in pron("script", "list", "--json")}
assert set(listed) == {"01-cover", "02-outline", "02-outline-2", "03-method", "one"}
assert listed["01-cover"] == {"slide_id": "01-cover", "lines": 2, "reference_ready": 0}
assert pron("script", "show", "03-method", "--json") == {"slide_id": "03-method", "lines": [
    {"line": 1, "text": "First, the data.", "ready": False}, {"line": 2, "text": "Then the model.", "ready": False}]}

assert pron("stage", "01-cover", "--json")["slide_id"] == "01-cover"
assert json.loads((Path(os.environ["PRON_DATA_DIR"]) / "next.json").read_text())["slide_id"] == "01-cover"

assert "error" in pron("script", "add", "bad name", "-", stdin="Hello there.\n", code=1)
assert "error" in pron("script", "add", "x", "-", stdin="日本語だけ。\n", code=1)
assert "error" in pron("script", "add", "-", stdin="Hello there.\n", code=1)  # no name, no --by-headings
for cmd in (["script", "show", "nope"], ["stage", "nope"], ["reference", "nope"]):
    assert "error" in pron(*cmd, code=2)

if reference.available():
    pron("script", "add", "tiny", "-", "--json", stdin="Thank you.\n")
    assert pron("reference", "tiny", "--wait", "--json") == {
        "slide_id": "tiny", "lines": 1, "reference_ready": 1, "status": "ready"}
    assert pron("script", "show", "tiny", "--json")["lines"][0]["ready"] is True
print("ok")
