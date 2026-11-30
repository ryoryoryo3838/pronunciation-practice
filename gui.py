"""Local recorder page in the browser: pick a script, record, review/play/delete takes, play the model reading.

Binds to 127.0.0.1 only. Every request needs a matching Host header and state-changing ones a per-launch
token, so other web pages cannot start recordings or delete takes through the browser.
"""

import functools
import json
import os
import secrets
import struct
import subprocess
import tempfile
import threading
import webbrowser
import zlib
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

import pron
import reference
import store

PORT = int(os.environ.get("PRON_GUI_PORT", "8792"))
def _tailnet_names() -> set[str]:
    """This machine's Tailscale name, so the page also works through `tailscale serve` (HTTPS, tailnet only)."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5).stdout
        name = json.loads(out)["Self"]["DNSName"].rstrip(".")
    except Exception:
        return set()
    return {name, f"{name}:{PORT}"} if name else set()


HOSTS = ({f"127.0.0.1:{PORT}", f"localhost:{PORT}"} | _tailnet_names()
         | {h for h in os.environ.get("PRON_GUI_HOSTS", "").split(",") if h})
# Recordings come from the browser (MediaRecorder): Chrome/Firefox send WebM or Ogg Opus, Safari MP4/AAC.
AUDIO_TYPES = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/aac": ".m4a",
               "audio/wav": ".wav", "audio/x-wav": ".wav"}
MAX_UPLOAD = 100 * 1024 * 1024  # ~1.5 h of 128 kbit/s Opus
TOKEN = secrets.token_urlsafe(24)
state = {"analyzing": None, "message": "", "preparing": set(), "again": set()}
lock = threading.Lock()
ANALYSE = threading.Lock()  # per-part takes of a presentation run arrive back to back: analyse one at a time


def _audio(path):
    """Audio files change in place (a script edit regenerates its model reading under the same URL), so the
    browser must revalidate every time instead of replaying a stale copy."""
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


def _json_error(msg: str, code: int = 400):
    return JSONResponse({"error": msg}, status_code=code)


def _guarded(handler):
    async def wrapped(request):
        if request.headers.get("host") not in HOSTS:
            return _json_error("bad host", 403)
        if request.method == "POST" and not secrets.compare_digest(request.headers.get("x-token", ""), TOKEN):
            return _json_error("bad token", 403)
        return await handler(request)

    return wrapped


def _lines(slide: str) -> list[str]:
    return store.script_lines(store.scripts()[slide].read_text(encoding="utf-8"))


def _prepare(slide: str):
    """Model readings for every line, in the background (cached; the MCP server does the same)."""
    if not reference.available():
        return
    with lock:
        if slide in state["preparing"]:  # a run is in progress: make it go round once more with the new text
            state["again"].add(slide)
            return
        state["preparing"].add(slide)

    def work():
        import analyze

        try:
            while True:
                for i, line in enumerate(_lines(slide), 1):
                    analyze.reference_line(line, i)
                with lock:
                    if slide not in state["again"]:
                        state["preparing"].discard(slide)
                        return
                    state["again"].discard(slide)
        except Exception as e:
            state["message"] = f"お手本の生成に失敗: {e}"
            with lock:
                state["preparing"].discard(slide)
                state["again"].discard(slide)

    threading.Thread(target=work, daemon=True).start()


async def page(request):
    return HTMLResponse(HTML.replace("__TOKEN__", TOKEN).replace("__CACHE__", CACHE))


async def api_state(request):
    scripts = []
    for slide in store.scripts():
        lines = _lines(slide)
        ready = sum((store.DATA / "reference" / f"{reference.key(t)}.json").exists() for t in lines)
        scripts.append({"slide": slide, "lines": len(lines), "reference_ready": ready})
    return JSONResponse({
        "scripts": scripts,
        "reference_available": reference.available(),
        "tts": {"engine": reference.engine(), "installed": reference.installed()},
        "analyzing": state["analyzing"],
        "message": state["message"],
        "staged": store.staged(),
    })


async def api_history(request):
    if not store.DB.exists():
        return JSONResponse([])
    con = store.connect(readonly=True)
    rows = con.execute("SELECT id, slide_id, status, created_at, result, error FROM recordings "
                       "ORDER BY created_at DESC, rowid DESC LIMIT 200").fetchall()
    con.close()
    out = []
    for r in rows:
        res = json.loads(r["result"]) if r["result"] else None
        out.append({"id": r["id"], "slide": r["slide_id"], "status": r["status"], "created_at": r["created_at"],
                    "overall": res and res["overall"], "duration_ms": res and res["duration_ms"], "error": r["error"]})
    return JSONResponse(out)


async def api_prepare(request):
    slide = (await request.json()).get("slide")
    if slide not in store.scripts():
        return _json_error("unknown script")
    _prepare(slide)
    return JSONResponse({"ok": True})


async def _upload(request) -> tuple[bytes, str]:
    """The recorded audio sent as the raw request body; returns (bytes, file extension)."""
    ext = AUDIO_TYPES.get(request.headers.get("content-type", "").split(";")[0].strip().lower())
    if ext is None:
        raise ValueError("この形式の音声は受け付けていません")
    if int(request.headers.get("content-length") or 0) > MAX_UPLOAD:
        raise ValueError("録音が長すぎます")
    body = await request.body()
    if not body or len(body) > MAX_UPLOAD:
        raise ValueError("録音が空か、長すぎます")
    return body, ext


async def api_take(request):
    """A whole take recorded in the browser: store it as a recording of the chosen script and analyse it."""
    slide = request.query_params.get("slide")
    if slide not in store.scripts():
        return _json_error("unknown script")
    try:
        body, ext = await _upload(request)
    except ValueError as e:
        return _json_error(str(e))
    con = store.connect()
    rid, script, audio = pron._register(con, str(store.scripts()[slide]), None, None, ext)
    con.close()
    (store.DATA / "audio" / audio).write_bytes(body)

    state["analyzing"], state["message"] = rid, ""  # set before replying so the page sees no idle gap

    def work():
        con = store.connect()  # sqlite connections stay in the thread that made them
        try:
            with ANALYSE:
                pron._analyse(con, rid, script, audio)
            state["message"] = f"{rid} の解析が終わりました"
        except (Exception, SystemExit) as e:
            state["message"] = f"解析に失敗: {e}"
        finally:
            if state["analyzing"] == rid:  # a later take may still be queued behind this one
                state["analyzing"] = None

    threading.Thread(target=work, daemon=True).start()
    _prepare(slide)
    return JSONResponse({"id": rid})


async def api_delete(request):
    rid = (await request.json()).get("id")
    if rid == state["analyzing"]:
        return _json_error("この録音は処理中です", 409)
    con = store.connect()
    ok = store.delete(con, rid)
    con.close()
    return JSONResponse({"ok": ok}) if ok else _json_error("not found", 404)


async def audio(request):
    if not store.DB.exists():
        return _json_error("not found", 404)
    con = store.connect(readonly=True)
    row = con.execute("SELECT audio_file FROM recordings WHERE id = ?", (request.path_params["rid"],)).fetchone()
    con.close()
    path = row and store.DATA / "audio" / row["audio_file"]
    return _audio(path) if path and path.exists() else _json_error("not found", 404)


async def model_audio(request):
    slide, line = request.path_params["slide"], request.path_params["line"]
    if slide not in store.scripts() or not 1 <= line <= len(_lines(slide)):
        return _json_error("not found", 404)
    path = store.DATA / "reference" / f"{reference.key(_lines(slide)[line - 1])}.wav"
    return _audio(path) if path.exists() else _json_error("not ready", 404)


def _recording(rid: str):
    if not store.DB.exists():
        return None
    con = store.connect(readonly=True)
    row = con.execute("SELECT script, status, result, created_at FROM recordings WHERE id = ?", (rid,)).fetchone()
    con.close()
    return row


FLAG = 0.5  # same bar as the MCP's flagged_words
WITHHELD = ("not in dictionary", "model reading disagrees")


def advice_ja(c: dict) -> str | None:
    """Japanese advice built from Pronunciada's structured coaching item (its own tips are English only)."""
    k, w = c["kind"], c.get("word")
    sec = lambda v: f"{(v or 0):.1f} 秒"  # noqa: E731
    if k == "substitution":
        heard = f"/{c['heard']}/ に聞こえた" if c.get("heard") else "はっきり聞き取れなかった"
        return f"「{w}」の /{c['expected']}/ が {heard}"
    if k == "missing":
        return f"「{w}」の /{c['expected']}/ が抜けて聞こえた"
    if k == "missing_word":
        return f"「{w}」が聞こえなかった（言い換えや言い淀みかもしれない）"
    if k == "stress":
        heard = f"。第 {c['heard'] + 1} 音節に強勢があるように聞こえた" if c.get("heard") is not None else "が弱かった"
        return f"「{w}」は第 {c['expected'] + 1} 音節に強勢を置く{heard}"
    if k == "length":
        return f"「{w}」の /{c.get('expected')}/ の長さがずれた"
    if k == "extra_speech":
        return f"原稿にない発話 /{c.get('heard')}/ があった"
    if k == "long_pause":
        return f"「{w}」のあとで {sec(c.get('duration'))}止まった（長め）"
    if k == "pause_mid_phrase":
        return f"「{w}」のあと、句の途中で {sec(c.get('duration'))}止まった"
    if k == "rushed_punctuation":
        return f"「{w}」のあとの句読点で、ほとんど間を取らなかった"
    if k == "flat_pitch":
        return f"抑揚が平板（音域 {c.get('pitch_range_st') or 0:.1f} 半音）"
    if k == "slow":
        return "話す速さがゆっくりめ"
    if k == "fast":
        return "話す速さが速め"
    return None  # mispronounced_word only repeats its sound-level items


def _pieces(w: dict) -> tuple[list, list]:
    """Expected and heard IPA phone by phone as [text, flagged], so single sounds can turn red."""
    exp, heard, i, ipa = [], [], 0, w["expected_ipa"] or ""
    stress_bad = w["estimated_stress_syllable"] is not None
    for p in w["phones"]:
        while i < len(ipa) and ipa[i] in "ˈˌ":
            exp.append([ipa[i], stress_bad and ipa[i] == "ˈ"])
            i += 1
        i += len(p["ipa"])
        bad = p["prob"] is not None and p["prob"] < FLAG
        exp.append([p["ipa"], bad])
        heard.append([p["heard"] or "∅", bad])
    return exp, heard


def _view_line(ln: dict) -> dict:
    """One analysed line as the analysis view draws it (also used for single-sentence retakes)."""
    words, held = [], set()
    for k, w in enumerate(ln["words"]):
        withheld = any(x.startswith(WITHHELD) for x in w["warnings"])
        if withheld:
            held.add(k)
        ref = w.get("reference") or {}
        exp, heard = _pieces(w)
        words.append({
            "w": w["word"], "s": w["start_ms"], "e": w["end_ms"], "prob": w["prob"], "omitted": w["omitted"],
            "withheld": withheld, "oov": any(x.startswith("not in dictionary") for x in w["warnings"]),
            "exp": exp, "heard": heard, "tts": ref.get("tts_ipa"),
            "stress": (f"{w['expected_stress_syllable']}→{w['estimated_stress_syllable']}"
                       if w["estimated_stress_syllable"] is not None else None),
            "contour": w.get("contour_rel") or [], "ref_contour": ref.get("contour_rel") or [],
            "ref_s": ref.get("start_ms"), "ref_e": ref.get("end_ms"),
        })
    coach = [c for c in ln["coaching"] if c.get("word_index") not in held]
    advice, seen = [], set()
    for c in coach:  # already ranked by Pronunciada; keep the first of each (kind, word, sound)
        key = (c["kind"], c.get("word_index"), c.get("expected"))
        if key not in seen and (t := advice_ja(c)):
            seen.add(key)
            advice.append({"text": t, "kind": c["kind"], "start_ms": c.get("start_ms")})
    it, ref = ln["intonation"], ln.get("reference") or {}
    return {
        "line": ln["line"], "text": ln["text"], "key": reference.key(ln["text"], _take_engine(ln)),
        "s": ln["start_ms"], "e": ln["end_ms"],
        "total": ln["scores"].get("total"), "words": words, "advice": advice,
        "flat": any(c["kind"] == "flat_pitch" for c in coach),
        "pauses": ln["delivery"]["pauses"],
        "bad_pauses": sorted({c["word_index"] for c in coach
                              if c["kind"] in ("long_pause", "pause_mid_phrase", "rushed_punctuation")}),
        "final": [it["final_contour"], it["final_movement_st"]],
        "ref_final": [ref.get("final_contour"), ref.get("final_movement_st")],
    }


async def api_model(request):
    """The model reading of every sentence of a script, shaped like an analysis line (pitch, IPA, word times).
    Reads only what is cached; sentences still being generated come back with ready = false."""
    slide = request.path_params["slide"]
    if slide not in store.scripts():
        return _json_error("not found", 404)
    lines = []
    for i, text in enumerate(_lines(slide), 1):
        path = store.DATA / "reference" / f"{reference.key(text)}.json"
        if not path.exists():
            lines.append({"line": i, "text": text, "key": reference.key(text), "ready": False})
            continue
        ref = json.loads(path.read_text(encoding="utf-8"))
        words = [{
            "w": w["word"], "s": w["start_ms"], "e": w["end_ms"], "prob": 1, "omitted": False, "withheld": False,
            "oov": any(x.startswith("not in dictionary") for x in w.get("warnings", [])),
            # dictionary IPA above, what the TTS itself was told to say below
            "exp": [[w["expected_ipa"] or "", False]], "heard": [[w.get("tts_ipa") or w["heard_ipa"] or "", False]],
            "tts": w.get("tts_ipa"), "stress": None, "contour": w.get("contour_rel") or [], "ref_contour": [],
        } for w in ref["words"]]
        lines.append({"line": i, "text": text, "key": reference.key(text), "ready": True, "words": words,
                      "pauses": ref.get("pauses", []), "bad_pauses": [], "flat": False, "advice": [],
                      "final": [ref.get("final_contour"), ref.get("final_movement_st")],
                      "s": words[0]["s"] if words else 0, "e": words[-1]["e"] if words else 0})
    return JSONResponse({"slide": slide, "voice": reference.label(), "lines": lines})


async def api_analysis(request):
    """Everything the analysis view draws for one take: per line, per word, model reading alongside."""
    row = _recording(request.path_params["rid"])
    if row is None or not row["result"]:
        return _json_error("not analysed", 404)
    res = json.loads(row["result"])
    return JSONResponse({"overall": res["overall"], "lines": [_view_line(ln) for ln in res["lines"]],
                         "model": reference.available()})


# ---- single-sentence retakes: scored on the spot, never stored (only the latest WAV lives in /tmp)
def _drop_retake_file():
    if state.get("retake_file"):
        Path(state["retake_file"]).unlink(missing_ok=True)
        state["retake_file"] = None


def _score_retake(path: str, text: str, line: int) -> dict:
    import analyze

    x = analyze.load_audio(path)
    if len(x) < analyze.SR * 0.3 or float(abs(x).max()) < 1e-4:
        raise ValueError("無音でした。マイクを確認してください")
    seg = analyze._score_line(x, text, 0.0, line)
    if (seg["audio"] or {}).get("retry_recommended") or (seg["completeness"] or 0) < analyze.MIN_COMPLETENESS:
        raise ValueError(f"原稿の文と合いませんでした（聞き取れた語の割合 {seg['completeness']}）")
    if reference.available():
        analyze._attach_references([seg])
    return seg


async def api_retake(request):
    """One sentence re-recorded in the browser: scored on the spot; only the latest file is kept, in /tmp."""
    row, line = _recording(request.query_params.get("rid", "")), request.query_params.get("line", "")
    lines = store.script_lines(row["script"]) if row else []
    if not line.isdigit() or not 1 <= int(line) <= len(lines):
        return _json_error("not found", 404)
    try:
        body, ext = await _upload(request)
    except ValueError as e:
        return _json_error(str(e))
    with lock:
        _drop_retake_file()
        fd, path = tempfile.mkstemp(prefix="pron-retake-", suffix=ext)
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        state["retake_file"] = path
    try:
        seg = await run_in_threadpool(_score_retake, path, lines[int(line) - 1], int(line))
    except Exception as e:
        _drop_retake_file()
        return _json_error(str(e))
    state["retake_n"] = state.get("retake_n", 0) + 1
    return JSONResponse({"line": _view_line(seg), "n": state["retake_n"]})


async def retake_audio(request):
    path = state.get("retake_file")
    return _audio(path) if path and Path(path).exists() else _json_error("not found", 404)


def _take_engine(ln: dict) -> str:
    """The TTS a take was analysed with, so its model reading matches the pitch drawn for it."""
    return (ln.get("reference") or {}).get("engine", "kokoro")  # takes from before engines existed: Kokoro


async def api_tts(request):
    try:
        reference.set_engine(str((await request.json()).get("engine")))
    except ValueError as e:
        return _json_error(str(e))
    return JSONResponse({"engine": reference.engine()})


async def model_for_recording(request):
    """The model reading of line N of the script exactly as it was when this take was recorded."""
    row, line = _recording(request.path_params["rid"]), request.path_params["line"]
    if row is None or not reference.available():
        return _json_error("not found", 404)
    lines = store.script_lines(row["script"])
    if not 1 <= line <= len(lines):
        return _json_error("not found", 404)
    result = json.loads(row["result"]) if row["result"] else {"lines": []}
    eng = next((_take_engine(ln) for ln in result["lines"] if ln["line"] == line), reference.engine())
    if eng not in reference.installed():
        return _json_error("not installed", 404)
    return _audio(await run_in_threadpool(reference.line_audio, lines[line - 1], eng))


async def api_script_preview(request):
    """Paste or file -> proposed scripts (one sentence per line), split by headings if asked."""
    body = await request.json()
    text = str(body.get("text", ""))[: store.MAX_SCRIPT_CHARS * 20]
    parts = store.split_document(text, bool(body.get("by_headings")))
    out, used = [], set()
    for i, p in enumerate(parts, 1):
        sid = store.slug(p["title"], i) if p["title"] else (body.get("name") or "script")
        base, k = sid, 2
        while sid in used:  # two headings may slug alike
            sid, k = f"{base}-{k}", k + 1
        used.add(sid)
        out.append({"title": p["title"], "slide_id": sid, "lines": p["lines"], "exists": sid in store.scripts()})
    return JSONResponse({"parts": out, "has_headings": any(ln.lstrip().startswith("#") for ln in text.splitlines())})


async def api_script_save(request):
    saved = []
    for p in (await request.json()).get("parts", []):
        # a line edited into two sentences becomes two lines (one model reading each)
        lines = store.script_lines(store.one_sentence_per_line("\n".join(str(x).strip() for x in p.get("lines", []))))
        # the heading stays as a note: presentation mode reads a target time like 「（約0:36）」 from it
        notes = [f"# {' '.join(str(p['title']).split())}"] if p.get("title") else []
        try:
            store.save_script(str(p.get("slide_id", "")), "\n".join(notes + lines) + "\n")
        except ValueError as e:
            return _json_error(f"{p.get('slide_id')}: {e}")
        saved.append(p["slide_id"])
        _prepare(p["slide_id"])
    return JSONResponse({"saved": saved})


async def api_script_edit(request):
    """Edited prose for one script -> one sentence per line; '#' notes already in the file are kept."""
    body = await request.json()
    slide, text = str(body.get("slide_id", "")), str(body.get("text", ""))
    if slide not in store.scripts():
        return _json_error("not found", 404)
    notes = [ln for ln in store.scripts()[slide].read_text(encoding="utf-8").splitlines() if ln.lstrip().startswith("#")]
    lines = store.split_sentences(text)
    try:
        store.save_script(slide, "\n".join(notes + lines) + "\n")
    except ValueError as e:
        return _json_error(str(e))
    _prepare(slide)
    return JSONResponse({"lines": len(lines)})


async def api_script_get(request):
    slide = request.path_params["slide"]
    if slide not in store.scripts():
        return _json_error("not found", 404)
    text = store.scripts()[slide].read_text(encoding="utf-8")
    return JSONResponse({"slide_id": slide, "text": text, "lines": [
        {"text": t, "key": reference.key(t), "ready": (store.DATA / "reference" / f"{reference.key(t)}.json").exists()}
        for t in store.script_lines(text)]})


# ---- presentation mode: the talk's slide PDF (shown with the vendored pdf.js) and a page -> script mapping
PDFJS = Path(__file__).parent / "vendor" / "pdfjs"
MAX_PDF = 200 * 1024 * 1024


def _deck_pages(name: str) -> dict:
    """Overrides of the default mapping (page n -> the script named 'nn-...'): {"3": "", "5": "04-results"}."""
    path = store.SLIDES / f"{name}.deck.json"
    return json.loads(path.read_text(encoding="utf-8")).get("pages", {}) if path.exists() else {}


async def pdfjs(request):
    name = request.path_params["file"]
    if name not in ("pdf.min.mjs", "pdf.worker.min.mjs"):
        return _json_error("not found", 404)
    return FileResponse(PDFJS / name, media_type="text/javascript")


async def api_decks(request):
    decks = sorted(store.SLIDES.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
    return JSONResponse([{"name": p.stem, "pages": _deck_pages(p.stem)} for p in decks
                         if store.SLIDE_ID.fullmatch(p.stem)])


async def api_deck_upload(request):
    name = request.query_params.get("name", "")
    if not store.SLIDE_ID.fullmatch(name):
        return _json_error("名前は英数字と - _ だけにしてください")
    if int(request.headers.get("content-length") or 0) > MAX_PDF:
        return _json_error("PDF が大きすぎます")
    body = await request.body()
    if not body.startswith(b"%PDF-") or len(body) > MAX_PDF:
        return _json_error("PDF ではないか、大きすぎます")
    store.SLIDES.mkdir(parents=True, exist_ok=True)
    tmp = store.SLIDES / f".{name}.{os.getpid()}.pdf.tmp"
    tmp.write_bytes(body)
    tmp.replace(store.SLIDES / f"{name}.pdf")
    return JSONResponse({"name": name})


async def deck_pdf(request):
    name = request.path_params["name"]
    path = store.SLIDES / f"{name}.pdf"
    if not store.SLIDE_ID.fullmatch(name) or not path.exists():
        return _json_error("not found", 404)
    return FileResponse(path, media_type="application/pdf", headers={"Cache-Control": "no-cache"})


async def api_deck_map(request):
    body = await request.json()
    name, pages = str(body.get("name", "")), body.get("pages")
    if not store.SLIDE_ID.fullmatch(name) or not (store.SLIDES / f"{name}.pdf").exists():
        return _json_error("not found", 404)
    known = store.scripts()
    if not isinstance(pages, dict) or not all(k.isdigit() and isinstance(v, str) and (v == "" or v in known) for k, v in pages.items()):
        return _json_error("頁と原稿の対応が正しくありません")
    (store.SLIDES / f"{name}.deck.json").write_text(json.dumps({"pages": pages}, ensure_ascii=False, indent=1),
                                                    encoding="utf-8")
    return JSONResponse({"ok": True})


# ---- offline (PWA): a service worker caches the page and what it reads; takes recorded offline wait in IndexedDB
async def api_token(request):
    """The page cached for offline use carries an old launch's token: it asks for the current one before posting.
    Readable only by this origin (same Host check, no CORS), just like the token embedded in the page."""
    return JSONResponse({"token": TOKEN}, headers={"Cache-Control": "no-store"})


async def service_worker(request):
    return Response(SW.replace("__CACHE__", CACHE), media_type="text/javascript", headers={"Cache-Control": "no-cache"})


async def manifest(request):
    return JSONResponse({"name": "発音練習", "short_name": "発音練習", "start_url": "/", "scope": "/",
                         "display": "standalone", "background_color": "#f6f5f2", "theme_color": "#f6f5f2",
                         "icons": [{"src": f"/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"}
                                   for n in (192, 512)]}, media_type="application/manifest+json")


@functools.cache
def _icon_png(n: int) -> bytes:
    """The record button as an app icon (red dot on the page colour), drawn row by row: no image files to ship."""
    bg, red, r = b"\xf6\xf5\xf2", b"\xe5\x48\x3f", n * 0.3
    rows = []
    for y in range(n):
        d = r * r - (y + 0.5 - n / 2) ** 2
        half = round(d ** 0.5) if d > 0 else 0
        rows.append(b"\0" + bg * (n // 2 - half) + red * (2 * half) + bg * (n - n // 2 - half))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))  # noqa: E731
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


async def icon(request):
    n = request.path_params["n"]
    if n not in (180, 192, 512):
        return _json_error("not found", 404)
    return Response(_icon_png(n), media_type="image/png", headers={"Cache-Control": "max-age=86400"})


app = Starlette(routes=[
    Route("/", _guarded(page)),
    Route("/api/state", _guarded(api_state)),
    Route("/api/history", _guarded(api_history)),
    Route("/api/prepare", _guarded(api_prepare), methods=["POST"]),
    Route("/api/takes", _guarded(api_take), methods=["POST"]),
    Route("/api/delete", _guarded(api_delete), methods=["POST"]),
    Route("/audio/{rid}", _guarded(audio)),
    Route("/model/{slide}/{line:int}", _guarded(model_audio)),
    Route("/api/analysis/{rid}", _guarded(api_analysis)),
    Route("/api/model/{slide}", _guarded(api_model)),
    Route("/api/tts", _guarded(api_tts), methods=["POST"]),
    Route("/api/retake", _guarded(api_retake), methods=["POST"]),
    Route("/retake-audio", _guarded(retake_audio)),
    Route("/api/scripts/preview", _guarded(api_script_preview), methods=["POST"]),
    Route("/api/scripts/save", _guarded(api_script_save), methods=["POST"]),
    Route("/api/scripts/edit", _guarded(api_script_edit), methods=["POST"]),
    Route("/api/scripts/{slide}", _guarded(api_script_get)),
    Route("/model-for/{rid}/{line:int}", _guarded(model_for_recording)),
    Route("/pdfjs/{file}", _guarded(pdfjs)),
    Route("/api/decks", _guarded(api_decks)),
    Route("/api/decks/upload", _guarded(api_deck_upload), methods=["POST"]),
    Route("/api/decks/map", _guarded(api_deck_map), methods=["POST"]),
    Route("/deck/{name}", _guarded(deck_pdf)),
    Route("/api/token", _guarded(api_token)),
    Route("/sw.js", _guarded(service_worker)),
    Route("/manifest.webmanifest", _guarded(manifest)),
    Route("/icon-{n:int}.png", _guarded(icon)),
])

HTML = r"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>発音練習レコーダー</title>
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icon-180.png">
<meta name="theme-color" content="#f6f5f2"><meta name="apple-mobile-web-app-capable" content="yes">
<style>
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1d1f;--sub:#6e6e73;--line:#e6e4df;--red:#e5483f;--red2:#c4302b;
--ok:#2e8b57;--warn:#c77700;--shadow:0 1px 2px rgba(0,0,0,.04),0 8px 24px rgba(0,0,0,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#161618;--card:#212124;--ink:#f2f2f4;--sub:#9a9aa1;--line:#323236;
--red:#ff5a50;--red2:#ff6b62;--ok:#4cc38a;--warn:#f0a020;--shadow:0 1px 2px rgba(0,0,0,.3),0 8px 24px rgba(0,0,0,.35)}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 "Noto Sans CJK JP","Noto Sans JP",system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:32px 16px 48px}
h1{font-size:20px;font-weight:700;margin:0 0 4px;letter-spacing:.02em}
.lead{color:var(--sub);margin:0 0 24px;font-size:13px}
.card{background:var(--card);border-radius:18px;box-shadow:var(--shadow);padding:24px;margin-bottom:20px}
.row{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
#tts{flex:0 1 auto;min-width:0;font-size:13px;padding:6px 8px}
select{flex:1;min-width:200px;font:inherit;padding:10px 12px;border-radius:12px;border:1px solid var(--line);
background:var(--card);color:var(--ink)}
.pill{font-size:12px;color:var(--sub);background:var(--bg);border-radius:999px;padding:4px 10px;white-space:nowrap}
.pill.ok{color:var(--ok)}.pill.gpt{color:var(--ink);background:color-mix(in srgb,#10a37f 16%,transparent)}
.stage{display:flex;flex-direction:column;align-items:center;padding:20px 0 4px}
.rec{width:120px;height:120px;border-radius:50%;border:6px solid color-mix(in srgb,var(--red) 22%,transparent);
background:var(--card);display:grid;place-items:center;cursor:pointer;transition:transform .15s,border-color .2s}
.rec:hover{transform:scale(1.04)}.rec:active{transform:scale(.97)}
.rec .dot{width:64px;height:64px;border-radius:50%;background:var(--red);transition:all .25s}
.rec.on{border-color:var(--red);animation:pulse 1.6s infinite}
.rec.on .dot{width:40px;height:40px;border-radius:9px;background:var(--red2)}
.rec:disabled{opacity:.45;cursor:default;transform:none}
.rec:focus-visible,button:focus-visible,select:focus-visible{outline:3px solid color-mix(in srgb,var(--red) 50%,transparent);outline-offset:3px}
@keyframes pulse{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--red) 45%,transparent)}
70%{box-shadow:0 0 0 18px transparent}100%{box-shadow:0 0 0 0 transparent}}
.timer{font-size:34px;font-weight:300;font-variant-numeric:tabular-nums;margin-top:14px;letter-spacing:.04em}
.hint{color:var(--sub);font-size:13px;min-height:1.6em;text-align:center}
button.ghost{font:inherit;font-size:14px;border:1px solid var(--line);background:transparent;color:var(--ink);
padding:8px 14px;border-radius:12px;cursor:pointer}
button.ghost:hover{background:var(--bg)}button.ghost:disabled{opacity:.4;cursor:default}
.scores{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:18px;width:100%}
.score{background:var(--bg);border-radius:12px;padding:10px;text-align:center}
.score b{display:block;font-size:22px;font-weight:600;font-variant-numeric:tabular-nums}
.score span{font-size:12px;color:var(--sub)}
h2{font-size:15px;margin:0 0 12px}
table{width:100%;border-collapse:collapse;font-size:14px}
td{padding:10px 6px;border-top:1px solid var(--line);vertical-align:middle}
td.num{font-variant-numeric:tabular-nums;text-align:right;font-weight:600}
.st{font-size:12px;border-radius:999px;padding:2px 8px;background:var(--bg);color:var(--sub);white-space:nowrap}
td.nw{white-space:nowrap}
.st.completed{color:var(--ok)}.st.failed{color:var(--red2)}.st.analyzing,.st.recording{color:var(--warn)}
.icon{border:0;background:transparent;color:var(--sub);cursor:pointer;font-size:15px;padding:4px 8px;border-radius:8px}
.icon:hover{background:var(--bg);color:var(--ink)}.icon.del:hover{color:var(--red2)}
.empty{color:var(--sub);text-align:center;padding:16px}
.chip{font:inherit;font-size:12px;border:1px solid var(--line);background:var(--card);color:var(--ink);
border-radius:999px;padding:4px 11px;cursor:pointer;white-space:nowrap}.chip:hover{border-color:var(--sub)}
.chip:disabled{opacity:.4;cursor:default}.chip.on{background:var(--ink);color:var(--card);border-color:var(--ink)}
.top{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px}
.top h1{margin:0;flex:1}
.seg{display:inline-flex;gap:4px;background:var(--card);border-radius:999px;padding:3px;box-shadow:var(--shadow)}
.seg .chip{border:0}
.seg-label{font-size:12px;color:var(--sub)}
.segwrap{display:inline-flex;gap:8px;align-items:center;flex-wrap:wrap}
.legend{font-size:12px;color:var(--sub);margin:0 0 16px;line-height:1.8}
.legend i{font-style:normal;padding:0 2px}
.ln-head{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;margin-bottom:6px}
.ln-head .n{color:var(--sub);font-variant-numeric:tabular-nums}
.ln-head .txt{flex:1;min-width:200px;font-weight:600}
.ln-head .sc{font-weight:700;font-variant-numeric:tabular-nums}
.ln-meta{font-size:12px;color:var(--sub);margin-bottom:10px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.words{display:flex;flex-wrap:wrap;gap:6px 4px;align-items:flex-start}
.wd{font:inherit;color:inherit;border:0;background:transparent;border-radius:10px;padding:4px 6px;cursor:pointer;
text-align:left;display:flex;flex-direction:column;min-width:34px}
.wd:hover{background:var(--bg)}.wd[data-playing]{background:color-mix(in srgb,#2f6fde 14%,transparent)}
.wd svg{width:0;min-width:100%;height:56px;display:block;overflow:visible;margin-bottom:2px}
.wd .t{font-size:17px;font-weight:600;line-height:1.3}.wd.bad .t{color:var(--red2)}.wd.oov .t,.wd.held .t{color:var(--sub)}
.wd .x{font:14px/1.35 "DejaVu Sans","Noto Sans",sans-serif;white-space:nowrap}
.wd .h{color:var(--sub)}.wd .r{color:var(--red2);font-weight:700}
.wd .note{font-size:11px;color:var(--red2);white-space:nowrap}.wd.oov .note,.wd.held .note{color:var(--sub)}
.pz{align-self:center;font-size:11px;color:var(--sub);padding:0 2px}.pz.bad{color:var(--red2);font-weight:700}
.adv{margin:12px 0 0;padding:0;list-style:none;font-size:13px}
.adv li{padding:6px 0 6px 18px;position:relative;border-top:1px dashed var(--line)}
.adv li:before{content:"";position:absolute;left:4px;top:13px;width:6px;height:6px;border-radius:50%;background:var(--red)}
.adv li.info:before{background:var(--sub)}
.ok-line{font-size:13px;color:var(--ok);margin-top:10px}
dialog{border:0;border-radius:18px;padding:0;background:var(--card);color:var(--ink);box-shadow:var(--shadow);
width:min(720px,calc(100vw - 32px));max-height:calc(100vh - 32px)}dialog::backdrop{background:rgba(0,0,0,.35)}
.dlg{padding:22px 22px 0;display:flex;flex-direction:column;max-height:calc(100vh - 32px)}.dlg h2{font-size:17px}
#pv{overflow:auto;flex:1;min-height:0}
.dlg-foot{position:sticky;bottom:0;background:var(--card);padding:12px 0 18px;border-top:1px solid var(--line)}
textarea,#name{width:100%;font:14px/1.5 inherit;font-family:inherit;padding:10px 12px;border-radius:12px;
border:1px solid var(--line);background:var(--bg);color:var(--ink)}textarea.drop{outline:2px dashed var(--red)}
#name{flex:1;min-width:200px;width:auto}.chk{font-size:13px;display:flex;gap:6px;align-items:center}
.part{border-top:1px solid var(--line);padding:8px 0;font-size:13px}
.part .row{gap:8px}.part input[type=text]{font:inherit;font-size:13px;padding:4px 8px;border-radius:8px;
border:1px solid var(--line);background:var(--bg);color:var(--ink);width:220px}
.part ol{margin:6px 0 0;padding-left:22px;color:var(--sub);max-height:160px;overflow:auto}
.part .warn{color:var(--warn);font-size:12px}
button.primary,button.primary:hover{background:var(--ink);color:var(--card);border-color:var(--ink)}
button.primary:hover{opacity:.85}
.sc{outline:0;border-radius:12px;padding:10px 12px;line-height:1.8;white-space:pre-wrap}
.sc.editing{background:var(--bg);cursor:text;box-shadow:0 0 0 2px color-mix(in srgb,#2f6fde 40%,transparent)}
.sc{font-size:calc(15px*var(--sc,1))}.sc.big{font-size:calc(24px*var(--sc,1));line-height:1.7;font-weight:500}
.zoom{display:inline-flex;gap:4px}.zm{padding:4px 10px!important;font-size:13px!important;min-width:40px}
.chip.retake{color:var(--red2);border-color:color-mix(in srgb,var(--red) 35%,var(--line))}
.chip.retake.on{background:var(--red);color:#fff;border-color:var(--red);animation:pulse 1.6s infinite}
.rt{margin-top:14px;padding:14px;border-radius:14px;background:var(--bg)}
.rt .wd:hover{background:var(--card)}
.rt-head{display:flex;gap:10px;align-items:baseline;margin-bottom:8px;flex-wrap:wrap}
.rt-head .trail{color:var(--sub);font-size:13px;font-variant-numeric:tabular-nums;flex:1}
.delta{font-weight:700;font-variant-numeric:tabular-nums}.delta.up{color:var(--ok)}.delta.down{color:var(--red2)}
details.more summary{font-size:12px;color:var(--sub);cursor:pointer;padding:6px 0 0 4px}
details.more .adv{margin-top:4px}
polyline.me{stroke:#2f6fde;stroke-width:2.5;stroke-linejoin:round;stroke-linecap:round}
polyline.flat{stroke:var(--red2);stroke-width:2.5;stroke-linejoin:round;stroke-linecap:round}
polyline.refc{stroke:var(--sub);stroke-width:2;stroke-dasharray:4 3}
line.mid{stroke:var(--line);stroke-width:1}
.icon.an{font-size:12px;border:1px solid var(--line);border-radius:999px;padding:3px 10px}.icon.an:disabled{opacity:.35;cursor:default}
.err{color:var(--red2);font-size:12px}
main:has(#present:not([hidden])){max-width:1180px}
.pm-bar{display:flex;gap:18px;align-items:center;flex-wrap:wrap;padding:14px 18px}
.rec.small{width:64px;height:64px;border-width:4px}.rec.small .dot{width:32px;height:32px}
.rec.small.on .dot{width:22px;height:22px;border-radius:6px}
.pm-t{display:flex;flex-direction:column;align-items:center;min-width:64px}
.pm-t b{font-size:26px;font-weight:300;font-variant-numeric:tabular-nums;line-height:1.2}.pm-t span{font-size:12px;color:var(--sub)}
.pm-t.over b{color:var(--red2);font-weight:600}
.pm-bar .hint{flex:1;min-width:180px;text-align:left}
.pm-grid{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);gap:20px;align-items:start;margin-bottom:20px}
.pm-stage{position:relative;background:var(--card);border-radius:18px;box-shadow:var(--shadow);overflow:hidden;cursor:pointer;
display:grid;place-items:center;min-height:180px;user-select:none;-webkit-user-select:none;touch-action:manipulation}
.pm-stage canvas{display:block;max-width:100%}
.pm-empty{color:var(--sub);font-size:13px;padding:24px;text-align:center}
.pm-nav{position:absolute;top:50%;transform:translateY(-50%);font-size:22px;width:36px;height:56px;border-radius:10px;
border:0;background:color-mix(in srgb,var(--card) 75%,transparent);color:var(--ink);cursor:pointer;opacity:.7}
.pm-nav:hover{opacity:1}.pm-nav.prev{left:6px}.pm-nav.next{right:6px}
.mv-bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.mv-line.now{box-shadow:0 0 0 3px color-mix(in srgb,#2f6fde 45%,transparent),var(--shadow)}
#pm-text span.now{background:color-mix(in srgb,#2f6fde 18%,transparent);border-radius:6px}
.pm-script{margin:0}.pm-script .sc{padding:6px 0 0}.pm-script .sc.none{color:var(--sub);font-size:16px}
.pm-map{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:8px 16px;margin-top:8px}
.pm-map label{display:flex;gap:8px;align-items:center;font-size:13px}.pm-map label span{min-width:2.2em;color:var(--sub);text-align:right}
.pm-map select{min-width:0;padding:6px 8px;font-size:13px}
.pm-sum td.over{color:var(--red2);font-weight:600}
.offbar{position:sticky;top:0;z-index:5;margin:0 0 16px;padding:8px 14px;border-radius:12px;font-size:13px;
background:color-mix(in srgb,var(--warn) 18%,var(--card));box-shadow:var(--shadow)}
.off .net{opacity:.4;cursor:not-allowed}
@media (max-width:820px){.pm-grid{grid-template-columns:1fr}}
@media (max-width:520px){.scores{grid-template-columns:repeat(2,1fr)}td.hide{display:none}}
</style></head><body><main>
<div class="offbar" id="offbar" role="status" hidden>オフライン：解析・原稿の修正・削除はオンラインに戻ってから。録音は端末に保存し、戻ったら送って解析します</div>
<div id="home">
<h1>発音練習レコーダー</h1>
<p class="lead">原稿を選んで録音し、停止すると自動で解析します。結果はここでも ChatGPT からも見られます。</p>

<section class="card">
  <div class="row">
    <select id="script" aria-label="原稿"></select>
    <button class="ghost net" id="add">＋ 原稿</button>
    <button class="ghost" id="pm-open">発表モード</button>
    <button class="ghost" id="mv-open">お手本を聴く</button>
    <span class="pill gpt" id="staged" hidden></span>
    <span class="pill" id="ref"></span>
    <span class="pill" id="queue" hidden></span>
  </div>
  <div class="stage">
    <button class="rec" id="rec" aria-label="録音開始"><span class="dot"></span></button>
    <div class="timer" id="timer">0:00</div>
    <div class="hint" id="hint" aria-live="polite">ボタンを押すと録音を始めます</div>
    <div class="scores" id="scores" hidden></div>
  </div>
</section>

<section class="card" id="sc-card" hidden>
  <div class="row" style="margin-bottom:6px">
    <h2 style="margin:0;flex:1">原稿</h2>
    <span class="hint" id="sc-status" style="min-height:0"></span>
    <select id="tts" class="net" aria-label="お手本の声" hidden></select>
    <button class="ghost" id="model">▶ お手本</button>
    <button class="ghost net" id="sc-edit">修正</button>
    <button class="ghost" id="sc-cancel" hidden>取消</button>
    <button class="ghost primary" id="sc-ok" hidden>確定</button>
    <span class="zoom" role="group" aria-label="原稿の文字の大きさ"><button class="ghost zm" data-d="-1" aria-label="原稿の文字を小さく">A−</button><button class="ghost zm" data-d="1" aria-label="原稿の文字を大きく">A+</button></span>
  </div>
  <p class="lead" id="sc-help" style="margin:0 0 8px">「修正」で本文を直し、「確定」で保存します。内容が変わった文はお手本を作り直します。</p>
  <div class="sc" id="sc-text" spellcheck="true" role="textbox" aria-multiline="true" aria-readonly="true" aria-label="原稿の本文"></div>
</section>

<section class="card">
  <h2>録音の履歴</h2>
  <table><tbody id="history"></tbody></table>
</section>

<section class="card" id="off-card" hidden>
  <h2>オフライン</h2>
  <p class="lead" style="margin:0 0 10px">一度開いたものは電波がなくても見られます。「オフライン用に保存」は、全原稿の本文とお手本・スライドの PDF をまとめて端末に保存します（原稿やページを切り替えても再生できます）。録音と分析は履歴の ⤓ で 1 件ずつ保存します。</p>
  <div class="row"><button class="ghost net" id="off-save">オフライン用に保存</button><button class="ghost net" id="off-clear">保存を消す</button><span class="pill" id="off-size"></span></div>
  <div class="hint" id="off-status" style="text-align:left"></div>
</section>
</div>

<div id="analysis" hidden>
  <div class="top">
    <button class="ghost" id="back">← 戻る</button>
    <h1 id="an-title"></h1>
    <span class="segwrap"><span class="seg-label" id="seg-label">語をクリックしたときの再生</span>
    <span class="seg" role="group" aria-labelledby="seg-label">
      <button class="chip" data-mode="self">自分</button><button class="chip" data-mode="model">お手本</button><button class="chip on" data-mode="both">両方</button>
    </span></span>
  </div>
  <div class="scores" id="an-scores" style="margin:0 0 16px"></div>
  <p class="legend">語をクリックすると、その語だけを再生します（上の切り替えで 自分 / お手本 / 両方）。
  <i style="color:var(--ink)">黒</i>正しい発音（辞書） <i>灰</i>聞こえた発音 <i style="color:var(--red2)">赤</i>ずれた音・強勢・抜け
  <i style="color:#2f6fde">━</i>自分のピッチ <i>┅</i>お手本のピッチ（どちらも各自の行内中央値からの半音） ‖ ポーズ（秒）</p>
  <div id="an-lines"></div>
</div>

<div id="mview" hidden>
  <div class="top">
    <button class="ghost" id="mv-back">← 戻る</button>
    <h1 style="flex:1;white-space:nowrap">お手本</h1>
    <select id="mv-script" aria-label="原稿" style="flex:1 1 160px;max-width:280px;min-width:0"></select>
  </div>
  <section class="card mv-bar">
    <button class="ghost" id="mv-all">▶ 通しで聴く</button>
    <label class="chk"><input type="checkbox" id="mv-next"> 次の原稿へも続ける</label>
    <span class="hint" id="mv-voice" style="min-height:0"></span>
  </section>
  <p class="legend">文の ▶ でその文を、語をクリックでその語を再生します。<i style="color:var(--ink)">黒</i>辞書の発音
  <i>灰</i>お手本（TTS）の読み <i style="color:#2f6fde">━</i>お手本のピッチ（行内中央値からの半音） ‖ ポーズ（秒）</p>
  <div id="mv-lines"></div>
</div>

<div id="present" hidden>
  <div class="top">
    <button class="ghost" id="pm-back">← 戻る</button>
    <h1 style="white-space:nowrap">発表モード</h1>
    <select id="pm-deck" aria-label="スライドの PDF" style="flex:1 1 140px;max-width:260px;min-width:0"></select>
    <button class="ghost net" id="pm-add">PDF を追加</button><input type="file" id="pm-file" accept="application/pdf,.pdf" hidden>
    <button class="ghost" id="pm-mapbtn" aria-expanded="false" aria-controls="pm-map">頁と原稿</button>
  </div>
  <section class="card" id="pm-map" hidden>
    <h2 style="margin:0">頁と原稿の対応</h2>
    <p class="lead" style="margin:4px 0 0">自動では n 頁目に番号 n の原稿（01-cover など）を出します。違う頁だけ選び直してください（すぐ保存）。</p>
    <div class="pm-map" id="pm-maprows"></div>
  </section>
  <section class="card pm-bar">
    <button class="rec small" id="pm-rec" aria-label="通し練習を開始"><span class="dot"></span></button>
    <button class="ghost" id="pm-listen" title="お手本を流し、読み終わったら次の頁へ進みます">▶ お手本で通し</button>
    <div class="pm-t"><b id="pm-total">0:00</b><span>全体</span></div>
    <div class="pm-t" id="pm-part-box"><b id="pm-part">0:00</b><span id="pm-target">このパート</span></div>
    <span class="hint" id="pm-hint" aria-live="polite"></span>
  </section>
  <div class="pm-grid">
    <div class="pm-stage" id="pm-stage" title="左半分で前へ、右半分で次へ">
      <div class="pm-empty" id="pm-empty">「PDF を追加」でスライドを表示します（PDF がなければ原稿の順にめくります）</div>
      <button class="pm-nav prev" id="pm-prev" aria-label="前の頁">‹</button>
      <button class="pm-nav next" id="pm-next" aria-label="次の頁">›</button>
    </div>
    <section class="card pm-script">
      <div class="row"><h2 style="margin:0;flex:1" id="pm-name"></h2><span class="pill" id="pm-page"></span><span class="pill" id="pm-ref"></span><span class="zoom" role="group" aria-label="原稿の文字の大きさ"><button class="ghost zm" data-d="-1" aria-label="原稿の文字を小さく">A−</button><button class="ghost zm" data-d="1" aria-label="原稿の文字を大きく">A+</button></span></div>
      <div class="sc big" id="pm-text"></div>
    </section>
  </div>
  <section class="card pm-sum" id="pm-sum" hidden>
    <h2 id="pm-sum-title">今回の通し</h2>
    <table><tbody id="pm-rows"></tbody></table>
  </section>
</div>
<audio id="player"></audio>
<dialog id="dlg">
  <form method="dialog" class="dlg">
    <h2 id="dlg-title">原稿を追加</h2>
    <p class="lead" style="margin:0 0 10px">英文を貼り付けるか、.txt / .md ファイルをここにドロップ。1 行 1 文に自動で分け、保存するとすぐにお手本を作り始めます。</p>
    <textarea id="src" rows="9" placeholder="Thank you, chair. My name is ..."></textarea>
    <div class="row" style="margin:10px 0">
      <label class="chk"><input type="checkbox" id="byh"> 見出し（#）ごとに別の原稿にする</label>
      <input id="name" placeholder="原稿の名前（英数字と - _）" pattern="[A-Za-z0-9][A-Za-z0-9_-]{0,63}">
    </div>
    <div id="pv"></div>
    <div class="row dlg-foot" style="justify-content:flex-end;margin-top:10px">
      <button class="ghost" value="cancel" formnovalidate>キャンセル</button>
      <button class="ghost primary" id="save" value="default">保存してお手本を作る</button>
    </div>
  </form>
</dialog>
</main>
<script>
let TOKEN="__TOKEN__";  // replaced by freshToken() when this page came from the offline cache
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function post(url,body,again){
  const r=await fetch(url,{method:"POST",headers:{"content-type":"application/json","x-token":TOKEN},
    body:JSON.stringify(body||{})}).then(r=>r.json()).catch(()=>({error:OFF_HINT,net:true}));
  if(r.error==="bad token"&&!again){await freshToken(); return post(url,body,1)}
  return r}
const fmt=s=>`${Math.floor(s/60)}:${String(Math.floor(s%60)).padStart(2,"0")}`;
let S=null, lastBusy=undefined, playing=null, scriptKey="", stagedAt=null, finished=null;

// ---- microphone: recorded in this browser (PC or phone) and uploaded when stopped
let REC=null;  // {kind:"take"|"retake", t0, stop, slide?, line?}
// raw signal: browser noise suppression / AGC would distort what is being measured
const MIC={audio:{echoCancellation:false,noiseSuppression:false,autoGainControl:false,channelCount:1}};
async function micStart(shared){  // shared: a stream kept open across takes (presentation mode); its owner stops it
  if(!navigator.mediaDevices?.getUserMedia||!window.MediaRecorder)
    throw new Error("このページではマイクを使えません。localhost か、tailscale serve の https:// の URL で開いてください");
  const stream=shared||await navigator.mediaDevices.getUserMedia(MIC);
  const mime=["audio/webm;codecs=opus","audio/mp4","audio/ogg;codecs=opus","audio/webm"].find(t=>MediaRecorder.isTypeSupported(t));
  const mr=new MediaRecorder(stream,mime?{mimeType:mime,audioBitsPerSecond:128000}:{}), chunks=[];
  mr.ondataavailable=e=>{if(e.data.size) chunks.push(e.data)};
  mr.start(1000);
  let wake=null; try{wake=await navigator.wakeLock?.request("screen")}catch{}  // keep a phone screen on through a long take
  return ()=>new Promise(res=>{mr.onstop=()=>{if(!shared) stream.getTracks().forEach(t=>t.stop()); wake?.release().catch(()=>{});
    res(new Blob(chunks,{type:(mr.mimeType||mime||"audio/webm").split(";")[0]}))}; mr.stop()});
}
async function upload(url,blob,again){  // net: the server could not be reached (the take can be queued)
  const r=await fetch(url,{method:"POST",headers:{"x-token":TOKEN,"content-type":blob.type},body:blob})
    .then(r=>r.json()).catch(()=>({error:"送信できませんでした",net:true}));
  if(r.error==="bad token"&&!again){await freshToken(); return upload(url,blob,1)}
  return r}
setInterval(()=>{if(REC?.kind==="take") $("timer").textContent=fmt((Date.now()-REC.t0)/1000)},250);

async function refresh(){
  let r; try{r=await fetch("/api/state")}catch{return setOff(true)}  // offline before the service worker took over
  S=await r.json(); setOff(!navigator.onLine||r.headers.get("x-sw-cache")==="1");
  if(OFF){S.analyzing=null; S.message=""}  // the cached state is old news
  const sel=$("script"), cur=sel.value, key=S.scripts.map(s=>s.slide).join("|");
  if(key!==scriptKey){
    scriptKey=key;
    sel.innerHTML=S.scripts.map(s=>`<option value="${esc(s.slide)}">${esc(s.slide)}（${s.lines} 文）</option>`).join("")
      ||'<option value="">slides/ に原稿（.txt）を置いてください</option>';
    if(S.scripts.some(s=>s.slide===cur)) sel.value=cur;
    prepare();
  }
  // A script sent from ChatGPT (prepare_practice) becomes the selection, unless a take is running.
  if(S.staged && S.staged.at!==stagedAt && !REC && !scEditMode && S.scripts.some(s=>s.slide===S.staged.slide_id)){
    stagedAt=S.staged.at; sel.value=S.staged.slide_id; prepare();
  }
  const fromGpt=S.staged && S.staged.slide_id===sel.value;
  $("staged").hidden=!fromGpt; $("staged").textContent="ChatGPT から受け取った原稿";
  const tts=$("tts"), names={kokoro:"お手本: Kokoro（軽量）",qwen3:"お手本: Qwen3（抑揚が自然・GPU）"};
  if(tts.dataset.k!==S.tts.installed.join()){tts.dataset.k=S.tts.installed.join();
    tts.innerHTML=S.tts.installed.map(e=>`<option value="${e}">${names[e]||e}</option>`).join("")}
  tts.hidden=S.tts.installed.length<2; if(document.activeElement!==tts) tts.value=S.tts.engine;
  const sc=S.scripts.find(s=>s.slide===sel.value), ref=$("ref");
  if(!S.reference_available){ref.textContent="お手本なし";ref.className="pill";$("model").disabled=true}
  else if(sc){const done=sc.reference_ready===sc.lines;
    ref.textContent=done?"お手本 準備完了":`お手本 生成中 ${sc.reference_ready}/${sc.lines}`;
    ref.className="pill"+(done?" ok":"");$("model").disabled=!done&&playing!=="model"}
  const rec=$("rec"), on=REC?.kind==="take";
  rec.classList.toggle("on",on); rec.setAttribute("aria-label",on?"停止":"録音開始");
  rec.disabled=!on&&(!!S.analyzing||!sc||!!REC); sel.disabled=!!REC||scEditMode;
  if(!on) $("timer").textContent=fmt(0);
  $("hint").textContent=on?"録音中 · もう一度押すと停止":
    S.analyzing?`解析中… ${S.analyzing}`:(S.message||(OFF?"オフライン：録音は端末に保存し、オンラインに戻ったら送って解析します":"ボタンを押すと録音を始めます"));
  const busy=S.analyzing||null;
  if(busy!==lastBusy){if(lastBusy&&!busy) finished=lastBusy; lastBusy=busy; loadHistory()}
}
function prepare(){const v=$("script").value; if(v) post("/api/prepare",{slide:v}); loadScript(true)}
$("tts").onchange=async()=>{const r=await post("/api/tts",{engine:$("tts").value}); if(r.error) alert(r.error);
  stopPlay(); scSig=""; await refresh(); prepare()};
$("script").onchange=prepare;
$("rec").onclick=async()=>{
  if(REC?.kind==="take"){
    const r=REC; REC=null; $("rec").disabled=true; $("hint").textContent="送信中…";
    const res=await sendTake(r.slide,await r.stop());
    if(res.error) alert(res.error);
    return refresh();
  }
  if(REC) return;
  $("scores").hidden=true; stopPlay();
  try{REC={kind:"take",slide:$("script").value,t0:Date.now(),stop:await micStart()}}catch(e){alert(e.message||e)}
  refresh();
};
// One player for everything; a new press stops whatever is playing.
const P=$("player"); let tok=0;
const relabel=(b,text)=>{if(!b.classList.contains("wd")) b.textContent=text};  // word cells hold SVG + IPA: keep them
function stopPlay(){tok++; listenTok++; P.pause();
  document.querySelectorAll("[data-playing]").forEach(b=>{relabel(b,b.dataset.label); delete b.dataset.playing}); playing=null}
function clip(src,a,b){return new Promise(res=>{
  P.onended=P.onpause=()=>res(); P.onerror=()=>res();
  P.ontimeupdate=()=>{if(b!=null&&P.currentTime>=b)P.pause()};
  P.onloadedmetadata=()=>{if(a)P.currentTime=a; P.play().catch(()=>res())};
  P.src=src;})}
async function playSeq(btn,items,tag){
  if(btn.dataset.playing){stopPlay();return}
  stopPlay(); const t=tok; btn.dataset.label=btn.textContent; btn.dataset.playing=1; relabel(btn,"■"); playing=tag||null;
  for(const [src,a,b] of items){if(t!==tok)break; await clip(src,a,b); if(t!==tok)break; await new Promise(r=>setTimeout(r,300))}
  if(t===tok){relabel(btn,btn.dataset.label); delete btn.dataset.playing; playing=null}
}
$("model").onclick=()=>{
  const sc=S.scripts.find(s=>s.slide===$("script").value);
  const keys=SC&&SC.slide_id===sc.slide?SC.lines.map(l=>l.key):[];
  playSeq($("model"),Array.from({length:sc.lines},(_,i)=>[`/model/${encodeURIComponent(sc.slide)}/${i+1}?v=${keys[i]||Date.now()}`,0,null]),"model");
};
function showScores(o,id){
  const k=[["総合","total"],["正確さ","accuracy"],["流暢さ","fluency"],["韻律","prosodic"]];
  $("scores").innerHTML=k.map(([n,x])=>`<div class="score"><b>${(o[x]*100).toFixed(0)}</b><span>${n}</span></div>`).join("")
    +`<button class="ghost" style="grid-column:1/-1" onclick="openAnalysis('${esc(id)}')">分析を見る →</button>`;
  $("scores").hidden=false;
}
async function loadHistory(){
  const rows=await (await fetch("/api/history")).json(); if(!Array.isArray(rows)) return;
  // Scores only for the take that just finished, not for whatever was recorded last time.
  const done=rows.find(r=>r.id===finished);
  if(done?.overall && !REC) showScores(done.overall,done.id);
  $("history").innerHTML=rows.length?rows.map(r=>{
    const d=new Date(r.created_at), when=`${d.getMonth()+1}/${d.getDate()} ${d.getHours()}:${String(d.getMinutes()).padStart(2,"0")}`;
    const tot=r.overall?(r.overall.total*100).toFixed(0):"–", len=r.duration_ms?fmt(r.duration_ms/1000):"";
    const st={completed:"完了",failed:"失敗",analyzing:"解析中",recording:"録音中"}[r.status], id=esc(r.id);
    return `<tr><td class="hide">${when}</td><td class="nw">${id}</td><td class="hide">${len}</td>
      <td><span class="st ${r.status}">${st}</span>${r.error?`<div class="err">${esc(r.error.slice(0,60))}</div>`:""}</td>
      <td class="num">${tot}</td>
      <td style="text-align:right;white-space:nowrap">
      <button class="icon an" title="分析を開く" aria-label="${id} の分析を開く" data-id="${id}" ${r.status==="completed"?"":"disabled"}>分析</button>
      <button class="icon play" title="録音を再生" aria-label="${id} を再生" data-id="${id}">▶</button>
      <button class="icon keep net" title="オフライン用に保存" aria-label="${id} をオフライン用に保存" data-id="${id}" ${r.status==="completed"?"":"disabled"}>⤓</button>
      <button class="icon del net" title="削除" aria-label="${id} を削除" data-id="${id}">🗑</button></td></tr>`}).join("")
    :'<tr><td class="empty">まだ録音はありません</td></tr>';
  document.querySelectorAll("#history .keep").forEach(async b=>{
    if(await window.caches?.match(`/api/analysis/${encodeURIComponent(b.dataset.id)}`)) b.textContent="✓"});
}
const parse=s=>{const [src,a,b]=s.split("|"); return [src,a?+a:0,b?+b:null]};
$("history").onclick=async e=>{
  const b=e.target.closest("button"); if(!b) return; const id=b.dataset.id;
  if(b.classList.contains("an")) return openAnalysis(id);
  if(b.classList.contains("play")) return playSeq(b,[[`/audio/${encodeURIComponent(id)}`,0,null]]);
  if(b.classList.contains("keep")) return keepRec(b,id);
  if(confirm(`${id} を削除しますか？\n音声と解析結果が消え、元に戻せません。`)){
    const r=await post("/api/delete",{id}); if(r.error) alert(r.error); loadHistory();
    if(!r.error) window.caches?.open(CACHE).then(c=>["audio","api/analysis"].forEach(p=>c.delete(`/${p}/${encodeURIComponent(id)}`)));
  }
};

// ---- analysis view: the app alone is enough to see and hear what went wrong
let mode="both", AN=null;
document.querySelectorAll(".seg .chip").forEach(c=>c.onclick=()=>{
  mode=c.dataset.mode; document.querySelectorAll(".seg .chip").forEach(x=>x.classList.toggle("on",x===c))});
let anBack="home";  // the view the analysis was opened from (home, or the presentation summary)
$("back").onclick=()=>{stopPlay(); $("analysis").hidden=true; $(anBack).hidden=false; anBack="home"; location.hash=""};
const Y=(v,lo,hi)=>52-Math.min(1,Math.max(0,(v-lo)/(hi-lo||1)))*48;  // 56px band; outliers clip to the edge
// Scale per line on the 5th-95th percentile, at least 4 semitones, so one spike does not flatten the rest.
function scale(vals){
  if(!vals.length) return [-2,2];
  const v=[...vals].sort((a,b)=>a-b), q=f=>v[Math.min(v.length-1,Math.floor(f*(v.length-1)))];
  let lo=Math.min(q(.05),0), hi=Math.max(q(.95),0);
  if(hi-lo<4){const m=(hi+lo)/2; lo=m-2; hi=m+2}
  return [lo,hi];
}
function spark(pts,lo,hi,cls){
  const p=pts.filter(q=>q[1]!=null); if(p.length<2) return "";
  const y=v=>Y(v,lo,hi);
  return `<polyline class="${cls}" points="${p.map(([x,v])=>`${(x*100).toFixed(1)},${y(v).toFixed(1)}`).join(" ")}"
    fill="none" vector-effect="non-scaling-stroke"/>`;
}
const TOP=4;  // the most important few first; the rest folded away
function advice(list){
  if(!list.length) return `<div class="ok-line">指摘なし</div>`;
  const li=a=>`<li class="${["slow","fast"].includes(a.kind)?"info":""}">${esc(a.text)}</li>`;
  const more=list.slice(TOP);
  return `<ul class="adv">${list.slice(0,TOP).map(li).join("")}</ul>`+(more.length?
    `<details class="more"><summary>ほか ${more.length} 件</summary><ul class="adv">${more.map(li).join("")}</ul></details>`:"");
}
function ipa(pieces){return pieces.map(([t,bad])=>bad?`<span class="r">${esc(t)}</span>`:esc(t)).join("")}
const fin=f=>f&&f[0]?`${{rise:"上昇",fall:"下降",level:"平ら"}[f[0]]}（${f[1]>0?"+":""}${f[1]}）`:"–";
// Word cells for one analysed line; src says whose audio a click plays ("orig" take or the latest "retake").
function wordsHTML(l,src){
  const vals=l.words.flatMap(w=>[...w.contour,...w.ref_contour]).map(q=>q[1]).filter(v=>v!=null);
  const [lo,hi]=scale(vals);
  return l.words.map((w,k)=>{
    const cls=w.oov?"oov":w.withheld?"held":(w.prob<0.5||w.omitted)?"bad":"";
    const note=w.withheld&&!w.oov?`判定保留（お手本 ${esc(w.tts||"")}）`:w.oov?"辞書外":
      [w.stress?`強勢 ${w.stress}`:"", w.omitted?"抜け?":""].filter(Boolean).join(" · ");
    const p=l.pauses.find(p=>k+1<l.words.length && p.start_ms>=w.e-40 && p.start_ms<=l.words[k+1].s);
    const pz=p?`<span class="pz ${l.bad_pauses.includes(k)?"bad":""}">‖${(p.duration_ms/1000).toFixed(1)}</span>`:"";
    return `<button class="wd ${cls}" data-src="${src}" data-line="${l.line}" data-k="${k}" title="クリックで再生">
      <svg viewBox="0 0 100 56" preserveAspectRatio="none"><line class="mid" x1="0" x2="100" y1="${Y(0,lo,hi).toFixed(1)}" y2="${Y(0,lo,hi).toFixed(1)}" vector-effect="non-scaling-stroke"/>${spark(w.ref_contour,lo,hi,"refc")}${spark(w.contour,lo,hi,l.flat?"flat":"me")}</svg>
      <span class="t">${esc(w.w)}</span><span class="x">${ipa(w.exp)}</span><span class="x h">${ipa(w.heard)}</span>
      <span class="note">${note}</span></button>${pz}`}).join("");
}
const RT={}; let rtTimer=null;
const selfSrc=(src,l)=>src==="retake"?`/retake-audio?v=${RT[l.line].n}`:`/audio/${encodeURIComponent(AN.id)}`;
async function openAnalysis(id){
  const d=await (await fetch(`/api/analysis/${encodeURIComponent(id)}`)).json(); if(d.error) return alert(d.error);
  AN={id,...d}; const rid=encodeURIComponent(id); for(const k in RT) delete RT[k];
  $("an-title").textContent=id;
  const k=[["総合","total"],["正確さ","accuracy"],["流暢さ","fluency"],["韻律","prosodic"]];
  $("an-scores").innerHTML=k.map(([n,x])=>`<div class="score"><b>${(d.overall[x]*100).toFixed(0)}</b><span>${n}</span></div>`).join("");
  $("an-lines").innerHTML=d.lines.map(l=>{
    const self=`/audio/${rid}|${l.s/1000}|${l.e/1000+0.15}`, model=`/model-for/${rid}/${l.line}?v=${l.key}|0|`;
    return `<section class="card"><div class="ln-head"><span class="n">${l.line}</span><span class="txt">${esc(l.text)}</span>
      <span class="sc">${l.total!=null?(l.total*100).toFixed(0):"–"}</span></div>
      <div class="ln-meta"><button class="chip lseg" data-src="${self}">▶ 自分</button>
      <button class="chip lseg" data-src="${model}" ${d.model?"":"disabled"}>▶ お手本</button>
      <button class="chip lseg" data-src="${self}" data-then="${model}" ${d.model?"":"disabled"}>▶ 続けて比べる</button>
      <button class="chip retake net" data-line="${l.line}">● この文を録り直す</button>
      <span>文末 ${fin(l.final)} · お手本 ${fin(l.ref_final)}</span></div>
      <div class="words">${wordsHTML(l,"orig")}</div>
      ${advice(l.advice)}<div class="rt" id="rt-${l.line}" hidden></div></section>`}).join("");
  $("home").hidden=true; $("analysis").hidden=false; window.scrollTo(0,0); location.hash=id;
}
function renderRetake(line){
  const st=RT[line], l=st.view, orig=AN.lines.find(x=>x.line===line), box=$(`rt-${line}`);
  const pct=v=>v!=null?(v*100).toFixed(0):"–", d=(st.view.total-orig.total)*100;
  const self=`/retake-audio?v=${st.n}|${l.s/1000}|${l.e/1000+0.15}`, model=`/model-for/${encodeURIComponent(AN.id)}/${line}?v=${orig.key}|0|`;
  box.innerHTML=`<div class="rt-head"><b>録り直し</b>
      <span class="trail">元 ${pct(orig.total)} → ${st.scores.map(pct).join(" → ")}</span>
      <span class="delta ${d>=0?"up":"down"}">${d>=0?"+":""}${d.toFixed(0)}</span></div>
    <div class="ln-meta"><button class="chip lseg" data-src="${self}">▶ 今回</button>
      <button class="chip lseg" data-src="${self}" data-then="${model}" ${AN.model?"":"disabled"}>▶ 今回とお手本</button>
      <span>文末 ${fin(l.final)} · お手本 ${fin(l.ref_final)}</span></div>
    <div class="words">${wordsHTML(l,"retake")}</div>${advice(l.advice)}`;
  box.hidden=false;
}
async function retake(btn,line){
  if(REC?.kind==="retake"&&REC.line===line){  // second press: stop, then score this one sentence
    clearInterval(rtTimer); const r=REC; REC=null; btn.disabled=true; btn.textContent="解析中…";
    const res=await upload(`/api/retake?rid=${encodeURIComponent(AN.id)}&line=${line}`,await r.stop());
    btn.disabled=false; btn.classList.remove("on"); btn.textContent="● もう一度録る";
    document.querySelectorAll(".chip.retake").forEach(b=>b.disabled=false);
    if(res.error){const box=$(`rt-${line}`); box.hidden=false; box.innerHTML=`<div class="err">${esc(res.error)}</div>`; return}
    const st=RT[line]||(RT[line]={scores:[]}); st.view=res.line; st.n=res.n; st.scores.push(res.line.total); renderRetake(line);
    return;
  }
  if(REC) return;
  stopPlay();
  try{REC={kind:"retake",line,t0:Date.now(),stop:await micStart()}}catch(e){return alert(e.message||e)}
  btn.classList.add("on");
  document.querySelectorAll(".chip.retake").forEach(b=>b.disabled=b!==btn);
  const tick=()=>btn.textContent=`■ 停止 ${fmt((Date.now()-REC.t0)/1000)}`; tick(); rtTimer=setInterval(tick,250);
}
$("an-lines").onclick=e=>{
  const b=e.target.closest("button"); if(!b||!AN) return; const rid=encodeURIComponent(AN.id);
  if(b.classList.contains("retake")) return retake(b,+b.dataset.line);
  if(b.classList.contains("lseg")){const items=[parse(b.dataset.src)]; if(b.dataset.then) items.push(parse(b.dataset.then)); return playSeq(b,items)}
  const line=+b.dataset.line, l=b.dataset.src==="retake"?RT[line].view:AN.lines.find(x=>x.line===line), w=l.words[b.dataset.k], items=[];
  const self=[selfSrc(b.dataset.src,l),Math.max(0,w.s/1000-0.05),w.e/1000+0.08];
  const model=w.ref_s!=null?[`/model-for/${rid}/${line}?v=${l.key}`,Math.max(0,w.ref_s/1000-0.05),w.ref_e/1000+0.08]:null;
  if(mode!=="model") items.push(self); if(mode!=="self"&&model) items.push(model);
  if(items.length) playSeq(b,items);
};
// ---- add / edit scripts: paste prose or Markdown, preview the split, save
let pv=[], pvTimer=null;
function openDlg(title,text,name){
  $("dlg-title").textContent=title; $("src").value=text||""; $("name").value=name||"";
  $("byh").checked=/^#/m.test(text||"") && !name; $("pv").innerHTML=""; pv=[]; $("dlg").showModal(); preview();
}
$("add").onclick=()=>openDlg("原稿を追加","","");
async function preview(){
  const text=$("src").value; if(!text.trim()){$("pv").innerHTML="";pv=[];return}
  const d=await post("/api/scripts/preview",{text,by_headings:$("byh").checked,name:$("name").value||"script"});
  pv=d.parts.map(p=>({...p,on:true}));
  $("pv").innerHTML=pv.length?pv.map((p,i)=>`<div class="part"><div class="row">
    ${pv.length>1?`<input type="checkbox" data-i="${i}" class="on" checked>`:""}
    <input type="text" data-i="${i}" class="sid" value="${esc(p.slide_id)}" aria-label="原稿の名前">
    <span>${p.lines.length} 文${p.title?` · ${esc(p.title)}`:""}</span>
    ${p.exists?`<span class="warn">上書き（前の版は .history に残る）</span>`:""}</div>
    <ol>${p.lines.map(l=>`<li>${esc(l)}</li>`).join("")}</ol></div>`).join("")
    :'<div class="part warn">英文が見つかりませんでした</div>';
}
const later=()=>{clearTimeout(pvTimer); pvTimer=setTimeout(preview,250)};
$("src").oninput=later; $("byh").onchange=preview; $("name").oninput=later;
$("pv").oninput=e=>{const i=+e.target.dataset.i; if(e.target.classList.contains("sid")) pv[i].slide_id=e.target.value;
  if(e.target.classList.contains("on")) pv[i].on=e.target.checked};
$("src").ondragover=e=>{e.preventDefault(); $("src").classList.add("drop")};
$("src").ondragleave=()=>$("src").classList.remove("drop");
$("src").ondrop=async e=>{e.preventDefault(); $("src").classList.remove("drop");
  const f=e.dataTransfer.files[0]; if(!f) return; const t=await f.text(); $("src").value=t;
  if(!$("name").value) $("name").value=f.name.replace(/\.[^.]+$/,"").replace(/[^A-Za-z0-9_-]+/g,"-").replace(/^-+|-+$/g,"").slice(0,64);
  $("byh").checked=/^#/m.test(t); preview()};
$("save").onclick=async e=>{
  e.preventDefault(); const parts=pv.filter(p=>p.on); if(!parts.length) return;
  const r=await post("/api/scripts/save",{parts}); if(r.error) return alert(r.error);
  $("dlg").close(); scriptKey=""; await refresh(); $("script").value=r.saved[0]; prepare(); refresh();
};

// ---- script view: shown read-only; 修正 → edit → 確定 saves (and regenerates changed sentences) or 取消
let SC=null, scSig="", scSaving=false, scEditMode=false;
async function loadScript(force){
  const v=$("script").value; if(!v){$("sc-card").hidden=true; return}
  if(scEditMode) return;  // never replace text that is being edited
  const d=await (await fetch(`/api/scripts/${encodeURIComponent(v)}`)).json(); if(d.error) return;
  const text=d.lines.map(l=>l.text).join(" "), sig=v+"\n"+text;
  if(sig===scSig&&!force) return; scSig=sig; SC={...d,text};
  $("sc-card").hidden=false; $("sc-text").textContent=text;
}
function setEdit(on){
  scEditMode=on; const t=$("sc-text");
  t.contentEditable=on?"plaintext-only":"false"; t.classList.toggle("editing",on); t.setAttribute("aria-readonly",String(!on));
  $("sc-edit").hidden=on; $("sc-ok").hidden=!on; $("sc-cancel").hidden=!on; $("script").disabled=on||!!REC;
  if(on){t.focus(); const r=document.createRange(); r.selectNodeContents(t); r.collapse(false);
    const sel=getSelection(); sel.removeAllRanges(); sel.addRange(r)}
}
$("sc-edit").onclick=()=>{if(SC){$("sc-status").textContent=""; setEdit(true)}};
$("sc-cancel").onclick=()=>{$("sc-text").textContent=SC?.text||""; setEdit(false)};
$("sc-ok").onclick=async()=>{
  const text=$("sc-text").innerText.replace(/\s+/g," ").trim();
  if(text===SC.text){setEdit(false); $("sc-status").textContent="変更なし"; return}
  if(scSaving) return; scSaving=true; $("sc-ok").disabled=true; $("sc-status").textContent="保存中…";
  const r=await post("/api/scripts/edit",{slide_id:SC.slide_id,text});
  scSaving=false; $("sc-ok").disabled=false;
  if(r.error){$("sc-status").textContent=`保存できません: ${r.error}`; return}  // stay in edit mode
  $("sc-status").textContent=`保存しました（${r.lines} 文）。変わった文のお手本を作り直しています`;
  setTimeout(()=>$("sc-status").textContent="",4000);
  setEdit(false); scriptKey=""; await loadScript(true);
};
// script text size: A−/A+ on the home card and in presentation mode share one scale (remembered per browser)
let scScale=1; try{scScale=+localStorage.scScale||1}catch{}
function setScale(v){scScale=Math.min(2.5,Math.max(0.6,Math.round(v*100)/100));
  document.documentElement.style.setProperty("--sc",scScale); try{localStorage.scScale=scScale}catch{}}
setScale(scScale);
document.addEventListener("click",e=>{const b=e.target.closest(".zm"); if(b) setScale(scScale+0.15*b.dataset.d)});
setInterval(()=>loadScript(false),2000);  // picks up readiness and edits made elsewhere (ChatGPT, editor)

// ---- presentation mode: slide PDF + the current page's script; a page turn closes the part's take and starts the next
let pdfjsLib=null;
const PM={decks:[],deck:null,pdf:null,n:0,page:1,slide:undefined,run:null,last:null,q:Promise.resolve(),targets:{}};
let listenTok=0, listenRun=0, listening=false, autoTurn=false;  // お手本で通し: bumping listenTok stops it
const MIN_PART=2;  // seconds; shorter parts (flipping past a page) are not sent for analysis
const pmNames=()=>S?S.scripts.map(s=>s.slide):[];
function autoSlide(n){const p=String(n).padStart(2,"0")+"-"; return pmNames().find(s=>s.startsWith(p))||null}
function pageSlide(n){
  const names=pmNames();
  if(!PM.pdf) return names[n-1]||null;  // no PDF: page through the scripts in order
  const o=PM.deck.pages[n];
  return o===undefined?autoSlide(n):(names.includes(o)?o:null);
}
$("pm-open").onclick=async()=>{
  if(REC||scEditMode) return; stopPlay();
  $("home").hidden=true; $("present").hidden=false; window.scrollTo(0,0); await pmDecks();
};
$("pm-back").onclick=()=>{if(PM.run) return; $("present").hidden=true; $("home").hidden=false};
async function pmDecks(pick){
  PM.decks=await (await fetch("/api/decks")).json();
  $("pm-deck").innerHTML=PM.decks.map(d=>`<option>${esc(d.name)}</option>`).join("")||'<option value="">PDF なし</option>';
  const name=pick||PM.deck?.name;
  if(PM.decks.some(d=>d.name===name)) $("pm-deck").value=name;
  await pmOpenDeck($("pm-deck").value);
}
async function pmOpenDeck(name){
  PM.deck=PM.decks.find(d=>d.name===name)||null; PM.pdf=null; PM.err="";
  if(PM.deck) try{
    if(!pdfjsLib){pdfjsLib=await import("/pdfjs/pdf.min.mjs"); pdfjsLib.GlobalWorkerOptions.workerSrc="/pdfjs/pdf.worker.min.mjs"}
    // one whole-file GET (no range requests), so the service worker can keep the PDF for offline use
    PM.pdf=await pdfjsLib.getDocument({url:`/deck/${encodeURIComponent(name)}`,disableRange:true,disableStream:true}).promise;
  }catch(e){PM.err=`PDF を開けません: ${e.message||e}`}
  PM.n=PM.pdf?PM.pdf.numPages:pmNames().length; PM.slide=undefined;
  pmMapRows(); pmGo(1,true);
}
$("pm-deck").onchange=()=>pmOpenDeck($("pm-deck").value);
$("pm-add").onclick=()=>$("pm-file").click();
$("pm-file").onchange=async()=>{
  const f=$("pm-file").files[0]; if(!f) return; $("pm-file").value="";
  const name=f.name.replace(/\.pdf$/i,"").replace(/[^A-Za-z0-9_-]+/g,"-").replace(/^[-_]+|-+$/g,"").slice(0,64)||"deck";
  const r=await upload(`/api/decks/upload?name=${encodeURIComponent(name)}`,f.type?f:new Blob([f],{type:"application/pdf"}));
  if(r.error) return alert(r.error);
  await pmDecks(r.name);
};
$("pm-mapbtn").onclick=()=>{const m=$("pm-map"); m.hidden=!m.hidden; $("pm-mapbtn").setAttribute("aria-expanded",String(!m.hidden))};
function pmMapRows(){
  $("pm-mapbtn").disabled=!PM.pdf; if(!PM.pdf){$("pm-map").hidden=true; return}
  const names=pmNames(), opt=(v,t,on)=>`<option value="${esc(v)}" ${on?"selected":""}>${esc(t)}</option>`;
  $("pm-maprows").innerHTML=Array.from({length:PM.n},(_,i)=>{const n=i+1, o=PM.deck.pages[n];
    return `<label><span>${n}</span><select class="net" ${OFF?"disabled":""} data-n="${n}" aria-label="${n} 頁目の原稿">${opt("*",`自動（${autoSlide(n)||"原稿なし"}）`,o===undefined)}
      ${opt("","原稿なし",o==="")}${names.map(s=>opt(s,s,o===s)).join("")}</select></label>`}).join("");
}
$("pm-maprows").onchange=async e=>{
  const n=e.target.dataset.n; if(e.target.value==="*") delete PM.deck.pages[n]; else PM.deck.pages[n]=e.target.value;
  const r=await post("/api/decks/map",{name:PM.deck.name,pages:PM.deck.pages}); if(r.error) alert(r.error);
  pmGo(PM.page);
};
// Each page is drawn into a fresh canvas and swapped in, so a quick second turn never fights over one canvas.
let pmDraw=0;
async function pmRender(){
  const stage=$("pm-stage"), old=stage.querySelector("canvas"), t=++pmDraw;
  $("pm-empty").hidden=!!PM.pdf; if(!PM.pdf){old?.remove(); return}
  const page=await PM.pdf.getPage(PM.page), v=page.getViewport({scale:1});
  const w=stage.clientWidth, h=Math.max(200,innerHeight*.72), css=Math.min(w/v.width,h/v.height), dpr=devicePixelRatio||1;
  const vp=page.getViewport({scale:css*dpr}), c=document.createElement("canvas");
  c.width=Math.floor(vp.width); c.height=Math.floor(vp.height); c.style.width=`${Math.floor(v.width*css)}px`;
  c.setAttribute("role","img"); c.setAttribute("aria-label",`スライド ${PM.page} 頁`);
  try{await page.render({canvasContext:c.getContext("2d"),canvas:c,viewport:vp}).promise}catch{return}
  if(t!==pmDraw) return;
  if(old) old.replaceWith(c); else stage.prepend(c);
}
let pmResize=null; addEventListener("resize",()=>{clearTimeout(pmResize); pmResize=setTimeout(()=>{if(!$("present").hidden) pmRender()},200)});
function pmGo(n,redraw){
  if(listening&&!autoTurn) stopPlay();  // a manual page turn ends the read-through
  n=Math.max(1,Math.min(PM.n||1,n)); if(n===PM.page&&!redraw&&pageSlide(n)===PM.slide) return;
  if(n!==PM.page||redraw){PM.page=n; pmRender()}
  $("pm-page").textContent=PM.n?`${n} / ${PM.n} 頁`:"";
  const slide=pageSlide(n); if(slide===PM.slide) return;
  PM.slide=slide; pmShowScript(); if(slide) post("/api/prepare",{slide});
  const run=PM.run; if(run) PM.q=PM.q.then(()=>pmSwitch(run,slide));
}
async function pmShowScript(){
  const slide=PM.slide, t=$("pm-text"); $("pm-name").textContent=slide||"原稿なし";
  if(!slide){t.classList.add("none"); t.textContent="この頁には原稿がありません"+(PM.run?"（録音は一時停止）":""); return}
  const d=await (await fetch(`/api/scripts/${encodeURIComponent(slide)}`)).json(); if(d.error||slide!==PM.slide) return;
  t.classList.remove("none"); t.innerHTML=d.lines.map((l,i)=>`<span data-i="${i}">${esc(l.text)}</span>`).join("\n");
  const m=d.text.match(/^\s*#.*(?:約|about)\s*(\d+)\s*[:：]\s*(\d{2})/mi);  // "# 1. Cover（約0:36）" or "(about 0:35)"
  PM.targets[slide]=m?+m[1]*60+ +m[2]:null;
}
// ---- お手本ページ: each sentence's model reading with its pitch and IPA; play a word, a sentence, or all of them
let MV=null;
async function mvLoad(slide){
  const d=await (await fetch(`/api/model/${encodeURIComponent(slide)}`)).json(); if(d.error) return alert(d.error);
  MV=d; $("mv-script").value=slide; $("mv-voice").textContent=`声: ${d.voice}`;
  $("mv-lines").innerHTML=d.lines.map(l=>`<section class="card mv-line" data-line="${l.line}">
    <div class="ln-head"><span class="n">${l.line}</span><span class="txt">${esc(l.text)}</span>
    ${l.ready?`<button class="chip mv-one" data-line="${l.line}">▶ この文</button>`:""}</div>
    ${l.ready?`<div class="ln-meta"><span>文末 ${fin(l.final)}</span></div><div class="words">${wordsHTML(l,"model")}</div>`
      :'<div class="hint">お手本を作成中です（あとで開き直してください）</div>'}</section>`).join("");
}
const mvURL=l=>`/model/${encodeURIComponent(MV.slide)}/${l.line}?v=${l.key}`;
$("mv-open").onclick=async()=>{
  if(REC||scEditMode||!$("script").value) return; stopPlay();
  $("mv-script").innerHTML=S.scripts.map(s=>`<option value="${esc(s.slide)}">${esc(s.slide)}（${s.lines} 文）</option>`).join("");
  await mvLoad($("script").value); $("home").hidden=true; $("mview").hidden=false; window.scrollTo(0,0);
};
$("mv-back").onclick=()=>{stopPlay(); $("mview").hidden=true; $("home").hidden=false};
$("mv-script").onchange=()=>{stopPlay(); mvLoad($("mv-script").value)};
$("mv-lines").onclick=e=>{
  const b=e.target.closest("button"); if(!b||!MV) return; const l=MV.lines.find(x=>x.line==b.dataset.line); if(!l) return;
  if(b.classList.contains("mv-one")) return playSeq(b,[[mvURL(l),0,null]]);
  if(b.classList.contains("wd")){const w=l.words[b.dataset.k]; playSeq(b,[[mvURL(l),Math.max(0,w.s/1000-0.05),w.e/1000+0.08]])}
};
$("mv-all").onclick=async()=>{
  if(listening) return stopPlay();
  stopPlay(); const t=++listenTok; listening=true; listenRun=t; $("mv-all").textContent="■ 止める";
  try{while(t===listenTok){
    for(const l of MV.lines){
      if(t!==listenTok) break; if(!l.ready) continue;
      const card=$("mv-lines").querySelector(`.mv-line[data-line="${l.line}"]`);
      card?.classList.add("now"); card?.scrollIntoView({block:"center",behavior:"smooth"});
      await clip(mvURL(l),0,null); card?.classList.remove("now");
      await new Promise(r=>setTimeout(r,350));
    }
    if(t!==listenTok||!$("mv-next").checked) break;
    const names=S.scripts.map(s=>s.slide), i=names.indexOf(MV.slide);
    if(i<0||i+1>=names.length) break;
    await mvLoad(names[i+1]); window.scrollTo(0,0);  // go on with the next script
  }}finally{if(listenRun===t){listening=false; $("mv-all").textContent="▶ 通しで聴く"}}
};

// お手本で通し: play every sentence's model reading, then turn to the next page and go on, until the last page.
async function pmListen(){
  if(listening) return stopPlay();
  if(PM.run) return;
  stopPlay(); const t=++listenTok, mark=i=>$("pm-text").querySelectorAll("span").forEach(x=>x.classList.toggle("now",+x.dataset.i===i));
  listening=true; listenRun=t; $("pm-listen").textContent="■ 止める";
  try{while(t===listenTok){
    const slide=PM.slide;
    if(slide){
      const d=await (await fetch(`/api/scripts/${encodeURIComponent(slide)}`)).json();
      for(let i=0;i<(d.lines||[]).length&&t===listenTok&&slide===PM.slide;i++){
        mark(i); await clip(`/model/${encodeURIComponent(slide)}/${i+1}?v=${d.lines[i].key}`,0,null);
        await new Promise(r=>setTimeout(r,350));
      }
      mark(-1);
    } else await new Promise(r=>setTimeout(r,2000));  // a page without a script: show it briefly
    if(t!==listenTok||PM.page>=PM.n) break;
    autoTurn=true; pmGo(PM.page+1); autoTurn=false;
    await new Promise(r=>setTimeout(r,600));
  }}finally{if(listenRun===t){listening=false; $("pm-listen").textContent="▶ お手本で通し"}}
}
$("pm-listen").onclick=pmListen;
// The take of the part just left is stopped and uploaded; the next part (if it has a script) starts recording at once.
function pmClose(run){
  const seg=run.segs.at(-1); if(!seg) return; seg.t1=Date.now();
  if(seg.stop){const blob=seg.stop(); seg.stop=null; pmSend(run,seg,blob); return blob}
}
async function pmSwitch(run,slide){
  if(run.t1) return; pmClose(run);
  const seg={slide,page:PM.page,t0:Date.now(),t1:null,rid:null,note:slide?"":"原稿なし"}; run.segs.push(seg);
  if(slide) try{seg.stop=await micStart(run.stream)}catch(e){seg.note="録音できませんでした"; PM.err=e.message||String(e)}
}
async function pmSend(run,seg,blobP){
  const blob=await blobP;
  if((seg.t1-seg.t0)/1000<MIN_PART){seg.note="短いので送信せず"; return pmSummary()}
  seg.note="送信中…"; pmSummary();
  const r=await sendTake(seg.slide,blob);
  if(r.error) seg.note=r.error; else if(r.queued) seg.note="送信待ち（オンラインに戻ったら送ります）"; else {seg.rid=r.id; seg.note=""}
  pmSummary();
}
$("pm-rec").onclick=()=>{
  if(PM.run){const run=PM.run; PM.run=null;
    PM.q=PM.q.then(async()=>{const last=pmClose(run); run.t1=Date.now(); REC=null; pmSummary();
      await last; run.stream?.getTracks().forEach(t=>t.stop()); run.wake?.release().catch(()=>{})});
    return pmUI()}
  if(REC) return;
  stopPlay(); PM.err=""; const run=PM.run={t0:Date.now(),t1:null,segs:[]}; PM.last=run; REC={kind:"present"};
  // one microphone stream for the whole run: parts follow each other without a gap or a new permission prompt
  PM.q=PM.q.then(async()=>{
    try{run.stream=await navigator.mediaDevices.getUserMedia(MIC); run.wake=await navigator.wakeLock?.request("screen")}catch{}
    run.t0=Date.now(); await pmSwitch(run,PM.slide)});
  pmShowScript(); pmUI();
};
function pmUI(){
  const on=!!PM.run, r=$("pm-rec");
  r.classList.toggle("on",on); r.setAttribute("aria-label",on?"通し練習を終了":"通し練習を開始");
  $("pm-deck").disabled=on; $("pm-add").disabled=on; $("pm-back").disabled=on; $("pm-listen").disabled=on;
  if(on) $("pm-sum").hidden=true;
}
const pmFmt=s=>s==null?"":fmt(s);
setInterval(()=>{
  if($("present").hidden) return;
  const run=PM.run, seg=run?.segs.at(-1), now=Date.now(), target=PM.slide?PM.targets[PM.slide]:null;
  $("pm-total").textContent=fmt(run?(now-run.t0)/1000:0);
  const part=seg?(now-seg.t0)/1000:0; $("pm-part").textContent=fmt(part);
  $("pm-target").textContent=target?`このパート / 目安 ${fmt(target)}`:"このパート";
  $("pm-part-box").classList.toggle("over",!!(run&&target&&part>target));
  const sc=S?.scripts.find(s=>s.slide===PM.slide);
  $("pm-ref").hidden=!sc||!S.reference_available;
  if(sc) $("pm-ref").textContent=sc.reference_ready===sc.lines?"お手本 準備完了":`お手本 生成中 ${sc.reference_ready}/${sc.lines}`;
  const hint=PM.err||(run?(seg?.stop?`録音中 · ${PM.slide} · 頁をめくると次のパートへ`:
    PM.slide?(seg?.note||"録音を準備中…"):"原稿なしの頁 · 録音は一時停止"):
    "● で通し練習を始めます。頁をめくるとパートごとに録音を区切って解析します");
  if($("pm-hint").textContent!==hint) $("pm-hint").textContent=hint;
},250);
// After a run: each part with its time (against the target) and its score once analysed.
let pmHist={};
async function pmSummary(){
  const run=PM.last; if(!run||PM.run) return;
  if(run.segs.some(s=>s.rid&&!["completed","failed"].includes(pmHist[s.rid]?.status)))
    for(const r of await (await fetch("/api/history")).json()) pmHist[r.id]=r;
  $("pm-sum-title").textContent=`今回の通し · 全体 ${fmt((run.t1-run.t0)/1000)}`;
  $("pm-rows").innerHTML=run.segs.map(s=>{
    const sec=(s.t1-s.t0)/1000, tg=s.slide?PM.targets[s.slide]:null, h=s.rid&&pmHist[s.rid];
    const score=h?.overall?(h.overall.total*100).toFixed(0):"–";
    const st=s.note||(h?{completed:"",failed:"失敗",analyzing:"解析中…",recording:"解析待ち…"}[h.status]:"解析待ち…");
    return `<tr><td class="hide">${s.page} 頁</td><td>${esc(s.slide||"原稿なし")}${st?`<div class="err" style="color:var(--sub)">${esc(st)}</div>`:""}</td>
      <td class="num ${tg&&sec>tg?"over":""}">${fmt(sec)}${tg?`<div class="seg-label">目安 ${fmt(tg)}</div>`:""}</td>
      <td class="num">${score}</td><td style="text-align:right">${s.rid?`<button class="icon an" data-id="${esc(s.rid)}" ${h?.status==="completed"?"":"disabled"}
      aria-label="${esc(s.rid)} の分析を開く">分析</button>`:""}</td></tr>`}).join("")||'<tr><td class="empty">パートがありません</td></tr>';
  $("pm-sum").hidden=false;
}
setInterval(()=>{if(!$("present").hidden&&PM.last&&!PM.run&&PM.last.segs.some(s=>s.rid&&!["completed","failed"].includes(pmHist[s.rid]?.status))) pmSummary()},1500);
$("pm-rows").onclick=e=>{const b=e.target.closest("button.an"); if(!b) return; anBack="present"; $("present").hidden=true; openAnalysis(b.dataset.id)};
// Page turns: tap the left/right half, the ‹ › buttons, or the keys a presentation clicker sends.
$("pm-stage").onclick=e=>{const r=$("pm-stage").getBoundingClientRect(); pmGo(PM.page+(e.clientX-r.left<r.width/2?-1:1))};
$("pm-prev").onclick=e=>{e.stopPropagation(); pmGo(PM.page-1)};
$("pm-next").onclick=e=>{e.stopPropagation(); pmGo(PM.page+1)};
document.addEventListener("keydown",e=>{
  if($("present").hidden||$("dlg").open||e.altKey||e.ctrlKey||e.metaKey||e.target.closest("input,select,textarea")) return;
  if(e.key===" "&&e.target.closest("button")) return;  // space still presses a focused button
  const d={ArrowRight:1,ArrowDown:1,PageDown:1," ":1,ArrowLeft:-1,ArrowUp:-1,PageUp:-1}[e.key];
  if(d){e.preventDefault(); pmGo(PM.page+d)}
});

// ---- offline: the service worker (/sw.js) serves the page and what it has read; takes recorded offline wait in IndexedDB
const CACHE="__CACHE__", OFF_HINT="オフライン：解析・原稿の修正・削除はオンラインに戻ってから";
let OFF=null;  // null until the first /api/state answer; true when it came from the cache (or the network is down)
function setOff(v){
  if(v===OFF) return; OFF=v;
  document.body.classList.toggle("off",v); $("offbar").hidden=!v;
  document.querySelectorAll("select.net").forEach(s=>s.disabled=v);
  if(!v) freshToken().then(flushQueue);
}
// controls that need the server stay visible but only point at the banner while offline
document.addEventListener("click",e=>{if(OFF&&e.target.closest(".net")){e.preventDefault(); e.stopImmediatePropagation();
  $("offbar").animate([{transform:"scale(1.04)"},{transform:"none"}],{duration:300})}},true);
async function freshToken(){try{const r=await fetch("/api/token",{cache:"no-store"}); if(r.ok) TOKEN=(await r.json()).token}catch{}}
function idb(mode,fn){return new Promise((res,rej)=>{const o=indexedDB.open("pron",1);
  o.onupgradeneeded=()=>o.result.createObjectStore("takes",{keyPath:"id",autoIncrement:true}); o.onerror=()=>rej(o.error);
  o.onsuccess=()=>{const db=o.result, tx=db.transaction("takes",mode), q=fn(tx.objectStore("takes"));
    tx.oncomplete=()=>{db.close(); res(q.result)}; tx.onerror=tx.onabort=()=>{db.close(); rej(tx.error)}}})}
// A whole take: uploaded now, or kept on the device until the server can be reached again.
async function sendTake(slide,blob){
  if(!OFF){const r=await upload(`/api/takes?slide=${encodeURIComponent(slide)}`,blob); if(!r.net) return r}
  try{const buf=await blob.arrayBuffer(); await idb("readwrite",s=>s.add({t:Date.now(),slide,type:blob.type,buf}))}
  catch(e){  // never lose a take: hand it over as a file instead
    const a=document.createElement("a"); a.href=URL.createObjectURL(blob); a.download=`${slide}-${Date.now()}.${blob.type.split("/")[1]||"webm"}`; a.click();
    return {error:`端末に保存できなかったので、ファイルとして書き出しました: ${e.message||e}`}}
  showQueue(); return {queued:true};
}
let QN=0, qErr="", flushing=false;
async function showQueue(){try{QN=await idb("readonly",s=>s.count())}catch{}
  $("queue").hidden=!QN; $("queue").textContent=`送信待ち ${QN} 件`+(qErr?`（${qErr}）`:"")}
async function flushQueue(){
  if(flushing||OFF) return; flushing=true; qErr="";
  try{for(const q of await idb("readonly",s=>s.getAll())){
    const r=await upload(`/api/takes?slide=${encodeURIComponent(q.slide)}`,new Blob([q.buf],{type:q.type}));
    if(r.net) break;
    if(r.error){qErr=r.error; continue}  // kept, never dropped unsent (e.g. the script was renamed meanwhile)
    await idb("readwrite",s=>s.delete(q.id))}}
  catch{} finally{flushing=false; showQueue()}
}
addEventListener("online",()=>refresh());
// Save for offline: the page fetches into the cache itself, so this works before the service worker controls it.
async function keep(urls){const c=await caches.open(CACHE);
  return (await Promise.allSettled(urls.map(u=>c.add(u)))).filter(x=>x.status==="rejected").length}
async function offSize(){const e=await navigator.storage?.estimate?.().catch(()=>null);
  if(e) $("off-size").textContent=`端末に保存 約 ${(e.usage/1048576).toFixed(1)} MB`}
$("off-save").onclick=async()=>{
  const st=$("off-status"); st.textContent="保存中…";
  // every script's model readings, so switching scripts or turning pages offline still plays them
  const all=await Promise.all(S.scripts.map(async s=>
    ({slide:s.slide, lines:(await (await fetch(`/api/scripts/${encodeURIComponent(s.slide)}`)).json()).lines||[]})));
  const decks=await (await fetch("/api/decks")).json(), deck=PM.deck?.name||decks[0]?.name;
  const wait=all.reduce((n,s)=>n+s.lines.filter(l=>!l.ready).length,0);
  const urls=["/","/api/state","/api/history","/api/decks","/pdfjs/pdf.min.mjs","/pdfjs/pdf.worker.min.mjs",
    ...all.map(s=>`/api/scripts/${encodeURIComponent(s.slide)}`), ...all.map(s=>`/api/model/${encodeURIComponent(s.slide)}`),
    ...all.flatMap(s=>s.lines.flatMap((l,i)=>l.ready&&S.reference_available?[`/model/${encodeURIComponent(s.slide)}/${i+1}?v=${l.key}`]:[])),
    ...(deck?[`/deck/${encodeURIComponent(deck)}`]:[])];
  const bad=await keep(urls);
  st.textContent=`保存しました（${urls.length-bad}/${urls.length} 件${deck?`・スライド ${deck}`:""}）`
    +(wait?`。お手本 ${wait} 文は生成中のため、できてからもう一度保存してください`:""); offSize();
};
async function keepRec(b,id){
  const rid=encodeURIComponent(id); b.textContent="…";
  let bad=await keep([`/audio/${rid}`,`/api/analysis/${rid}`]);
  const d=await (await caches.match(`/api/analysis/${rid}`))?.json();
  if(d?.model) bad+=await keep(d.lines.map(l=>`/model-for/${rid}/${l.line}?v=${l.key}`));
  b.textContent=bad?"!":"✓"; b.title=bad?"一部を保存できませんでした":"オフライン用に保存済み"; offSize();
}
$("off-clear").onclick=async()=>{
  if(!confirm("端末に保存したお手本・録音・分析・スライドを消しますか？（送信待ちの録音は消えません）")) return;
  await caches.delete(CACHE); await keep(["/","/pdfjs/pdf.min.mjs","/pdfjs/pdf.worker.min.mjs"]);  // the page itself stays
  $("off-status").textContent="消しました"; offSize(); loadHistory();
};
if(window.caches){$("off-card").hidden=false; offSize()}
navigator.serviceWorker?.register("/sw.js").then(()=>navigator.storage?.persist?.()).catch(()=>{});
showQueue();

refresh(); setInterval(refresh,500);
if(location.hash.length>1) openAnalysis(decodeURIComponent(location.hash.slice(1)));
</script></body></html>"""

CACHE = "pron-v1"  # bump when the service worker's strategy changes: old caches are dropped on activate
SW = r"""// Service worker: the page and whatever it has read stay usable offline. POSTs always go to the network.
const CACHE="__CACHE__";
self.addEventListener("install",e=>{self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c=>c.addAll(["/","/manifest.webmanifest","/icon-192.png","/icon-180.png",
    "/pdfjs/pdf.min.mjs","/pdfjs/pdf.worker.min.mjs"])))});
self.addEventListener("activate",e=>e.waitUntil((async()=>{
  for(const k of await caches.keys()) if(k.startsWith("pron-")&&k!==CACHE) await caches.delete(k);
  await self.clients.claim()})()));
const put=(key,res)=>caches.open(CACHE).then(c=>c.put(key,res)).catch(()=>{});
const offline=()=>new Response(JSON.stringify({error:"オフライン：まだ端末に保存されていません"}),
  {status:503,headers:{"content-type":"application/json","x-sw-cache":"1"}});
// the page tells a cached answer apart by this header (and then treats itself as offline)
function mark(res){const h=new Headers(res.headers); h.set("x-sw-cache","1");
  return new Response(res.body,{status:res.status,statusText:res.statusText,headers:h})}
// Media elements ask for byte ranges: answer them from the whole cached file (Safari wants 206 replies).
async function ranged(req,res){
  const m=/^bytes=(\d*)-(\d*)$/.exec(req.headers.get("range")||""); if(!m||res.status!==200||!(m[1]||m[2])) return res;
  const buf=await res.arrayBuffer(), n=buf.byteLength, a=m[1]?+m[1]:Math.max(0,n-m[2]), b=m[1]&&m[2]?Math.min(+m[2],n-1):n-1;
  if(a>=n) return new Response(null,{status:416,headers:{"content-range":`bytes */${n}`}});
  const h=new Headers(res.headers); h.set("content-range",`bytes ${a}-${b}/${n}`); h.set("content-length",String(b-a+1));
  return new Response(buf.slice(a,b+1),{status:206,headers:h});
}
const whole=req=>fetch(req.url,{credentials:"same-origin"});  // without the Range header, so it can be cached
// The same URL always holds the same bytes (?v= is the model reading's content key; a take never changes).
async function cacheFirst(req){
  try{let res=await caches.match(req.url);
    if(!res){res=await whole(req); if(res.ok) await put(req.url,res.clone())}
    return await ranged(req,res)}catch{return offline()}
}
// Fresh when the server answers within a few seconds, else the cached copy. Polled JSON is stored at most every 3 s.
const stored={};
async function networkFirst(key,get){
  const net=get().then(res=>{
    if(res.ok&&!(Date.now()-(stored[key]||0)<3000)){stored[key]=Date.now(); put(key,res.clone())}
    return res}); net.catch(()=>{});
  const cached=()=>caches.match(key).then(r=>r&&mark(r));
  try{return (await Promise.race([net,new Promise(r=>setTimeout(r,4000))]))||(await cached())||await net}
  catch{return (await cached())||offline()}
}
self.addEventListener("fetch",e=>{
  const req=e.request, u=new URL(req.url), p=u.pathname;
  if(req.method!=="GET"||u.origin!==location.origin) return;
  // the page: fresh when online (it carries this launch's token), the cached copy offline
  if(req.mode==="navigate"){if(p==="/") e.respondWith(networkFirst("/",()=>fetch(req))); return}
  if(/^\/(pdfjs|model|model-for|audio)\//.test(p)||/^\/(manifest\.webmanifest|icon-\d+\.png)$/.test(p))
    return e.respondWith(cacheFirst(req));
  // a deck can be re-uploaded under the same name
  if(p.startsWith("/deck/")) return e.respondWith(networkFirst(req.url,()=>whole(req)).then(r=>ranged(req,r)));
  if(p.startsWith("/api/")&&p!=="/api/token") return e.respondWith(networkFirst(req.url,()=>fetch(req)));
});
"""


def main():
    # retakes are never kept: clear any left behind by a crash or a hard kill
    for stale in Path(tempfile.gettempdir()).glob("pron-retake-*"):
        stale.unlink(missing_ok=True)
    url = f"http://127.0.0.1:{PORT}/"
    threading.Timer(1.0, webbrowser.open, (url,)).start()
    print(f"発音練習レコーダー: {url}  (Ctrl+C で終了)")
    for name in sorted(h for h in HOSTS if h.endswith(".ts.net")):
        print(f"  スマホなど tailnet から: https://{name}:{PORT}/  (要 `tailscale serve --bg --https={PORT} http://127.0.0.1:{PORT}`)")
    try:
        uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
    finally:
        _drop_retake_file()


if __name__ == "__main__":
    main()
