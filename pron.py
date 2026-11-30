"""Local practice CLI: record a talk against its script, analyse it, list past runs, manage scripts."""

import argparse
import json
import shutil
import signal
import subprocess
import sys
from datetime import date
from pathlib import Path

import reference
import store


def _register(con, script_path: str, slide: str | None, session: str | None, ext: str = ".wav") -> tuple[str, str, str]:
    script = Path(script_path).read_text(encoding="utf-8")
    slide = slide or Path(script_path).stem
    rid = store.new_id(con, slide)
    audio = rid + ext
    with con:
        con.execute("INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?, 'recording', ?, ?, NULL, NULL)",
                    (rid, session or date.today().isoformat(), slide,
                     store.revision(script), script, audio, store.now(), store.now()))
    return rid, script, audio


def _analyse(con, rid: str, script: str, audio: str):
    import analyze  # heavy imports only when analysing

    store.set_status(con, rid, "analyzing")
    print(f"[{rid}] analysing...", file=sys.stderr)
    try:
        result = analyze.analyze(str(store.DATA / "audio" / audio), script)
    except Exception as e:  # keep the row so the MCP reports a failure instead of an older result
        store.set_status(con, rid, "failed", error=f"{type(e).__name__}: {e}")
        sys.exit(f"[{rid}] analysis failed: {type(e).__name__}: {e}")
    store.set_status(con, rid, "completed", result)
    print(f"[{rid}] done: overall {result['overall']}", file=sys.stderr)
    return result


def start_recording(path: Path) -> subprocess.Popen:
    return subprocess.Popen(["pw-record", "--rate", "48000", "--channels", "1", "--format", "s16", str(path)])


def stop_recording(proc: subprocess.Popen, path: Path) -> bool:
    proc.send_signal(signal.SIGINT)
    proc.wait(timeout=10)
    # pw-record exits 1 on SIGINT even after finalising the file, so judge by the file instead.
    return path.exists() and path.stat().st_size > 44


def cmd_record(a):
    con = store.connect()
    rid, script, audio = _register(con, a.script, a.slide, a.session)
    path = store.DATA / "audio" / audio
    proc = start_recording(path)
    try:
        input(f"● REC [{rid}]  Enter で停止 ")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        ok = stop_recording(proc, path)
    if not ok:
        store.set_status(con, rid, "failed", error=f"pw-record exited with {proc.returncode}")
        sys.exit(f"recording failed (pw-record {proc.returncode})")
    _analyse(con, rid, script, audio)


def cmd_analyze(a):
    """Import an existing audio file, or rerun analysis of a stored recording with --id."""
    con = store.connect()
    if a.id:
        row = con.execute("SELECT script, audio_file FROM recordings WHERE id = ?", (a.id,)).fetchone()
        if row is None:
            sys.exit(f"no recording {a.id}")
        return _analyse(con, a.id, row["script"], row["audio_file"])
    if not (a.audio and a.script):
        sys.exit("give AUDIO and SCRIPT, or --id")
    rid, script, audio = _register(con, a.script, a.slide, a.session, Path(a.audio).suffix)
    shutil.copyfile(a.audio, store.DATA / "audio" / audio)
    _analyse(con, rid, script, audio)


def cmd_list(a):
    for r in store.connect().execute("SELECT id, session_id, status, created_at, error FROM recordings "
                                     "ORDER BY created_at DESC, rowid DESC LIMIT ?", (a.limit,)):
        print(r["id"], r["session_id"], r["status"], r["created_at"], r["error"] or "", sep="\t")


def _out(a, obj, text: str):
    print(json.dumps(obj, ensure_ascii=False) if a.json else text)


def _fail(msg: str, code: int = 1):
    # always JSON, so an agent can read the reason without --json
    print(json.dumps({"error": msg}, ensure_ascii=False))
    sys.exit(code)


def _lines(slide: str) -> list[str]:
    path = store.scripts().get(slide)
    if path is None:
        _fail(f"unknown script {slide!r}; see `pron.py script list`", 2)
    return store.script_lines(path.read_text(encoding="utf-8"))


def _ready(text: str) -> bool:
    return (store.DATA / "reference" / f"{reference.key(text)}.json").exists()


def cmd_script_add(a):
    """Same rules as the GUI's paste dialog: split to sentences (per heading if asked), then save."""
    if not a.by_headings and not a.name:
        _fail("give a script name, or --by-headings")
    try:
        text = sys.stdin.read() if a.source == "-" else Path(a.source).read_text(encoding="utf-8")
    except OSError as e:
        _fail(f"cannot read {a.source}: {e.strerror}")
    parts = store.split_document(text[: store.MAX_SCRIPT_CHARS * 20], a.by_headings)
    if not any(p["lines"] for p in parts):
        _fail("no English sentences found")
    saved, used = [], set()
    for i, p in enumerate(parts, 1):
        sid = store.slug(p["title"], i) if p["title"] else (a.name or "script")
        base, k = sid, 2
        while sid in used:  # two headings may slug alike
            sid, k = f"{base}-{k}", k + 1
        used.add(sid)
        # the heading stays as a note, as in the GUI: presentation mode reads its target time (約0:36 / about 0:36)
        notes = [f"# {' '.join(p['title'].split())}"] if p["title"] else []
        try:
            rev = store.save_script(sid, "\n".join(notes + p["lines"]) + "\n")
        except ValueError as e:
            _fail(f"{sid}: {e}")
        saved.append({"slide_id": sid, "title": p["title"], "lines": len(p["lines"]), "revision": rev})
    _out(a, {"saved": saved}, "\n".join(f"{s['slide_id']}\t{s['lines']} lines" for s in saved))


def cmd_script_list(a):
    out = [{"slide_id": s, "lines": len(lines), "reference_ready": sum(map(_ready, lines))}
           for s in store.scripts() for lines in [_lines(s)]]
    _out(a, out, "\n".join(f"{s['slide_id']}\t{s['reference_ready']}/{s['lines']}" for s in out))


def cmd_script_show(a):
    lines = [{"line": i, "text": t, "ready": _ready(t)} for i, t in enumerate(_lines(a.name), 1)]
    _out(a, {"slide_id": a.name, "lines": lines},
         "\n".join(f"{x['line']}\t{'ready' if x['ready'] else '-'}\t{x['text']}" for x in lines))


def cmd_reference(a):
    lines = _lines(a.name)
    if not reference.available():
        _fail("model readings need `uv sync --extra reference`", 3)
    if not a.wait:  # detach a --wait run so the caller's shell returns at once
        subprocess.Popen([sys.executable, __file__, "reference", a.name, "--wait"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return _out(a, {"slide_id": a.name, "lines": len(lines), "reference_ready": sum(map(_ready, lines)),
                        "status": "generating"}, f"{a.name}: generating in the background")
    import analyze  # heavy imports only when generating

    for i, text in enumerate(lines, 1):
        try:
            analyze.reference_line(text, i)  # cached per sentence: only new or changed lines take time
        except Exception as e:
            _fail(f"line {i}: {type(e).__name__}: {e}", 4)
        print(f"[{a.name}] model reading {i}/{len(lines)}", file=sys.stderr)
    _out(a, {"slide_id": a.name, "lines": len(lines), "reference_ready": sum(map(_ready, lines)), "status": "ready"},
         f"{a.name}: {len(lines)} model readings ready")


def cmd_stage(a):
    _lines(a.name)  # unknown name -> exit 2
    store.stage(a.name)
    _out(a, store.staged(), f"staged {a.name}")


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse's own exit 2 would read as "unknown script"
        self.print_usage(sys.stderr)
        _fail(message)


def main():
    p = _Parser(prog="pron")
    sub = p.add_subparsers(required=True)
    r = sub.add_parser("record", help="record from the default microphone (pw-record) and analyse")
    r.add_argument("script", help="script file: one sentence per line, '#' lines ignored")
    an = sub.add_parser("analyze", help="analyse an existing audio file, or --id to rerun")
    an.add_argument("audio", nargs="?")
    an.add_argument("script", nargs="?")
    an.add_argument("--id")
    for q in (r, an):
        q.add_argument("--slide", help="slide id (default: script file name)")
        q.add_argument("--session", help="practice session id (default: today)")
    ls = sub.add_parser("list")
    ls.add_argument("--limit", type=int, default=20)
    r.set_defaults(f=cmd_record)
    an.set_defaults(f=cmd_analyze)
    ls.set_defaults(f=cmd_list)
    sc = sub.add_parser("script", help="add, list and show talk scripts").add_subparsers(required=True)
    add = sc.add_parser("add", help="save a script, one sentence per line (Markdown accepted)")
    add.add_argument("name", nargs="?", help="script name; with --by-headings only for text before any heading")
    add.add_argument("source", help="text or Markdown file, or - for stdin")
    add.add_argument("--by-headings", action="store_true", help="one script per heading (01-cover, ...)")
    add.set_defaults(f=cmd_script_add)
    sc.add_parser("list").set_defaults(f=cmd_script_list)
    show = sc.add_parser("show")
    show.add_argument("name")
    show.set_defaults(f=cmd_script_show)
    ref = sub.add_parser("reference", help="generate the model readings (TTS) of a script")
    ref.add_argument("name")
    ref.add_argument("--wait", action="store_true", help="block until every line has its model reading")
    ref.set_defaults(f=cmd_reference)
    st = sub.add_parser("stage", help="select a script in the recorder GUI")
    st.add_argument("name")
    st.set_defaults(f=cmd_stage)
    for q in (*sc.choices.values(), ref, st):
        q.add_argument("--json", action="store_true", help="print JSON on stdout")
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
