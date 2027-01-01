from __future__ import annotations

import json
import pitch_store
import activity_log
import time
import os
import re
import uuid
import subprocess
import threading
import zipfile
import shutil
import mimetypes
import math
import hashlib
import unicodedata
from korean_pronunciation import pronounce
from transcript_scripts import parse_exclusions, filter_clips
from audio_analysis import read_audio, envelope, pitch
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, List, Tuple
from concurrent.futures import ThreadPoolExecutor, Future

from fastapi import FastAPI, File, Form, UploadFile, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.background import BackgroundTask


# =========================
# Paths / App
# =========================
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("SOURCE_EXTRACTOR_DATA_DIR", BASE_DIR)).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_PATH = DATA_DIR / "data.json"
UPLOAD_DIR = DATA_DIR / "uploads"
CACHE_DIR = DATA_DIR / "clips_cache"

EXPORT_DIR = DATA_DIR / "exports"
IMPORT_DIR = DATA_DIR / "imports_tmp"
WAVEFORM_DIR = DATA_DIR / "waveform_cache"

UPLOAD_DIR.mkdir(exist_ok=True)
CACHE_DIR.mkdir(exist_ok=True)
EXPORT_DIR.mkdir(exist_ok=True)
IMPORT_DIR.mkdir(exist_ok=True)
WAVEFORM_DIR.mkdir(exist_ok=True)

app = FastAPI(title="Voice Search App")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# =========================
# Whisper model config
# =========================
WHISPER_MODEL_NAME = os.environ.get("WHISPER_MODEL", "small")
WHISPER_DEVICE = os.environ.get("WHISPER_DEVICE", "cpu")   # "cuda" 가능
WHISPER_COMPUTE = os.environ.get("WHISPER_COMPUTE", "int8")  # cpu면 int8 권장

_whisper_model: Optional[WhisperModel] = None

DATA_LOCK = threading.Lock()

def save_data_atomic(data: Dict[str, Any]):
    tmp = DATA_PATH.with_name(DATA_PATH.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(6):
        try:
            tmp.replace(DATA_PATH)
            return
        except PermissionError as exc:
            audit('data_save_retry', attempt=attempt+1, error=str(exc), data_path=str(DATA_PATH))
            if attempt == 5:
                audit('data_save_failed', recovery_path=str(tmp), error=str(exc))
                raise
            time.sleep(0.05 * (2 ** attempt))


def audit(action, **fields):
    activity_log.event(DATA_DIR, action, **fields)


def get_whisper_model() -> WhisperModel:
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        _whisper_model = WhisperModel(
            WHISPER_MODEL_NAME,
            device=WHISPER_DEVICE,
            compute_type=WHISPER_COMPUTE,
        )
    return _whisper_model


# =========================
# STT Executor (병렬 처리)
# =========================
def _default_workers() -> int:
    c = os.cpu_count() or 4
    # CPU면 너무 과하면 오히려 느려져서 1~4 정도가 안정적
    return max(1, min(4, c))


EXECUTOR = ThreadPoolExecutor(max_workers=int(os.environ.get("STT_WORKERS", _default_workers())))

# =========================
# In-memory Job store (취소/미래객체 포함)
# =========================
JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()


class GravelJob:
    @staticmethod
    def default(job_id: str) -> Dict[str, Any]:
        return {
            "job_id": job_id,
            "status": "queued",      # queued | running | done | error | cancelled
            "progress": 0,           # 0~100
            "message": "대기중...",
            "clips_created": 0,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }


def set_job(job_id: str, **kwargs):
    with JOBS_LOCK:
        JOBS.setdefault(job_id, GravelJob.default(job_id)).update(kwargs)


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if not j:
            return None
        out = dict(j)
        out.pop("_cancel_event", None)
        out.pop("_future", None)
        return out


def _get_cancel_event(job_id: str) -> threading.Event:
    with JOBS_LOCK:
        j = JOBS.setdefault(job_id, GravelJob.default(job_id))
        ev = j.get("_cancel_event")
        if isinstance(ev, threading.Event):
            return ev
        ev = threading.Event()
        j["_cancel_event"] = ev
        return ev


def _set_future(job_id: str, fut: Future):
    with JOBS_LOCK:
        j = JOBS.setdefault(job_id, GravelJob.default(job_id))
        j["_future"] = fut


def _get_future(job_id: str) -> Optional[Future]:
    with JOBS_LOCK:
        j = JOBS.get(job_id) or {}
        fut = j.get("_future")
        return fut if isinstance(fut, Future) else None


# =========================
# Data utils (json DB) - 깨진 JSON 자동 복구
# =========================
def load_data() -> Dict[str, Any]:
    # A read failure must never become an empty database. In particular,
    # Windows may temporarily deny access to a perfectly valid JSON file.
    try:
        txt = DATA_PATH.read_text(encoding="utf-8-sig")
        data = json.loads(txt)
        if not isinstance(data, dict):
            raise ValueError("데이터 최상위 구조가 객체가 아닙니다.")
        for key in ("profiles", "audios", "clips"):
            if not isinstance(data.get(key), list):
                raise ValueError(f"{key} 목록이 없거나 올바르지 않습니다.")
        return data
    except FileNotFoundError as exc:
        # Only a genuinely new installation may start with empty data.
        if not any(DATA_DIR.glob("data.broken.*.json")) and not any(UPLOAD_DIR.iterdir()):
            return {"profiles": [], "audios": [], "clips": []}
        raise HTTPException(status_code=503, detail="data.json이 없지만 기존 데이터가 남아 있습니다. 앱을 종료하고 데이터 파일을 복구해 주세요.") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=f"저장 데이터 읽기 실패. 원본은 변경하지 않았습니다. 앱을 종료하고 data.json을 확인해 주세요. ({type(exc).__name__})") from exc



def save_data(data: Dict[str, Any]):
    # 기존처럼 바로 write_text 하지 말고 원자적으로 교체
    save_data_atomic(data)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# =========================
# Filename helper (다운로드 파일명 깔끔하게)
# =========================
def make_safe_filename(base: str, fallback: str = "clip", max_len: int = 80) -> str:
    s = (base or "").strip()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r'[\\/:*?"<>|]', "", s)
    s = s.strip(" .")
    if not s:
        s = fallback
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    return s


# =========================
# Audio tools (ffmpeg)
# =========================
def ffprobe_duration(path: Path) -> float:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            stderr=subprocess.STDOUT, timeout=60
        ).decode("utf-8").strip()
        return float(out) if out else 0.0
    except Exception:
        return 0.0


def extract_clip(src: Path, start_s: float, end_s: float, dst: Path):
    """
    -to 대신 -t(길이) 사용: '항상 2초로 잘림' 같은 문제를 근본 차단
    """
    dst.parent.mkdir(parents=True, exist_ok=True)

    start_s = max(0.0, float(start_s))
    end_s = max(start_s + 0.01, float(end_s))
    dur_s = max(0.01, end_s - start_s)

    subprocess.check_call([
        "ffmpeg", "-y",
        "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-ss", f"{start_s:.3f}",
        "-t", f"{dur_s:.3f}",
        "-vn",
        "-acodec", "pcm_s16le",
        "-ar", "44100",
        "-ac", "2",
        str(dst)
    ])


def audio_timeline_source(src: Path) -> Path:
    """Return the source used for waveform, preview and manual clip timing.

    app_fixed replaces this with its canonical sample-timed FLAC provider. The
    fallback keeps app.py usable on its own.
    """
    return src

# Export must never transcode an unopened source just to look for old caches.
audio_timeline_cached_source = audio_timeline_source


def ensure_clip_cache(clip: Dict[str, Any], audio: Dict[str, Any]) -> Path:
    clip_id = str(clip.get("id") or "clip")
    start_s = float(clip["start_s"])
    end_s = float(clip["end_s"])
    cache_name = f"{clip_id}_{start_s:.6f}_{end_s:.6f}.wav"
    cache_path = CACHE_DIR / cache_name

    if cache_path.exists() and cache_path.stat().st_size > 0:
        return cache_path

    src = UPLOAD_DIR / str(audio["path"])
    if not src.exists():
        raise FileNotFoundError("원본 파일이 없어요.")

    tmp = cache_path.with_name(f".{cache_path.stem}.{uuid.uuid4().hex}.tmp.wav")
    try:
        extract_clip(src, start_s, end_s, tmp)
        tmp.replace(cache_path)
    finally:
        tmp.unlink(missing_ok=True)

    return cache_path


# =========================
# Common sanitize
# =========================
def sanitize_text_keep_unicode(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"\s+", "", s)
    return s


# =========================
# Korean normalize (basic + sound)
# =========================
_CHO = list("ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ")
_JUNG = list("ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ")
_JONG = [""] + list("ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ")


def is_hangul_syllable(ch: str) -> bool:
    return 0xAC00 <= ord(ch) <= 0xD7A3


def sanitize_for_ko(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"[\"'.,!?(){}\[\]:;~`@#$%^&*+=/\\|<>—\-]", "", s)
    return s


def hangul_to_jamo(s: str) -> str:
    out = []
    for ch in s:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            idx = code - 0xAC00
            cho = idx // 588
            jung = (idx % 588) // 28
            jong = idx % 28
            out.append(_CHO[cho])
            out.append(_JUNG[jung])
            if _JONG[jong]:
                out.append(_JONG[jong])
        else:
            if ch.isalnum():
                out.append(ch.lower())
    return "".join(out)


def norm_basic(s: str) -> str:
    return hangul_to_jamo(sanitize_for_ko(s))


JONG_TO_ONSET = {
    "ㄱ": "ㄱ", "ㄲ": "ㄲ", "ㄳ": "ㄱ",
    "ㄴ": "ㄴ", "ㄵ": "ㄴ", "ㄶ": "ㄴ",
    "ㄷ": "ㄷ",
    "ㄹ": "ㄹ", "ㄺ": "ㄹ", "ㄻ": "ㄹ", "ㄼ": "ㄹ", "ㄽ": "ㄹ", "ㄾ": "ㄹ", "ㄿ": "ㄹ", "ㅀ": "ㄹ",
    "ㅁ": "ㅁ",
    "ㅂ": "ㅂ", "ㅄ": "ㅂ",
    "ㅅ": "ㅅ", "ㅆ": "ㅆ",
    "ㅇ": "ㅇ",
    "ㅈ": "ㅈ", "ㅊ": "ㅊ",
    "ㅋ": "ㅋ", "ㅌ": "ㅌ", "ㅍ": "ㅍ",
    "ㅎ": "ㅎ",
}


def simplify_final_for_pron(jong: str) -> str:
    if not jong:
        return ""
    return JONG_TO_ONSET.get(jong, jong)


def decompose_syllables_ko(s: str) -> List[Dict[str, str]]:
    s2 = sanitize_for_ko(s)
    items: List[Dict[str, str]] = []
    for ch in s2:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            idx = code - 0xAC00
            cho = _CHO[idx // 588]
            jung = _JUNG[(idx % 588) // 28]
            jong = _JONG[idx % 28]
            items.append({"type": "hangul", "cho": cho, "jung": jung, "jong": jong})
        else:
            if ch.isalnum():
                items.append({"type": "other", "val": ch})
    return items


def apply_liaison(items: List[Dict[str, str]]) -> None:
    for i in range(len(items) - 1):
        a = items[i]
        b = items[i + 1]
        if a.get("type") != "hangul" or b.get("type") != "hangul":
            continue
        if not a.get("jong"):
            continue
        if b.get("cho") != "ㅇ":
            continue
        move = JONG_TO_ONSET.get(a["jong"], "")
        if not move:
            continue
        b["cho"] = move
        a["jong"] = ""


def apply_assimilation(items: List[Dict[str, str]]) -> None:
    nasal_next = {"ㄴ", "ㅁ"}
    velar = {"ㄱ", "ㅋ", "ㄲ", "ㄳ", "ㄺ"}
    alveolar = {"ㄷ", "ㅅ", "ㅆ", "ㅈ", "ㅊ", "ㅌ", "ㅎ"}
    labial = {"ㅂ", "ㅍ", "ㅄ"}

    for i in range(len(items) - 1):
        a = items[i]
        b = items[i + 1]
        if a.get("type") != "hangul" or b.get("type") != "hangul":
            continue

        jong = a.get("jong") or ""
        if not jong:
            continue

        jong_rep = simplify_final_for_pron(jong)
        next_cho = b.get("cho") or ""

        if jong_rep == "ㄴ" and next_cho == "ㄹ":
            a["jong"] = "ㄹ"
            b["cho"] = "ㄹ"
            continue
        if jong_rep == "ㄹ" and next_cho == "ㄴ":
            a["jong"] = "ㄹ"
            b["cho"] = "ㄹ"
            continue

        if next_cho in nasal_next:
            if jong in velar:
                a["jong"] = "ㅇ"
            elif jong in alveolar:
                a["jong"] = "ㄴ"
            elif jong in labial:
                a["jong"] = "ㅁ"


def syllables_to_jamo(items: List[Dict[str, str]]) -> str:
    out = []
    for it in items:
        if it["type"] == "other":
            out.append(it["val"])
        else:
            out.append(it["cho"])
            out.append(it["jung"])
            if it["jong"]:
                out.append(it["jong"])
    return "".join(out)


def norm_ko_sound(s: str) -> str:
    return norm_basic(pronounce(s)).replace("ㅐ", "ㅔ")


# =========================
# Continuous phoneme normalize (Hangul + compatibility jamo + romanization)
# =========================
_PHONE_VOWELS = {
    "yae": "ㅒ", "yeo": "ㅕ", "wae": "ㅙ", "weo": "ㅝ",
    "ae": "ㅐ", "eo": "ㅓ", "eu": "ㅡ", "oe": "ㅚ", "ui": "ㅢ",
    "ya": "ㅑ", "ye": "ㅖ", "yo": "ㅛ", "yu": "ㅠ",
    "wa": "ㅘ", "wo": "ㅝ", "we": "ㅞ", "wi": "ㅟ",
    "a": "ㅏ", "e": "ㅔ", "i": "ㅣ", "o": "ㅗ", "u": "ㅜ",
}
_PHONE_CONSONANTS = {
    "kk": "ㄲ", "tt": "ㄸ", "pp": "ㅃ", "ss": "ㅆ", "jj": "ㅉ",
    "ch": "ㅊ", "ng": "ㅇ",
    "g": "ㄱ", "k": "ㅋ", "n": "ㄴ", "d": "ㄷ", "t": "ㅌ",
    "r": "ㄹ", "l": "ㄹ", "m": "ㅁ", "b": "ㅂ", "p": "ㅍ",
    "s": "ㅅ", "j": "ㅈ", "h": "ㅎ",
}
_PHONE_ROMA = sorted(
    {**_PHONE_VOWELS, **_PHONE_CONSONANTS}.items(),
    key=lambda item: len(item[0]), reverse=True,
)
_COMPAT_JAMO = set(_CHO + _JUNG + _JONG[1:])
_LOOSE_PHONE = {
    "ㄲ": "ㄱ", "ㅋ": "ㄱ",
    "ㄸ": "ㄷ", "ㅌ": "ㄷ",
    "ㅃ": "ㅂ", "ㅍ": "ㅂ",
    "ㅆ": "ㅅ",
    "ㅉ": "ㅈ", "ㅊ": "ㅈ",
}


def roman_to_ko_phones(text: str) -> str:
    """Greedy RR-like input parser: `u do`, `udo` -> `ㅜㄷㅗ`."""
    raw = re.sub(r"[^a-z]", "", (text or "").lower())
    out: List[str] = []
    i = 0
    while i < len(raw):
        for key, phone in _PHONE_ROMA:
            if raw.startswith(key, i):
                out.append(phone)
                i += len(key)
                break
        else:
            i += 1
    return "".join(out)


def continuous_boundary_query(text: str):
    """A leading standalone consonant requests a written coda boundary.

    ㄴ아 / ㄴ 아 / ㄴ"아" / n 아 / n a are boundary queries; 나 / na
    retain ordinary phone search. Keep this constraint outside fuzzy scoring.
    """
    raw = unicodedata.normalize('NFC', text or '').strip().lower()
    match = re.fullmatch(r'([ㄱ-ㅎ])\s*["“\']?(.+?)["”\']?', raw)
    if match:
        coda, tail = match.groups()
        if coda not in _JONG[1:]: return None
    else:
        match = re.fullmatch(r'(ng|kk|ss|[gkndtrlmbpsjch])(?:\s+|(?=[가-힣"“]))["“\']?(.+?)["”\']?', raw)
        if not match: return None
        coda = _PHONE_CONSONANTS.get(match[1])
        tail = match[2]
        if coda not in _JONG[1:]: return None
    tail = norm_continuous_phones(tail)
    return (coda, tail) if tail else None


def matches_continuous_boundary(text: str, boundary) -> bool:
    coda, tail = boundary
    # Preserve original syllables: G2P liaison turns e.g. '신아' into '시나'
    # and would erase the very coda origin the user explicitly requested.
    raw = unicodedata.normalize('NFC', text or '')
    for match in re.finditer(r'([가-힣])\s*(?=[가-힣])', raw):
        final = _JONG[(ord(match[1]) - 0xAC00) % 28]
        if final != coda: continue
        following = re.match(r'[가-힣]+(?:[ \t]+[가-힣]+)*', raw[match.end():])
        if following and norm_continuous_phones(following[0]).startswith(tail):
            return True
    return False


def norm_continuous_phones(text: str, loose: bool = False) -> str:
    """Flatten spoken Korean into a substring-searchable phone stream.

    Silent onset ㅇ is omitted, so `u do`, `우도`, and `ㅜ도` share exactly
    the same key. Final ㅇ remains an audible /ng/ phone.
    """
    text = pronounce(unicodedata.normalize("NFC", text or ""))
    items = decompose_syllables_ko(text)
    phones: List[str] = []
    for item in items:
        if item["type"] == "hangul":
            onset = item.get("cho") or ""
            if onset != "ㅇ":
                phones.append(onset)
            phones.append(item.get("jung") or "")
            final = simplify_final_for_pron(item.get("jong") or "")
            if final:
                phones.append(final)
            continue
        value = item.get("val") or ""
        if value in _COMPAT_JAMO:
            phones.append(value)
        elif re.fullmatch(r"[A-Za-z]", value):
            # Consecutive letters were split by decompose_syllables_ko, so the
            # complete Latin runs are handled below instead.
            continue

    # Preserve the original order for mixed input such as `ㅜ do`: replace
    # each Latin run in-place, while Hangul/jamo were already normalized above.
    if re.search(r"[A-Za-z]", text):
        phones = []
        for part in re.findall(r"[A-Za-z]+|[^A-Za-z]+", text):
            if re.fullmatch(r"[A-Za-z]+", part):
                phones.extend(roman_to_ko_phones(part))
            else:
                subitems = decompose_syllables_ko(part)
                for item in subitems:
                    if item["type"] == "hangul":
                        onset = item.get("cho") or ""
                        if onset != "ㅇ": phones.append(onset)
                        phones.append(item.get("jung") or "")
                        final = simplify_final_for_pron(item.get("jong") or "")
                        if final: phones.append(final)
                    elif (item.get("val") or "") in _COMPAT_JAMO:
                        phones.append(item["val"])
    result = "".join(phones)
    if loose:
        result = "".join(_LOOSE_PHONE.get(phone, phone) for phone in result)
    return result.replace("ㅐ", "ㅔ")


# =========================
# Japanese normalize + input conversions
# =========================
def is_hiragana(ch: str) -> bool:
    return 0x3040 <= ord(ch) <= 0x309F


def is_katakana(ch: str) -> bool:
    return 0x30A0 <= ord(ch) <= 0x30FF


def kata_to_hira(ch: str) -> str:
    code = ord(ch)
    if 0x30A1 <= code <= 0x30F6:
        return chr(code - 0x60)
    return ch


def jp_kana_norm(text: str) -> str:
    t = sanitize_text_keep_unicode(text)
    out = []
    for ch in t:
        if is_katakana(ch):
            out.append(kata_to_hira(ch))
        elif is_hiragana(ch):
            out.append(ch)
        elif ch == "ー":
            pass
    return "".join(out)


_ROMAJI_TABLE = [
    ("kya", "きゃ"), ("kyu", "きゅ"), ("kyo", "きょ"),
    ("gya", "ぎゃ"), ("gyu", "ぎゅ"), ("gyo", "ぎょ"),
    ("sha", "しゃ"), ("shu", "しゅ"), ("sho", "しょ"),
    ("sya", "しゃ"), ("syu", "しゅ"), ("syo", "しょ"),
    ("ja", "じゃ"), ("ju", "じゅ"), ("jo", "じょ"),
    ("jya", "じゃ"), ("jyu", "じゅ"), ("jyo", "じょ"),
    ("cha", "ちゃ"), ("chu", "ちゅ"), ("cho", "ちょ"),
    ("tya", "ちゃ"), ("tyu", "ちゅ"), ("tyo", "ちょ"),
    ("nya", "にゃ"), ("nyu", "にゅ"), ("nyo", "にょ"),
    ("hya", "ひゃ"), ("hyu", "ひゅ"), ("hyo", "ひょ"),
    ("bya", "びゃ"), ("byu", "びゅ"), ("byo", "びょ"),
    ("pya", "ぴゃ"), ("pyu", "ぴゅ"), ("pyo", "ぴょ"),
    ("mya", "みゃ"), ("myu", "みゅ"), ("myo", "みょ"),
    ("rya", "りゃ"), ("ryu", "りゅ"), ("ryo", "りょ"),
    ("shi", "し"), ("chi", "ち"), ("tsu", "つ"),
    ("fu", "ふ"),
    ("ka", "か"), ("ki", "き"), ("ku", "く"), ("ke", "け"), ("ko", "こ"),
    ("sa", "さ"), ("si", "し"), ("su", "す"), ("se", "せ"), ("so", "そ"),
    ("ta", "た"), ("ti", "ち"), ("tu", "つ"), ("te", "て"), ("to", "と"),
    ("na", "な"), ("ni", "に"), ("nu", "ぬ"), ("ne", "ね"), ("no", "の"),
    ("ha", "は"), ("hi", "ひ"), ("hu", "ふ"), ("he", "へ"), ("ho", "ほ"),
    ("ma", "ま"), ("mi", "み"), ("mu", "む"), ("me", "め"), ("mo", "も"),
    ("ya", "や"), ("yu", "ゆ"), ("yo", "よ"),
    ("ra", "ら"), ("ri", "り"), ("ru", "る"), ("re", "れ"), ("ro", "ろ"),
    ("wa", "わ"), ("wo", "を"),
    ("ga", "が"), ("gi", "ぎ"), ("gu", "ぐ"), ("ge", "げ"), ("go", "ご"),
    ("za", "ざ"), ("zi", "じ"), ("zu", "ず"), ("ze", "ぜ"), ("zo", "ぞ"),
    ("da", "だ"), ("di", "ぢ"), ("du", "づ"), ("de", "で"), ("do", "ど"),
    ("ba", "ば"), ("bi", "び"), ("bu", "ぶ"), ("be", "べ"), ("bo", "ぼ"),
    ("pa", "ぱ"), ("pi", "ぴ"), ("pu", "ぷ"), ("pe", "ぺ"), ("po", "ぽ"),
    ("a", "あ"), ("i", "い"), ("u", "う"), ("e", "え"), ("o", "お"),
    ("n", "ん"),
]


def romaji_to_hiragana(s: str) -> str:
    x = re.sub(r"[^a-z]", "", (s or "").lower())
    if not x:
        return ""
    out = []
    i = 0
    while i < len(x):
        if i + 1 < len(x) and x[i] == x[i + 1] and x[i] in "kstphgzbdrjmc":
            out.append("っ")
            i += 1
            continue
        matched = False
        for key, val in _ROMAJI_TABLE:
            if x.startswith(key, i):
                out.append(val)
                i += len(key)
                matched = True
                break
        if not matched:
            i += 1
    return "".join(out)


def hangul_syllable_to_chojung(ch: str) -> Optional[Tuple[str, str]]:
    if not is_hangul_syllable(ch):
        return None
    idx = ord(ch) - 0xAC00
    cho = _CHO[idx // 588]
    jung = _JUNG[(idx % 588) // 28]
    return cho, jung


KO_ONSET_TO_ROMA = {
    "ㅇ": "", "ㄱ": "g", "ㄲ": "k", "ㅋ": "k",
    "ㄴ": "n", "ㄷ": "d", "ㄸ": "t", "ㅌ": "t",
    "ㄹ": "r", "ㅁ": "m", "ㅂ": "b", "ㅃ": "p", "ㅍ": "p",
    "ㅅ": "s", "ㅆ": "s", "ㅈ": "j", "ㅉ": "ch", "ㅊ": "ch",
    "ㅎ": "h",
}
KO_VOWEL_TO_ROMA = {
    "ㅏ": "a", "ㅐ": "e", "ㅑ": "ya", "ㅒ": "ya",
    "ㅓ": "o", "ㅔ": "e", "ㅕ": "yo", "ㅖ": "ye",
    "ㅗ": "o", "ㅘ": "wa", "ㅙ": "we", "ㅚ": "o",
    "ㅛ": "yo", "ㅜ": "u", "ㅝ": "wo", "ㅞ": "we", "ㅟ": "wi",
    "ㅠ": "yu", "ㅡ": "u", "ㅢ": "i", "ㅣ": "i",
}


def hangul_to_hiragana_guess(s: str) -> str:
    s2 = sanitize_text_keep_unicode(s)
    romaji = []
    for ch in s2:
        cj = hangul_syllable_to_chojung(ch)
        if not cj:
            if ("a" <= ch.lower() <= "z"):
                romaji.append(ch.lower())
            continue
        cho, jung = cj
        r1 = KO_ONSET_TO_ROMA.get(cho, "")
        r2 = KO_VOWEL_TO_ROMA.get(jung, "")
        romaji.append(r1 + r2)
    return romaji_to_hiragana("".join(romaji))


# =========================
# Scoring
# =========================
def score_contains(needle: str, hay: str) -> int:
    if not needle:
        return 0
    if needle in hay:
        return 100
    return 0


# =========================
# Pages
# =========================
@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    static_files = tuple(BASE_DIR / "static" / name for name in ("style.css", "app.js", "audio_plot.js", "editor_transport.js", "desktop_ui.js", "stt_control.js", "stt_settings.css"))
    asset_version = max((path.stat().st_mtime_ns for path in static_files), default=0)
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"asset_version": asset_version}
    )
    # The HTML must always point at the current JS/CSS pair. Otherwise a browser
    # can combine a newly updated template with an old cached script, leaving
    # newly added controls visible but non-functional.
    response.headers["Cache-Control"] = "no-store"
    return response


# =========================
# Profiles API
# =========================
@app.get("/api/profiles")
def api_get_profiles():
    return {"profiles": load_data()["profiles"]}


@app.post("/api/profiles")
def api_create_profile(name: str = Form(...)):
    name = (name or "").strip()
    if not name:
        return JSONResponse({"error": "프로필 이름이 비어있어요."}, status_code=400)

    pid = str(uuid.uuid4())
    with DATA_LOCK:
        data = load_data()
        data["profiles"].append({"id": pid, "name": name, "created_at": now_iso()})
        save_data(data)
    return {"ok": True, "profile": {"id": pid, "name": name}}


@app.post("/api/profiles/{profile_id}/rename")
def api_rename_profile(profile_id: str, name: str = Form(...)):
    name = name.strip()
    if not name:
        raise HTTPException(400, "프로필 이름을 입력하세요.")
    with DATA_LOCK:
        data = load_data()
        profile = next((p for p in data['profiles'] if p['id'] == profile_id), None)
        if profile is None:
            raise HTTPException(404, "프로필을 찾을 수 없어요.")
        profile['name'] = name
        save_data(data)
    return {'ok': True, 'profile': profile}


@app.delete("/api/profiles/{profile_id}")
def api_delete_profile(profile_id: str):
    with DATA_LOCK:
        audio_ids = {a['id'] for a in load_data()['audios'] if a.get('profile_id') == profile_id}
        with JOBS_LOCK:
            if any(j.get('audio_id') in audio_ids and
                   (j.get('status') in ('queued', 'running') or
                    (j.get('_future') is not None and not j['_future'].done()))
                   for j in JOBS.values()):
                return JSONResponse({'error':'이 프로필의 분석 작업이 끝난 뒤 삭제해 주세요.'}, status_code=409)
        return _delete_profile_locked(profile_id)


def _delete_profile_locked(profile_id: str):
    data = load_data()
    if not any(p["id"] == profile_id for p in data["profiles"]):
        return JSONResponse({"error": "프로필을 찾을 수 없어요."}, status_code=404)

    clips_to_delete = [c for c in data["clips"] if c.get("profile_id") == profile_id]
    audio_ids = {a['id'] for a in data['audios'] if a.get('profile_id') == profile_id}

    data["profiles"] = [p for p in data["profiles"] if p.get("id") != profile_id]
    data["clips"] = [c for c in data["clips"] if c.get("profile_id") != profile_id]

    audios_to_delete = [a for a in data["audios"] if a.get("id") in audio_ids]
    data["audios"] = [a for a in data["audios"] if a.get("id") not in audio_ids]

    save_data(data)

    try:
        for c in clips_to_delete:
            cid = c.get("id")
            if cid:
                for f in CACHE_DIR.glob(f"{cid}_*.wav"):
                    f.unlink(missing_ok=True)
    except Exception:
        pass

    try:
        for a in audios_to_delete:
            path = a.get("path")
            if path:
                (UPLOAD_DIR / path).unlink(missing_ok=True)
            audio_id = a.get("id")
            if audio_id:
                for f in WAVEFORM_DIR.glob(f"{audio_id}_*.png"):
                    f.unlink(missing_ok=True)
    except Exception:
        pass

    return {"ok": True, "deleted_clips": len(clips_to_delete), "deleted_audios": len(audios_to_delete)}


# =========================
# Clips API  (⚠️ bulk routes MUST come BEFORE /api/clips/{clip_id})
# =========================
class BulkDeleteRequest(BaseModel):
    clip_ids: List[str]


class ManualClipRequest(BaseModel):
    profile_id: str
    audio_id: str
    start_s: float
    end_s: float
    transcript: str = ""


def _bulk_delete_impl(clip_ids: List[str]) -> Dict[str, Any]:
    clip_ids = [x for x in (clip_ids or []) if isinstance(x, str) and x.strip()]
    clip_ids = list(dict.fromkeys(clip_ids))  # unique keep order
    if not clip_ids:
        return {"ok": True, "deleted": 0}

    data = load_data()
    id_set = set(clip_ids)

    existing = [c for c in data["clips"] if c.get("id") in id_set]
    if not existing:
        return {"ok": True, "deleted": 0}

    data["clips"] = [c for c in data["clips"] if c.get("id") not in id_set]
    save_data(data)

    for cid in clip_ids:
        try:
            for f in CACHE_DIR.glob(f"{cid}_*.wav"):
                f.unlink(missing_ok=True)
        except Exception:
            pass

    return {"ok": True, "deleted": len(existing)}


@app.post("/api/clips/bulk_delete")
def api_bulk_delete_clips_compat(req: BulkDeleteRequest):
    return _bulk_delete_impl(req.clip_ids)


@app.post("/api/clips/bulk-delete")
def api_bulk_delete_clips(req: BulkDeleteRequest):
    return _bulk_delete_impl(req.clip_ids)


@app.post("/api/clips/bulk_download")
def api_bulk_download_clips(req: BulkDeleteRequest):
    clip_ids = [x for x in (req.clip_ids or []) if isinstance(x, str) and x.strip()]
    clip_ids = list(dict.fromkeys(clip_ids))
    if not clip_ids:
        return JSONResponse({"error": "다운로드할 클립을 선택하세요."}, status_code=400)
    if len(clip_ids) > 5000:
        return JSONResponse({"error": "한 번에 최대 5000개까지 추출할 수 있어요."}, status_code=400)

    data = load_data()
    clips_by_id = {c.get("id"): c for c in data.get("clips", [])}
    audios_by_id = {a.get("id"): a for a in data.get("audios", [])}

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_name = f"voice_clips_{stamp}.zip"
    download_id = uuid.uuid4().hex
    zip_path = EXPORT_DIR / f"batch_{download_id}_{zip_name}"
    name_counts: Dict[str, int] = {}
    written = 0

    try:
        # WAV is already PCM, so storing it is faster than trying to deflate it.
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as z:
            for clip_id in clip_ids:
                clip = clips_by_id.get(clip_id)
                if not clip:
                    continue
                audio = audios_by_id.get(clip.get("audio_id"))
                if not audio:
                    continue

                wav_path = ensure_clip_cache(clip, audio)
                safe_base = make_safe_filename(
                    (clip.get("transcript") or "").strip(),
                    fallback="clip",
                    max_len=80,
                )
                name_counts[safe_base] = name_counts.get(safe_base, 0) + 1
                index = name_counts[safe_base]
                arcname = f"{safe_base}.wav" if index == 1 else f"{safe_base} ({index}).wav"
                z.write(wav_path, arcname=arcname)
                written += 1
    except (OSError, subprocess.CalledProcessError) as exc:
        zip_path.unlink(missing_ok=True)
        return JSONResponse({"error": f"일괄 추출 실패: {exc}"}, status_code=500)

    if written == 0:
        zip_path.unlink(missing_ok=True)
        return JSONResponse({"error": "추출할 수 있는 클립이 없어요."}, status_code=404)

    return {
        "ok": True,
        "count": written,
        "filename": zip_name,
        "download_url": f"/api/clips/bulk_download/{download_id}",
    }


@app.get("/api/clips/bulk_download/{download_id}")
def api_get_bulk_download(download_id: str):
    if not re.fullmatch(r"[0-9a-f]{32}", download_id or ""):
        return JSONResponse({"error": "잘못된 다운로드 ID예요."}, status_code=400)

    matches = list(EXPORT_DIR.glob(f"batch_{download_id}_voice_clips_*.zip"))
    if len(matches) != 1:
        return JSONResponse({"error": "다운로드 파일이 없거나 이미 사용됐어요."}, status_code=404)

    zip_path = matches[0]
    prefix = f"batch_{download_id}_"
    zip_name = zip_path.name[len(prefix):]
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=zip_name,
        background=BackgroundTask(zip_path.unlink, missing_ok=True),
    )


@app.post("/api/clips/manual")
def api_create_manual_clip(req: ManualClipRequest):
    raw_start = float(req.start_s)
    raw_end = float(req.end_s)
    if not math.isfinite(raw_start) or not math.isfinite(raw_end):
        return JSONResponse({"error": "올바른 시작/끝 시간을 입력하세요."}, status_code=400)
    start_s = max(0.0, raw_start)
    end_s = raw_end
    if end_s - start_s < 0.01:
        return JSONResponse({"error": "구간 길이는 최소 0.01초여야 해요."}, status_code=400)

    with DATA_LOCK:
        data = load_data()
        if not any(p.get("id") == req.profile_id for p in data.get("profiles", [])):
            return JSONResponse({"error": "프로필을 찾을 수 없어요."}, status_code=404)

        audio = next((a for a in data.get("audios", []) if a.get("id") == req.audio_id), None)
        if not audio or audio.get("profile_id") != req.profile_id:
            return JSONResponse({"error": "현재 프로필의 원본 오디오가 아니에요."}, status_code=404)

        src = UPLOAD_DIR / str(audio.get("path") or "")
        if not src.exists():
            return JSONResponse({"error": "원본 파일이 없어요."}, status_code=404)

        duration = ffprobe_duration(audio_timeline_source(src))
        if duration > 0:
            end_s = min(end_s, duration)
        if end_s - start_s < 0.01:
            return JSONResponse({"error": "선택 구간이 원본 길이를 벗어났어요."}, status_code=400)

        transcript = (req.transcript or "").strip()
        if not transcript:
            transcript = f"수동 구간 {start_s:.3f}-{end_s:.3f}"

        clip = {
            "id": str(uuid.uuid4()),
            "profile_id": req.profile_id,
            "audio_id": req.audio_id,
            "start_s": start_s,
            "end_s": end_s,
            "transcript": transcript,
            "norm": norm_basic(transcript),
            "ko_pron_norm": norm_ko_sound(transcript),
            "jp_kana_norm": jp_kana_norm(transcript),
            "continuous_norm": norm_continuous_phones(transcript),
            "created_at": now_iso(),
            "manual": True,
        }
        data["clips"].append(clip)
        save_data(data)

    return {"ok": True, "clip": clip}


class TranscriptEditRequest(BaseModel):
    transcript: str
    expected_transcript: str


@app.post("/api/clips/{clip_id}/transcript")
def api_edit_transcript(clip_id: str, req: TranscriptEditRequest):
    text = req.transcript.strip()
    if not text or len(text) > 20000:
        return JSONResponse({"error": "대사는 1~20,000자로 입력하세요."}, status_code=400)
    keys = {"norm": norm_basic(text), "ko_pron_norm": norm_ko_sound(text),
            "jp_kana_norm": jp_kana_norm(text), "continuous_norm": norm_continuous_phones(text)}
    with DATA_LOCK:
        data = load_data()
        clip = next((c for c in data["clips"] if c.get("id") == clip_id), None)
        if clip is None:
            return JSONResponse({"error": "클립을 찾을 수 없어요."}, status_code=404)
        if (clip.get("transcript") or "") != req.expected_transcript:
            return JSONResponse({"error": "다른 화면에서 대사가 변경됐어요. 검색을 새로 한 뒤 다시 수정하세요."}, status_code=409)
        clip.setdefault("original_transcript", clip.get("transcript") or "")
        clip.update(keys)
        clip["transcript"] = text
        clip["transcript_edited_at"] = now_iso()
        save_data(data)
    audit("clip_transcript_edited", clip_id=clip_id, profile_id=clip.get("profile_id"), audio_id=clip.get("audio_id"))
    return {"ok": True, "clip": clip}


@app.delete("/api/clips/{clip_id}")
def api_delete_clip(clip_id: str):
    data = load_data()
    clip = next((c for c in data["clips"] if c.get("id") == clip_id), None)
    if not clip:
        return JSONResponse({"error": "클립을 찾을 수 없어요."}, status_code=404)

    data["clips"] = [c for c in data["clips"] if c.get("id") != clip_id]
    save_data(data)

    try:
        for f in CACHE_DIR.glob(f"{clip_id}_*.wav"):
            f.unlink(missing_ok=True)
    except Exception:
        pass

    return {"ok": True}


# =========================
# Search API
# =========================
def search_clips(q: str, profile_id: Optional[str], mode: str, coda_only: bool = False, exclude_languages: str = "") -> List[Dict[str, Any]]:
    data = load_data()
    mode = (mode or "basic").lower()
    if mode not in ("basic", "ko_sound", "jp_sound", "continuous"):
        mode = "basic"

    clips = data["clips"]
    if profile_id:
        clips = [c for c in clips if c.get("profile_id") == profile_id]

    try:
        excluded = parse_exclusions(exclude_languages)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if excluded:
        clips = filter_clips(clips, excluded)

    if coda_only and q.strip():
        consonant = q.strip()
        if len(consonant) == 1 and 0x11A8 <= ord(consonant) <= 0x11C2:
            consonant = _JONG[ord(consonant) - 0x11A7]
        if consonant not in _JONG[1:]:
            raise HTTPException(400, '받침만 찾기는 ㄴ, ㅁ, ㄱ처럼 받침 자모 하나를 입력하세요.')
        matches = [c for c in clips if any(
            0xAC00 <= ord(ch) <= 0xD7A3 and _JONG[(ord(ch)-0xAC00) % 28] == consonant
            for ch in unicodedata.normalize('NFC', c.get('transcript') or ''))]
        return sorted(matches, key=lambda c: (c.get('created_at') or '', c.get('id') or ''), reverse=True)

    if mode == "basic":
        needle = norm_basic(q)
    elif mode == "ko_sound":
        needle = norm_ko_sound(q)
    elif mode == "continuous":
        boundary = continuous_boundary_query(q)
        needle = norm_continuous_phones(q)
    else:
        raw = sanitize_text_keep_unicode(q)
        has_kana = any(is_hiragana(ch) or is_katakana(ch) for ch in raw)
        has_latin = bool(re.search(r"[A-Za-z]", raw))
        has_hangul = any(is_hangul_syllable(ch) for ch in raw)

        if has_kana:
            needle = jp_kana_norm(raw)
        elif has_latin:
            needle = romaji_to_hiragana(raw)
        elif has_hangul:
            needle = hangul_to_hiragana_guess(raw)
        else:
            needle = ""

    if not needle:
        if q.strip():
            return []
        return sorted(
            clips,
            key=lambda c: ((c.get("created_at") or ""), (c.get("id") or "")),
            reverse=True,
        )

    scored: List[Tuple[int, Dict[str, Any]]] = []

    for c in clips:
        txt = c.get("transcript") or ""

        if mode == "basic":
            hay = c.get("norm") or norm_basic(txt)
        elif mode == "ko_sound":
            if not any(is_hangul_syllable(ch) for ch in txt):
                continue
            # Stored keys may come from older versions or imported profiles.
            # The bounded pronunciation cache is keyed by transcript instead.
            hay = norm_ko_sound(txt)
        elif mode == "continuous":
            if boundary:
                if matches_continuous_boundary(txt, boundary):
                    scored.append((120, c))
                continue
            hay = norm_continuous_phones(txt)
            strict_score = score_contains(needle, hay)
            s = strict_score
            if s > 0:
                scored.append((s, c))
            continue
        else:
            hay = c.get("jp_kana_norm") or jp_kana_norm(txt)
            if not hay:
                continue

        s = score_contains(needle, hay)
        if mode == "ko_sound":
            # A short query lacks the sentence's morphological context.
            # Keep literal spelling searchable even if its inferred reading
            # differs from the reading inside the full transcript.
            s = max(s, score_contains(norm_basic(q), norm_basic(txt)))
        if s > 0:
            scored.append((s, c))

    scored.sort(
        key=lambda x: (x[0], (x[1].get("created_at") or ""), (x[1].get("id") or "")),
        reverse=True,
    )
    return [c for _, c in scored]


@app.get("/api/search/ids")
def api_search_ids(
    q: str = "",
    profile_id: Optional[str] = None,
    mode: str = "basic",
    coda_only: bool = False,
    exclude_languages: str = "",
):
    matches = search_clips(q, profile_id, mode, coda_only, exclude_languages)
    return {"ids": [c.get("id") for c in matches if c.get("id")], "total": len(matches)}


@app.get("/api/search")
def api_search(
    q: str = "",
    profile_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    mode: str = "basic",
    coda_only: bool = False,
    exclude_languages: str = "",
):
    limit = min(500, max(1, int(limit)))
    offset = max(0, int(offset))
    matches = search_clips(q, profile_id, mode, coda_only, exclude_languages)
    page = matches[offset:offset + limit]
    total = len(matches)
    return {
        "results": page,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
    }


# =========================
# Original audio / waveform for manual range extraction
# =========================
class UploadClientEvent(BaseModel):
    profile_id: str
    filename: str
    batch_id: str = ''
    reason: str


@app.post('/api/upload/client-error')
def api_upload_client_error(req: UploadClientEvent):
    audit('upload_client_error', **req.model_dump())
    return {'ok': True}


class MoveAudiosRequest(BaseModel):
    source_profile_id: str
    target_profile_id: str
    audio_ids: List[str]


@app.post('/api/audios/move')
def api_move_audios(req: MoveAudiosRequest):
    ids = set(req.audio_ids)
    if not ids or req.source_profile_id == req.target_profile_id:
        raise HTTPException(400, '이동할 원본과 서로 다른 프로필을 선택하세요.')
    with RETRY_LOCK, DATA_LOCK:
        data = load_data()
        profiles = {p['id']:p.get('name', p['id']) for p in data['profiles']}
        if req.source_profile_id not in profiles or req.target_profile_id not in profiles:
            raise HTTPException(404, '프로필을 찾을 수 없습니다.')
        selected = [a for a in data['audios'] if a['id'] in ids]
        if len(selected) != len(ids) or any(a['profile_id'] != req.source_profile_id for a in selected):
            raise HTTPException(409, '원본의 소속이 변경되었습니다. 목록을 다시 열어 주세요.')
        with JOBS_LOCK:
            busy = [j for j in JOBS.values() if j.get('audio_id') in ids and
                    (j.get('status') in ('queued','running') or
                     (j.get('_future') is not None and not j['_future'].done()))]
        if busy:
            raise HTTPException(409, '선택한 파일이 분석 중입니다. 완료 또는 취소 처리 후 이동하세요.')
        # Snapshot before this explicit bulk edit, preserving existing originals.
        backup = DATA_PATH.with_name('data.before-move.' + uuid.uuid4().hex + '.json')
        backup.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        for a in selected:
            a['profile_id'] = req.target_profile_id
        clips = [c for c in data['clips'] if c.get('audio_id') in ids]
        for c in clips:
            c['profile_id'] = req.target_profile_id
        try:
            save_data(data)
        except Exception as exc:
            audit('audio_move_failed', source=req.source_profile_id, target=req.target_profile_id, error=str(exc), backup=str(backup))
            raise
        audit('audio_move', source_profile_id=req.source_profile_id, source_profile_name=profiles[req.source_profile_id],
              target_profile_id=req.target_profile_id, target_profile_name=profiles[req.target_profile_id],
              audio_ids=sorted(ids), files=[a.get('orig_filename') for a in selected], clips=len(clips), backup=str(backup))
    return {'ok':True, 'audios':len(selected), 'clips':len(clips)}


@app.get("/api/audios")
def api_list_audios(profile_id: Optional[str] = None):
    audios = load_data().get("audios", [])
    if profile_id:
        audios = [a for a in audios if a.get("profile_id") == profile_id]
    audios = sorted(
        audios,
        key=lambda a: ((a.get("created_at") or ""), (a.get("id") or "")),
        reverse=True,
    )
    return {"audios": audios}


def _find_audio(audio_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[Path]]:
    data = load_data()
    audio = next((a for a in data.get("audios", []) if a.get("id") == audio_id), None)
    if not audio:
        return None, None
    src = UPLOAD_DIR / str(audio.get("path") or "")
    if not src.exists():
        return audio, None
    return audio, audio_timeline_source(src)


@app.get("/api/audio_source/{audio_id}")
def api_audio_source(audio_id: str):
    audio, src = _find_audio(audio_id)
    if not audio:
        return JSONResponse({"error": "원본 오디오를 찾을 수 없어요."}, status_code=404)
    if not src or not src.exists():
        return JSONResponse({"error": "원본 파일이 없어요."}, status_code=404)
    media_type = mimetypes.guess_type(src.name)[0] or "application/octet-stream"
    return FileResponse(src, media_type=media_type)


_analysis_lock = threading.Semaphore(1)


@app.get("/api/audio_analysis/{audio_id}")
def api_audio_analysis(audio_id: str, start_s: float, end_s: float, kind: str = "waveform"):
    if kind not in ("waveform", "pitch"):
        return JSONResponse({"error": "알 수 없는 분석 종류예요."}, status_code=400)
    if not math.isfinite(start_s) or not math.isfinite(end_s):
        return JSONResponse({"error": "올바른 구간을 입력하세요."}, status_code=400)
    audio, src = _find_audio(audio_id)
    if not audio or not src or not src.exists():
        return JSONResponse({"error": "원본 오디오를 찾을 수 없어요."}, status_code=404)
    duration = ffprobe_duration(src)
    start_s, end_s = max(0.0, start_s), min(duration, end_s)
    limit = 90 if kind == "pitch" else 1800
    if not 0.01 <= end_s - start_s <= limit:
        return JSONResponse({"error": f"{limit}초 이내 구간을 열어 주세요."}, status_code=400)
    stat = src.stat()
    key = hashlib.sha256(f"analysis-fcpe-v1|{src}|{stat.st_size}|{stat.st_mtime_ns}|{start_s:.6f}|{end_s:.6f}|{kind}".encode()).hexdigest()
    cache = WAVEFORM_DIR / f"{key}.json"
    digest = None
    if kind == "pitch":
        digest = pitch_store.fingerprint(UPLOAD_DIR / audio["path"])
        portable = WAVEFORM_DIR / "pitch" / (pitch_store.key(digest, start_s, end_s) + ".json")
        if pitch_store.read(portable, digest) is not None:
            return FileResponse(portable, media_type="application/json")
        if cache.exists():
            try:
                legacy = json.loads(cache.read_text(encoding="utf-8"))
                portable = pitch_store.save(WAVEFORM_DIR / "pitch", legacy, digest)
                return FileResponse(portable, media_type="application/json")
            except (OSError, ValueError, TypeError):
                pass
    elif cache.exists():
        return FileResponse(cache, media_type="application/json")
    if not _analysis_lock.acquire(blocking=False):
        return JSONResponse({"error": "다른 구간 분석 중이에요. 잠시 후 다시 시도해 주세요."}, status_code=429)
    tmp = cache.with_name(f".{key}.{uuid.uuid4().hex}.tmp")
    try:
        if kind == "pitch":
            from pitch_process import analyze_pitch
            result = analyze_pitch(src, start_s, end_s)
        else:
            result = envelope(read_audio(src, start_s, end_s))
        result.update(start=start_s, end=end_s)
        if kind == "pitch":
            portable = pitch_store.save(WAVEFORM_DIR / "pitch", result, digest)
            return FileResponse(portable, media_type="application/json")
        tmp.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
        tmp.replace(cache)
        return FileResponse(cache, media_type="application/json")
    except ImportError:
        return JSONResponse({"error": "피치 분석 설치가 필요해요. install_windows.bat을 실행해 주세요."}, status_code=503)
    except (subprocess.SubprocessError, ValueError, RuntimeError, OSError) as exc:
        return JSONResponse({"error": f"분석 실패: {exc}"}, status_code=500)
    finally:
        tmp.unlink(missing_ok=True)
        _analysis_lock.release()


@app.get("/api/audio_waveform/{audio_id}")
def api_audio_waveform(
    audio_id: str,
    width: int = 4000,
    height: int = 240,
    start_s: Optional[float] = None,
    end_s: Optional[float] = None,
):
    width = min(8000, max(800, int(width)))
    height = min(360, max(80, int(height)))
    audio, src = _find_audio(audio_id)
    if not audio:
        return JSONResponse({"error": "원본 오디오를 찾을 수 없어요."}, status_code=404)
    if not src or not src.exists():
        return JSONResponse({"error": "원본 파일이 없어요."}, status_code=404)

    duration = ffprobe_duration(src)
    view_start = 0.0 if start_s is None else float(start_s)
    view_end = duration if end_s is None else float(end_s)
    if not math.isfinite(view_start) or not math.isfinite(view_end):
        return JSONResponse({"error": "올바른 파형 구간을 입력하세요."}, status_code=400)
    view_start = max(0.0, view_start)
    if duration > 0:
        view_end = min(view_end, duration)
    if view_end - view_start < 0.01:
        return JSONResponse({"error": "파형 구간은 최소 0.01초여야 해요."}, status_code=400)

    start_us = round(view_start * 1_000_000)
    end_us = round(view_end * 1_000_000)
    cache_path = WAVEFORM_DIR / f"readable_v2_{audio_id}_{start_us}_{end_us}_{width}x{height}.png"
    if not cache_path.exists() or cache_path.stat().st_size == 0:
        tmp = cache_path.with_name(f".{cache_path.stem}.{uuid.uuid4().hex}.tmp.png")
        try:
            command = [
                "ffmpeg", "-y",
                "-hide_banner", "-loglevel", "error",
                "-ss", f"{view_start:.6f}",
                "-i", str(src),
                "-t", f"{view_end - view_start:.6f}",
                "-filter_complex",
                f"aformat=channel_layouts=mono,showwavespic=s={width}x{height}:colors=0x9de6ff:scale=sqrt:filter=peak:draw=full",
                "-frames:v", "1",
                str(tmp),
            ]
            subprocess.check_call(command)
            tmp.replace(cache_path)
        except subprocess.CalledProcessError as exc:
            return JSONResponse({"error": f"파형 생성 실패: {exc}"}, status_code=500)
        finally:
            tmp.unlink(missing_ok=True)

    return FileResponse(cache_path, media_type="image/png")


def source_export_format(audio):
    ext = Path(audio.get('path') or audio.get('orig_filename') or '').suffix.lower().lstrip('.')
    return ext if ext in ('wav','mp3','flac','m4a','aac','ogg') else 'wav'


@app.get('/api/audio_export_info/{audio_id}')
def api_audio_export_info(audio_id: str):
    audio = next((a for a in load_data()['audios'] if a['id'] == audio_id), None)
    if not audio:
        raise HTTPException(404, '원본 오디오를 찾을 수 없습니다.')
    return {'extension': source_export_format(audio)}


@app.get("/api/audio_range/{audio_id}")
def api_audio_range(
    audio_id: str,
    start_s: float,
    end_s: float,
    filename: str = "선택 구간",
    download: bool = True,
):
    audio, _ = _find_audio(audio_id)
    if not audio:
        return JSONResponse({"error": "원본 오디오를 찾을 수 없어요."}, status_code=404)

    src = UPLOAD_DIR / str(audio.get("path") or "")
    if not src.exists():
        return JSONResponse({"error": "원본 파일이 없어요."}, status_code=404)
    if not math.isfinite(start_s) or not math.isfinite(end_s):
        return JSONResponse({"error": "올바른 시작/끝 시간을 입력하세요."}, status_code=400)

    start_s = max(0.0, float(start_s))
    duration = ffprobe_duration(audio_timeline_source(src))
    if duration > 0:
        end_s = min(float(end_s), duration)
    if end_s - start_s < 0.01:
        return JSONResponse({"error": "구간 길이는 최소 0.01초여야 해요."}, status_code=400)

    # Preserve source container format for downloads; preview remains WAV.
    ext = source_export_format(audio) if download else 'wav'
    cache_path = CACHE_DIR / f"range_v2_{audio_id}_{start_s:.6f}_{end_s:.6f}.{ext}"
    if not cache_path.exists() or cache_path.stat().st_size == 0:
        tmp = cache_path.with_name(f".{cache_path.stem}.{uuid.uuid4().hex}.tmp.{ext}")
        try:
            codecs = {'wav':['-c:a','pcm_s16le'], 'mp3':['-c:a','libmp3lame','-q:a','2'],
                      'flac':['-c:a','flac'], 'm4a':['-c:a','aac','-b:a','192k'],
                      'aac':['-c:a','aac','-b:a','192k'], 'ogg':['-c:a','libvorbis','-q:a','5']}
            subprocess.run(['ffmpeg','-y','-hide_banner','-loglevel','error',
                            '-ss',f'{start_s:.6f}','-i',str(audio_timeline_source(src)),
                            '-t',f'{end_s-start_s:.6f}','-vn',*codecs[ext],str(tmp)],
                           check=True, capture_output=True, timeout=300)
            tmp.replace(cache_path)
        except (OSError, subprocess.SubprocessError) as exc:
            return JSONResponse({'error':f'구간 저장 실패: {exc}'},status_code=500)
        finally:
            tmp.unlink(missing_ok=True)
    mime = {'wav':'audio/wav','mp3':'audio/mpeg','flac':'audio/flac','m4a':'audio/mp4','aac':'audio/aac','ogg':'audio/ogg'}[ext]
    safe_base = make_safe_filename(filename, fallback='선택 구간', max_len=80)
    if Path(safe_base).suffix.lower() in ('.wav','.mp3','.flac','.m4a','.aac','.ogg'):
        safe_base = Path(safe_base).stem
    return FileResponse(cache_path, media_type=mime, filename=f'{safe_base}.{ext}' if download else None)


@app.post("/api/desktop/audio-export/{audio_id}")
def api_desktop_audio_export(audio_id: str, start_s: float, end_s: float, request: Request):
    # Only the desktop host can obtain a local cache filename.
    import secrets
    token = os.environ.get("SOURCE_EXTRACTOR_SERVER_TOKEN", "")
    if not token or not secrets.compare_digest(request.headers.get("X-Desktop-Token", ""), token):
        raise HTTPException(403, "Forbidden")
    audit("audio_export_render_started", audio_id=audio_id, start_s=start_s, end_s=end_s)
    try:
        response = api_audio_range(audio_id, start_s, end_s, download=True)
        if not isinstance(response, FileResponse):
            audit("audio_export_render_failed", audio_id=audio_id, status=response.status_code)
            return response
        path = Path(response.path).resolve()
        if path.parent != CACHE_DIR.resolve():
            raise RuntimeError("잘못된 추출 캐시 경로입니다.")
        size = path.stat().st_size
        if size <= 0:
            raise RuntimeError("추출된 오디오가 비어 있습니다.")
        audit("audio_export_render_completed", audio_id=audio_id, bytes=size)
        return {"cache_file": path.name, "bytes": size}
    except Exception as exc:
        audit("audio_export_render_failed", audio_id=audio_id, error=str(exc))
        raise



# =========================
# Clip audio (on-demand cut)
# =========================
@app.get("/api/clip_audio/{clip_id}")
def api_clip_audio(clip_id: str):
    data = load_data()
    clip = next((c for c in data["clips"] if c.get("id") == clip_id), None)
    if not clip:
        return JSONResponse({"error": "클립을 찾을 수 없어요."}, status_code=404)

    audio = next((a for a in data["audios"] if a.get("id") == clip.get("audio_id")), None)
    if not audio:
        return JSONResponse({"error": "원본 오디오를 찾을 수 없어요."}, status_code=404)

    src = UPLOAD_DIR / audio["path"]
    if not src.exists():
        return JSONResponse({"error": "원본 파일이 없어요."}, status_code=404)

    try:
        cache_path = ensure_clip_cache(clip, audio)
    except (OSError, subprocess.CalledProcessError) as e:
        return JSONResponse({"error": f"ffmpeg 실패: {e}"}, status_code=500)

    transcript = (clip.get("transcript") or "").strip()
    safe_base = make_safe_filename(transcript, fallback="clip", max_len=80)

    same = []
    for c in data.get("clips", []):
        t = (c.get("transcript") or "").strip()
        b = make_safe_filename(t, fallback="clip", max_len=80)
        if b == safe_base:
            same.append(c)

    same.sort(key=lambda x: ((x.get("created_at") or ""), (x.get("id") or "")))

    idx = 0
    for i, c in enumerate(same):
        if c.get("id") == clip_id:
            idx = i + 1
            break

    if len(same) <= 1 or idx <= 1:
        dl_name = f"{safe_base}.wav"
    else:
        dl_name = f"{safe_base} ({idx}).wav"

    return FileResponse(cache_path, media_type="audio/wav", filename=dl_name)


# =========================
# Jobs API + Cancel
# =========================
class JobBatchRequest(BaseModel):
    ids: List[str]


@app.post('/api/jobs/batch')
def api_jobs_batch(req: JobBatchRequest):
    if len(req.ids) > 1000:
        raise HTTPException(400, "한 번에 1000개 이하로 조회하세요.")
    with JOBS_LOCK:
        jobs = {jid: {k:v for k,v in JOBS[jid].items() if not k.startswith('_')}
                for jid in req.ids if jid in JOBS}
    return {'jobs': jobs}


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str):
    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "job을 찾을 수 없어요."}, status_code=404)
    return {"job": job}


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: str):
    with JOBS_LOCK:
        exists = job_id in JOBS
    if not exists:
        return JSONResponse({"error": "job을 찾을 수 없어요."}, status_code=404)

    fut = _get_future(job_id)
    # 실행 전이면 cancel()이 바로 먹힘
    if fut and fut.cancel():
        set_job(job_id, status="cancelled", progress=0, message="취소됨(실행 전)", clips_created=0)
        return {"ok": True, "mode": "future_cancelled"}

    # 실행 중이면 cancel_event로 루프 중단
    ev = _get_cancel_event(job_id)
    ev.set()
    set_job(job_id, message="취소 요청됨... 곧 중단합니다.")
    return {"ok": True, "mode": "event_set"}


# =========================
# Background STT job (Executor에서 실행)
# =========================
def run_stt_job(job_id: str, profile_id: str, audio_id: str, saved_path: Path):
    cancel_ev = _get_cancel_event(job_id)

    try:
        if cancel_ev.is_set():
            set_job(job_id, status="cancelled", progress=0, message="취소됨", clips_created=0)
            return

        set_job(job_id, status="running", progress=0, message="STT 분석 시작...", clips_created=0)

        duration = ffprobe_duration(saved_path)
        model = get_whisper_model()

        segments, info = model.transcribe(
            str(saved_path),
            task="transcribe",
            language=None,
            vad_filter=True,
        )

        created = 0
        last_p = 0.0
        new_clips: List[Dict[str, Any]] = []

        for seg in segments:
            if cancel_ev.is_set():
                set_job(job_id, status="cancelled", progress=int(last_p * 100), message="취소됨", clips_created=created)
                # ✅ 취소된 경우에도 지금까지 만든 것만 저장하고 싶으면 아래 merge 수행
                break

            text = (seg.text or "").strip()
            if not text:
                continue

            start_s = float(seg.start)
            end_s = float(seg.end)
            if end_s - start_s < 0.15:
                continue

            clip = {
                "id": str(uuid.uuid4()),
                "profile_id": profile_id,
                "audio_id": audio_id,
                "start_s": start_s,
                "end_s": end_s,
                "transcript": text,
                "norm": norm_basic(text),
                "ko_pron_norm": norm_ko_sound(text),
                "jp_kana_norm": jp_kana_norm(text),
                "continuous_norm": norm_continuous_phones(text),
                "created_at": now_iso(),
            }
            new_clips.append(clip)
            created += 1

            if duration > 0:
                p = min(0.99, max(last_p, end_s / duration))
            else:
                p = min(0.99, max(last_p, 0.02 + created * 0.01))
            last_p = p

            set_job(job_id, progress=int(p * 100), message=f"STT 처리중... (구간 {created}개)", clips_created=created)

        # ✅ 여기서만 data.json에 반영 (락 잡고 merge)
        with DATA_LOCK:
            data = load_data()
            data["clips"].extend(new_clips)
            save_data(data)

        if cancel_ev.is_set():
            set_job(job_id, status="cancelled", progress=int(last_p * 100), message="취소됨", clips_created=created)
        else:
            set_job(job_id, status="done", progress=100, message=f"완료! 클립 {created}개 생성", clips_created=created)

    except Exception as e:
        if cancel_ev.is_set():
            set_job(job_id, status="cancelled", progress=0, message="취소됨", clips_created=0)
        else:
            set_job(job_id, status="error", progress=0, message=f"에러: {type(e).__name__}: {e}", clips_created=0)



# =========================
# Upload API (single file per request)
# - 업로드는 지금 UI처럼 파일별로 요청해도 됨
# - STT는 EXECUTOR에서 병렬로 돌아가서 "동시에 분석"이 됨
# =========================
RETRY_LOCK = threading.Lock()


def submit_audio_job(audio):
    """Record outcomes on the audio so retries survive application restarts."""
    job_id = str(uuid.uuid4())
    audio_id = audio['id']
    with DATA_LOCK:
        data = load_data()
        if not any(a['id'] == audio_id for a in data['audios']):
            return None
        set_job(job_id, status='queued', progress=0, message='대기중...',
                duration=audio.get('duration'), filename=audio.get('orig_filename') or audio['path'],
                audio_id=audio_id, profile_id=audio['profile_id'])
        for item in data['audios']:
            if item['id'] == audio_id:
                item['stt_status'] = 'queued'
                item['stt_job_id'] = job_id
        save_data(data)

    audit('analysis_queued', job_id=job_id, audio_id=audio_id, profile_id=audio['profile_id'], filename=audio.get('orig_filename'))
    def worker():
        audit('analysis_started', job_id=job_id, audio_id=audio_id, profile_id=audio['profile_id'])
        try:
            run_stt_job(job_id, audio['profile_id'], audio_id, UPLOAD_DIR / audio['path'])
        except Exception as exc:
            set_job(job_id, status='error', message=str(exc))
        finally:
            job = get_job(job_id) or {}
            audit('analysis_finished', job_id=job_id, audio_id=audio_id, profile_id=audio['profile_id'], status=job.get('status'), message=job.get('message'), clips=job.get('clips_created'))
            with DATA_LOCK:
                data = load_data()
                for item in data['audios']:
                    if item['id'] == audio_id:
                        item['stt_status'] = job.get('status', 'error')
                        item['stt_message'] = job.get('message', '')
                save_data(data)
    try:
        _set_future(job_id, EXECUTOR.submit(worker))
    except Exception as exc:
        set_job(job_id, status='error', message=str(exc))
        raise
    return job_id


@app.post('/api/profiles/{profile_id}/retry-incomplete')
def api_retry_incomplete(profile_id: str):
    jobs = []
    missing = []
    with RETRY_LOCK:
        data = load_data()
        if not any(p['id'] == profile_id for p in data['profiles']):
            return JSONResponse({'error':'프로필을 찾을 수 없어요.'}, status_code=404)
        completed = {c.get('audio_id') for c in data['clips']}
        with JOBS_LOCK:
            active = {j.get('audio_id') for j in JOBS.values()
                      if j.get('status') in ('queued', 'running') or
                      (j.get('_future') is not None and not j['_future'].done())}
        for audio in data['audios']:
            if audio.get('profile_id') != profile_id: continue
            # Legacy records have no status. Only retry those without clips.
            # Never overwrite any existing (including manually edited) clip.
            if audio['id'] in completed or audio['id'] in active or audio.get('stt_status') == 'done': continue
            if not (UPLOAD_DIR / audio['path']).is_file():
                missing.append(audio.get('orig_filename') or audio['path'])
                continue
            jid = submit_audio_job(audio)
            if jid:
                jobs.append({'job_id':jid, 'filename':audio.get('orig_filename') or audio['path']})
    return {'ok':True, 'jobs':jobs, 'missing':missing}


# Cache by file identity, never by name alone. Recheck stat after replacement.
_AUDIO_HASHES = {}


def audio_digest(path):
    stat = path.stat()
    key = (str(path.resolve()), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    if key not in _AUDIO_HASHES:
        digest = hashlib.sha256()
        with path.open('rb') as f:
            for block in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(block)
        _AUDIO_HASHES[key] = digest.hexdigest()
    return _AUDIO_HASHES[key]


@app.post("/api/upload")
def api_upload(profile_id: str = Form(...), audio: UploadFile = File(...), batch_id: str = Form('')):
    # Sync endpoint runs in a worker thread: hashing/probing must not block
    # the event loop serving progress, playback, and desktop health requests.
    data = load_data()
    if not any(p['id'] == profile_id for p in data['profiles']):
        raise HTTPException(404, "프로필을 찾을 수 없어요.")
    audio_id = str(uuid.uuid4())
    batch_id = batch_id if isinstance(batch_id, str) else ''
    context = dict(request_id=audio_id, profile_id=profile_id, profile_name=next(p.get('name', p['id']) for p in data['profiles'] if p['id']==profile_id), filename=audio.filename, batch_id=batch_id)
    audit('upload_received', **context)
    staged = UPLOAD_DIR / (audio_id + '.uploading')
    digest = hashlib.sha256()
    try:
        with staged.open('wb') as out:
            for block in iter(lambda: audio.file.read(1024 * 1024), b''):
                digest.update(block)
                out.write(block)
        fingerprint = digest.hexdigest()
        audit("upload_hashed", **context, bytes=staged.stat().st_size, sha256=fingerprint)
        with RETRY_LOCK:
            data = load_data()
            candidates = [a for a in data['audios'] if a.get('profile_id') == profile_id]
            match = None
            for item in candidates:
                path = UPLOAD_DIR / item['path']
                if path.is_file() and path.stat().st_size == staged.stat().st_size:
                    if audio_digest(path) == fingerprint:
                        match = item
                        break
                elif not path.exists() and item.get('sha256') == fingerprint:
                    staged.replace(path)  # restore known missing original
                    match = item
                    break
            if match:
                audit('upload_duplicate', **context, existing_audio_id=match['id'])
                with JOBS_LOCK:
                    active = next((jid for jid,j in JOBS.items() if j.get('audio_id') == match['id'] and
                        (j.get('status') in ('queued','running') or
                         (j.get('_future') is not None and not j['_future'].done()))), None)
                complete = match.get('stt_status') == 'done' or any(c.get('audio_id') == match['id'] for c in data['clips'])
                jid = active or (None if complete else submit_audio_job(match))
                return {'ok':True, 'job_id':jid, 'audio':match, 'duplicate':True,
                        'skipped':not jid, 'message':'기존 결과 재사용' if not jid else '기존 원본 분석 연결'}
            saved_path = UPLOAD_DIR / (audio_id + Path(audio.filename or '').suffix.lower())
            record = dict(id=audio_id, profile_id=profile_id, orig_filename=audio.filename,
                          path=saved_path.name, duration=ffprobe_duration(staged),
                          created_at=now_iso(), sha256=fingerprint, upload_batch_id=batch_id)
            with DATA_LOCK:
                data = load_data()
                if not any(p['id'] == profile_id for p in data['profiles']):
                    raise HTTPException(409, "프로필이 삭제되어 업로드를 취소했습니다.")
                staged.replace(saved_path)
                data['audios'].append(record)
                save_data(data)
            audit('upload_registered', **context, audio_id=record['id'], saved_path=str(saved_path))
            jid = submit_audio_job(record)
            return {'ok':True, 'job_id':jid, 'audio':record, 'duplicate':False}
    except Exception as exc:
        audit('upload_failed', **context, error_type=type(exc).__name__, error=str(exc))
        raise
    finally:
        staged.unlink(missing_ok=True)


# =========================
# Share: Export / Import (프로필 단위)
# =========================
@app.get("/api/export/profile/{profile_id}")
def api_export_profile(profile_id: str):
    data = load_data()
    prof = next((p for p in data["profiles"] if p.get("id") == profile_id), None)
    if not prof:
        return JSONResponse({"error": "프로필을 찾을 수 없어요."}, status_code=404)

    clips = [c for c in data["clips"] if c.get("profile_id") == profile_id]
    audio_ids = set(c.get("audio_id") for c in clips)
    audios = [a for a in data["audios"] if a.get("profile_id") == profile_id or a.get("id") in audio_ids]
    if audio_ids - {a.get("id") for a in audios}:
        return JSONResponse({"error": "일부 대사의 원본 정보가 없어 내보낼 수 없어요."}, status_code=400)
    missing = [a.get("name") or a.get("path") or a.get("id") for a in audios
               if not a.get("path") or not (UPLOAD_DIR / a["path"]).is_file()]
    if missing:
        return JSONResponse({"error": f"원본 파일이 없어 내보낼 수 없어요: {missing}"}, status_code=400)

    export_data = {
        "profiles": [prof],
        "audios": audios,
        "clips": clips,
        "exported_at": now_iso(),
        "app": "Voice Search App",
    }

    safe_name = make_safe_filename(prof.get("name", "profile"), fallback="profile", max_len=40)
    zip_name = f"voice_share_{safe_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    zip_path = EXPORT_DIR / zip_name

    # Content identity keeps results usable across renamed files and profile IDs.
    digests = set()
    for audio in audios:
        original = UPLOAD_DIR / audio["path"]
        digest = pitch_store.fingerprint(original)
        digests.add(digest)
        timeline = audio_timeline_cached_source(original)
        if timeline.exists():
            pitch_store.migrate(WAVEFORM_DIR, timeline, digest)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.json", json.dumps(export_data, ensure_ascii=False, indent=2))
        for cached in (WAVEFORM_DIR / "pitch").glob("*.json"):
            result = pitch_store.read(cached)
            if result and result["source_sha256"] in digests:
                z.write(cached, arcname=f"pitch/{cached.name}")

        for a in audios:
            rel = a.get("path")
            if not rel:
                continue
            src = UPLOAD_DIR / rel
            if src.exists():
                z.write(src, arcname=f"uploads/{rel}")

    return FileResponse(zip_path, media_type="application/zip", filename=zip_name)


@app.post("/api/import")
async def api_import(file: UploadFile = File(...)):
    tmp_id = str(uuid.uuid4())
    tmp_dir = IMPORT_DIR / tmp_id
    tmp_dir.mkdir(parents=True, exist_ok=True)

    zip_path = tmp_dir / "import.zip"
    zip_path.write_bytes(await file.read())

    try:
        with zipfile.ZipFile(zip_path, "r") as z:
            z.extractall(tmp_dir)
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return JSONResponse({"error": f"zip 해제 실패: {e}"}, status_code=400)

    # ✅ data.json을 루트에 고정하지 말고, 어디 있든 찾기
    candidates = list(tmp_dir.rglob("data.json"))
    if not candidates:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return JSONResponse({"error": "zip 안에서 data.json을 찾지 못했어요. (폴더 구조 확인 필요)"}, status_code=400)

    # 가장 짧은 경로(가장 상위)를 우선
    candidates.sort(key=lambda p: len(p.parts))
    data_file = candidates[0]

    try:
        imported = json.loads(data_file.read_text(encoding="utf-8"))
        imported_profiles = imported.get("profiles") or []
        imported_audios = imported.get("audios") or []
        imported_clips = imported.get("clips") or []
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return JSONResponse({"error": f"data.json 파싱 실패: {e}"}, status_code=400)

    if not imported_profiles:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return JSONResponse({"error": "가져올 프로필이 없어요."}, status_code=400)

    old_profile = imported_profiles[0]
    new_profile_id = str(uuid.uuid4())
    new_profile = dict(old_profile)
    new_profile["id"] = new_profile_id
    new_profile["name"] = f"{new_profile.get('name','profile')} (import)"
    new_profile["created_at"] = now_iso()

    audio_id_map: Dict[str, str] = {}
    new_audios = []

    for a in imported_audios:
        old_aid = a.get("id")
        if not old_aid:
            continue
        new_aid = str(uuid.uuid4())
        audio_id_map[old_aid] = new_aid

        na = dict(a)
        na["id"] = new_aid
        na["profile_id"] = new_profile_id
        na["created_at"] = now_iso()

        old_path = (a.get("path") or "")
        ext = Path(old_path).suffix.lower()
        if ext not in [".wav", ".mp3", ".m4a", ".flac", ".ogg", ".aac"]:
            ext = ext or ".wav"
        na["path"] = f"{new_aid}{ext}"
        new_audios.append(na)

    if any(c.get("audio_id") not in audio_id_map for c in imported_clips):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return JSONResponse({"error": "일부 대사의 원본 정보가 ZIP에 없어요."}, status_code=400)

    new_clips = []
    for c in imported_clips:
        old_aid = c.get("audio_id")
        if old_aid not in audio_id_map:
            continue
        nc = dict(c)
        nc["id"] = str(uuid.uuid4())
        nc["profile_id"] = new_profile_id
        nc["audio_id"] = audio_id_map[old_aid]
        nc["created_at"] = now_iso()
        new_clips.append(nc)

    # ✅ uploads 폴더도 data.json이 있던 위치 기준으로 찾기
    base_dir = data_file.parent
    uploads_in_zip = base_dir / "uploads"
    if not uploads_in_zip.exists():
        # 혹시 루트에 있는 경우도 커버
        alt = tmp_dir / "uploads"
        if alt.exists():
            uploads_in_zip = alt

    # Validate all source files before publishing any imported profile.
    destinations = {a["id"]: a["path"] for a in new_audios}
    copy_plan = []
    for a in imported_audios:
        old_aid = a.get("id")
        if old_aid not in audio_id_map:
            continue
        rel = a.get("path") or ""
        src = (uploads_in_zip / rel).resolve()
        if not rel or not src.is_relative_to(uploads_in_zip.resolve()) or not src.is_file():
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return JSONResponse({"error": "ZIP에 원본 오디오가 없거나 경로가 잘못됐어요. 원본을 포함해 다시 내보내 주세요."}, status_code=400)
        copy_plan.append((src, UPLOAD_DIR / destinations[audio_id_map[old_aid]]))
    copied = []
    try:
        for src, dst in copy_plan:
            copied.append(dst)
            shutil.copy2(src, dst)
    except OSError:
        for dst in copied:
            dst.unlink(missing_ok=True)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return JSONResponse({"error": "원본 파일 복사에 실패했어요. 저장 공간과 폴더 권한을 확인해 주세요."}, status_code=500)

    # Old ZIPs without pitch results remain supported. Invalid/stale entries
    # are skipped so they can be safely analyzed again when opened.
    imported_pitch = 0
    pitch_warnings = 0
    digests = {pitch_store.fingerprint(dst) for _, dst in copy_plan}
    for cached in (base_dir / "pitch").glob("*.json"):
        result = pitch_store.read(cached)
        if not result or result["source_sha256"] not in digests:
            pitch_warnings += 1
            continue
        try:
            pitch_store.save(WAVEFORM_DIR / "pitch", result, result["source_sha256"])
            imported_pitch += 1
        except OSError:
            pitch_warnings += 1

    data = load_data()
    data["profiles"].append(new_profile)
    data["audios"].extend(new_audios)
    data["clips"].extend(new_clips)
    save_data(data)

    shutil.rmtree(tmp_dir, ignore_errors=True)
    return {"ok": True, "imported_profile": new_profile, "clips": len(new_clips), "audios": len(new_audios), "pitch_results": imported_pitch, "pitch_warnings": pitch_warnings}
