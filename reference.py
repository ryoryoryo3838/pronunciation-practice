"""Model reading of each script line with a local TTS, cached per line. Two engines, each an optional extra:

- kokoro (default): Kokoro-82M via kokoro-onnx, fast on CPU. `uv sync --extra reference`
  (kokoro-onnx pulls in phonemizer and espeak-ng, both GPL-3.0).
- qwen3: Qwen3-TTS (Apache-2.0) via qwen-tts, GPU recommended; gives clearly rising yes/no questions,
  which Kokoro mostly does not. `uv sync --extra qwen3`.
"""

import hashlib
import json
import os
import threading
import urllib.request
from importlib.util import find_spec
from pathlib import Path

import soundfile as sf

import store

VOICE = os.environ.get("PRON_TTS_VOICE", "af_heart")  # Kokoro voice
QWEN3_MODEL = os.environ.get("PRON_QWEN3_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
QWEN3_SPEAKER = os.environ.get("PRON_QWEN3_SPEAKER", "Aiden")  # American English male
ENGINES = {"kokoro": "kokoro_onnx", "qwen3": "qwen_tts"}  # engine -> package that must be installed
MODEL_DIR = Path(os.environ.get("PRON_TTS_DIR", "~/.cache/pronunciation-practice/kokoro")).expanduser()
# Full-precision model: the int8 export drifts from fp32 (spectral correlation 0.916 per its release notes).
FILES = {"kokoro-v1.0.onnx": "beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
         "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"}
URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/"
_models = {}
_lock = threading.Lock()  # one synthesis at a time: a GPU model is shared by the GUI's worker threads


def installed() -> list[str]:
    return [name for name, pkg in ENGINES.items() if find_spec(pkg)]


def available() -> bool:
    return bool(installed())


def _settings() -> Path:
    return store.DATA / "settings.json"


def engine() -> str:
    """The engine chosen in the app (data/settings.json), falling back to the first one installed."""
    try:
        chosen = json.loads(_settings().read_text(encoding="utf-8")).get("tts")
    except (OSError, ValueError):
        chosen = None
    ok = installed()
    return chosen if chosen in ok else (ok[0] if ok else "kokoro")


def set_engine(name: str):
    if name not in installed():
        raise ValueError(f"not installed: {name}")
    store.DATA.mkdir(parents=True, exist_ok=True)
    _settings().write_text(json.dumps({"tts": name}), encoding="utf-8")


def label(name: str | None = None) -> str:
    name = name or engine()
    return f"kokoro:{VOICE}" if name == "kokoro" else f"qwen3:{QWEN3_MODEL.rsplit('/', 1)[-1]}:{QWEN3_SPEAKER}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _model(name: str) -> Path:
    path = MODEL_DIR / name
    if not path.exists():
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        urllib.request.urlretrieve(URL + name, tmp)
        if _sha256(tmp) != FILES[name]:
            tmp.unlink()
            raise RuntimeError(f"checksum mismatch for {name}")
        tmp.rename(path)
    return path


def _synth(name: str, text: str):
    if name == "kokoro":
        if "kokoro" not in _models:
            from kokoro_onnx import Kokoro

            _models["kokoro"] = Kokoro(str(_model("kokoro-v1.0.onnx")), str(_model("voices-v1.0.bin")))
        return _models["kokoro"].create(text, voice=VOICE, lang="en-us")
    if "qwen3" not in _models:
        import torch
        from qwen_tts import Qwen3TTSModel

        gpu = torch.cuda.is_available()
        _models["qwen3"] = Qwen3TTSModel.from_pretrained(
            QWEN3_MODEL, device_map="cuda:0" if gpu else "cpu", dtype=torch.bfloat16 if gpu else torch.float32)
    wavs, sr = _models["qwen3"].generate_custom_voice(text=text, language="English", speaker=QWEN3_SPEAKER)
    return wavs[0], sr


def key(text: str, name: str | None = None) -> str:
    name = name or engine()
    # Kokoro keeps its original key so readings made before engines existed stay valid.
    prefix = VOICE if name == "kokoro" else label(name)
    return hashlib.sha256(f"{prefix}\n{text}".encode()).hexdigest()[:16]


def line_audio(text: str, name: str | None = None) -> Path:
    """WAV of the model reading, generated once per (engine, voice, line)."""
    name = name or engine()
    path = store.DATA / "reference" / f"{key(text, name)}.wav"
    if not path.exists():
        with _lock:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                x, sr = _synth(name, text)
                tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp.wav")  # GUI and server may race on a line
                sf.write(tmp, x, sr)
                tmp.replace(path)
    return path


def phonemes(text: str) -> str | None:
    """espeak-ng's IPA for the line (American English); needs the kokoro extra, else None."""
    if not find_spec("kokoro_onnx"):
        return None
    from kokoro_onnx.tokenizer import Tokenizer

    return Tokenizer().phonemize(text, "en-us")
