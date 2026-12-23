#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Grand Tour Pure-Cloud Daily Publisher (`scripts/daily_publish_lesson.py`):
Runs every morning inside `tango13ucla/grand-tour` GitHub Actions:
  1. Polls the dedicated ntfy.sh relay topic for the latest validated 40-min
     France · Spain · Portugal WHY+WHAT lesson package (last 48h window).
  2. Checks `data/tour_data.json` idempotently (skips cleanly if already published).
  3. Synthesizes 100% VOICE-ONLY stereo 《锵锵三人行》 audio (v47 relaxed teahouse pace,
     zero music per PLAYBOOKS #54) + all 12 modular voice-exam clips (stem + k0..k3 + brief + debrief).
  4. Appends the new lesson to `data/tour_data.json`, refreshes `daily_schedule` & `updated_at`,
     bumps `SHELL_CACHE` version in `sw.js`, and runs strict hygiene/zero-PII/audio-integrity gates.
"""
from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import datetime
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import wave
from zoneinfo import ZoneInfo

edge_tts = None
np = None


def _ensure_audio_deps() -> None:
    global edge_tts, np
    if edge_tts is None:
        import edge_tts as _edge_tts
        edge_tts = _edge_tts
    if np is None:
        import numpy as _np
        np = _np

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_JSON = os.path.join(REPO_ROOT, "data", "tour_data.json")
SW_JS = os.path.join(REPO_ROOT, "sw.js")
OUT_AUDIO_DIR = os.path.join(REPO_ROOT, "audio")
OUT_QUIZ_DIR = os.path.join(OUT_AUDIO_DIR, "quiz")
CACHE_DIR = "/tmp/gt_daily_tts_cache"

PT_TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_NTFY_TOPIC = "gt_daily_course_8b7c4e219d5a3f10"
SR = 24000

VOICE_CFG = {
    "W": ("zh-CN-YunxiNeural", "-9%", "-1Hz"),
    "D": ("zh-CN-YunyangNeural", "-8%", "-5Hz"),
    "X": ("zh-CN-YunjianNeural", "-5%", "+3Hz"),
    "W_BC": ("zh-CN-YunxiNeural", "-6%", "-2Hz"),
    "D_BC": ("zh-CN-YunyangNeural", "-6%", "-5Hz"),
    "X_BC": ("zh-CN-YunjianNeural", "-4%", "+2Hz"),
}
HOST_PAN = {"W": 0.0, "D": -0.22, "X": 0.22}
HOST_GAIN = {"W": 1.00, "D": 1.03, "X": 0.96}
BACKCHANNELS = {
    "W": ["嗯。", "对对。", "哎呀。", "哈哈。"],
    "D": ["嗯。", "没错。", "是的。", "对。"],
    "X": ["对。", "嗯。", "没错。", "哈哈。"],
}
TTS_DIACRITIC_MAP = [
    ("Laïcité", "Laicite"), ("Sagrada Família", "Sagrada Familia"), ("Casa Batlló", "Casa Batllo"),
    ("Plaça de Sant Felip Neri", "圣菲利普内里广场"), ("Sociedades Gastronómicas", "巴斯克美食社团"),
    ("Museo Reina Sofía", "索菲亚王后美术馆"), ("Jamón Ibérico", "伊比利亚火腿"),
    ("Callos a la Madrileña", "马德里炖牛肚"), ("Jerónimos", "热罗尼莫斯"),
    ("Museu do Oriente", "东方博物馆"), ("Convento do Carmo", "卡尔莫修道院"),
    ("Largo do Carmo", "卡尔莫广场"), ("Grândola, Vila Morena", "格兰多拉"),
    ("Tripas à Moda do Porto", "波尔图白豆炖牛肚"), ("Dom Luís I", "路易一世大桥"),
    ("Biblioteca Joanina", "若昂尼纳图书馆"), ("Álvaro Siza", "西扎"),
    ("Casa de Chá da Boa Nova", "博阿诺瓦茶室"), ("Fundação de Serralves", "塞拉尔维斯"),
    ("Chambres d'Hôtes", "庄园家庭旅馆"), ("Table d'Hôtes", "庄主同桌家宴"),
    ("Clos Lucé", "克洛吕斯"), ("Mères Lyonnaises", "里昂老母厨师团"),
    ("Tablier de Sapeur", "里昂炸牛肚"), ("Andouillette", "里昂手工大肠"),
    ("Os à Moelle", "烤牛骨髓"), ("Ris de Veau", "煎小牛胸腺"), ("MuCEM", "地中海文明馆"),
]
PII_FORBIDDEN = ("yangfan", "吴杨帆", "tango", "townsend", "anna", "shuri", "fra1sf", "1zw341", "google")


def prep_spoken(txt: str) -> str:
    s = str(txt or "").strip().replace("——", "，").replace("—", "，").replace("**", "")
    for a, b in TTS_DIACRITIC_MAP:
        s = s.replace(a, b)
    return s


def decode_pcm_f32(path: str, trim_speech: bool = True) -> np.ndarray:
    raw = subprocess.check_output(
        ["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-ar", str(SR), "-ac", "1", "-f", "s16le", "-"]
    )
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if not trim_speech or len(arr) < 400:
        return arr
    idx = np.where(np.abs(arr) > 0.008)[0]
    if len(idx) == 0:
        return arr
    s0 = max(0, int(idx[0]) - int(SR * 0.015))
    s1 = min(len(arr), int(idx[-1]) + int(SR * 0.035))
    out = arr[s0:s1].copy()
    fn = min(144, len(out) // 4)
    if fn > 4:
        out[:fn] *= np.linspace(0.0, 1.0, fn, dtype=np.float32)
        out[-fn:] *= np.linspace(1.0, 0.0, fn, dtype=np.float32)
    rms = float(np.sqrt(np.mean(out * out) + 1e-12))
    if rms > 0.005:
        out = np.clip(out * min(2.4, 0.125 / rms), -0.95, 0.95)
    return out


def pan_stereo(arr: np.ndarray, pan: float = 0.0) -> np.ndarray:
    theta = (float(np.clip(pan, -1.0, 1.0)) + 1.0) * (np.pi / 4.0)
    out = np.empty((len(arr), 2), dtype=np.float32)
    out[:, 0] = arr * float(np.cos(theta) * np.sqrt(2.0))
    out[:, 1] = arr * float(np.sin(theta) * np.sqrt(2.0))
    return out


def room_reflections(arr_mono: np.ndarray, pan: float = 0.0) -> np.ndarray:
    n = len(arr_mono)
    refl = np.zeros((n + 512, 2), dtype=np.float32)
    if n < 64:
        return refl
    lp = np.convolve(arr_mono, np.array([0.12, 0.22, 0.32, 0.22, 0.12], dtype=np.float32), mode="same")
    lb = 1.0 - 0.18 * float(np.clip(pan, -1.0, 1.0))
    rb = 1.0 + 0.18 * float(np.clip(pan, -1.0, 1.0))
    refl[132 : 132 + n, 0] += lp * (0.040 * rb)
    refl[283 : 283 + n, 0] += lp * (0.026 * lb)
    refl[461 : 461 + n, 0] += lp * 0.017
    refl[149 : 149 + n, 1] += lp * (0.040 * lb)
    refl[267 : 267 + n, 1] += lp * (0.026 * rb)
    refl[487 : 487 + n, 1] += lp * 0.017
    return refl


class StereoMixer:
    def __init__(self, est_minutes: float = 45.0):
        self.buf = np.zeros((int(SR * est_minutes * 60), 2), dtype=np.float32)
        self.cursor = 0
        self.max_written = 0

    def _ensure(self, end: int) -> None:
        if end > len(self.buf):
            grow = max(end - len(self.buf), int(SR * 120))
            self.buf = np.pad(self.buf, ((0, grow), (0, 0)), mode="constant")

    @property
    def sec(self) -> float:
        return self.cursor / float(SR)

    def advance(self, dt: float) -> None:
        self.cursor = max(0, self.cursor + int(round(dt * SR)))
        if self.cursor > self.max_written:
            self._ensure(self.cursor)
            self.max_written = self.cursor

    def place_at(self, start_sec: float, clip: np.ndarray, gain: float = 1.0, pan: float = 0.0, room: bool = False) -> float:
        if len(clip) == 0:
            return start_sec
        idx = max(0, int(round(start_sec * SR)))
        end = idx + len(clip)
        self._ensure(end)
        self.buf[idx:end] += pan_stereo(clip, pan=pan) * float(gain)
        if room:
            refl = room_reflections(clip * float(gain), pan=pan)
            r_end = idx + len(refl)
            self._ensure(r_end)
            self.buf[idx:r_end] += refl
            self.max_written = max(self.max_written, r_end)
        self.max_written = max(self.max_written, end)
        return end / float(SR)

    def append_clip(self, clip: np.ndarray, gain: float = 1.0, pan: float = 0.0, room: bool = True) -> tuple[float, float]:
        s0 = self.sec
        s1 = self.place_at(s0, clip, gain=gain, pan=pan, room=room)
        self.cursor = int(round(s1 * SR))
        return s0, s1

    def render_mp3(self, out_mp3: str, bitrate: str = "80k") -> float:
        total_n = max(1, self.max_written)
        audio = self.buf[:total_n].copy()
        rng = np.random.default_rng(20261201)
        wl = rng.standard_normal(total_n).astype(np.float32)
        wr = rng.standard_normal(total_n).astype(np.float32)
        rl = (wl + np.roll(wl, 1) + np.roll(wl, 2)) * 0.00034
        rr = (wr + np.roll(wr, 1) + np.roll(wr, 2)) * 0.00034
        room = np.empty((total_n, 2), dtype=np.float32)
        room[:, 0] = 0.78 * rl + 0.22 * rr
        room[:, 1] = 0.78 * rr + 0.22 * rl
        en = min(SR, total_n // 4)
        if en > 10:
            room[:en] *= np.linspace(0.0, 1.0, en, dtype=np.float32)[:, None]
            room[-en:] *= np.linspace(1.0, 0.0, en, dtype=np.float32)[:, None]
        audio += room
        audio = np.where(np.abs(audio) > 0.85, np.tanh(audio * 1.05) * 0.89, audio)
        pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            wav_p = tf.name
        try:
            with wave.open(wav_p, "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(SR)
                wf.writeframes(pcm16.tobytes())
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", wav_p, "-vn", "-ar", str(SR), "-ac", "2", "-b:a", bitrate, "-c:a", "libmp3lame", out_mp3],
                check=True,
            )
        finally:
            try:
                os.remove(wav_p)
            except OSError:
                pass
        return round(total_n / float(SR), 1)


def encode_mono_mp3(src_mp3: str, out_mp3: str, bitrate: str = "64k") -> float:
    pcm = decode_pcm_f32(src_mp3, trim_speech=True)
    arr = np.concatenate([np.zeros(int(SR * 0.06), dtype=np.float32), pcm, np.zeros(int(SR * 0.08), dtype=np.float32)])
    pcm16 = np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_p = tf.name
    try:
        with wave.open(wav_p, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SR)
            wf.writeframes(pcm16.tobytes())
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", wav_p, "-vn", "-ar", str(SR), "-ac", "1", "-b:a", bitrate, "-c:a", "libmp3lame", out_mp3],
            check=True,
        )
    finally:
        try:
            os.remove(wav_p)
        except OSError:
            pass
    return round(len(arr) / float(SR), 1)


async def synth_clip(vk: str, txt: str, sem: asyncio.Semaphore) -> str:
    os.makedirs(CACHE_DIR, exist_ok=True)
    voice, rate, pitch = VOICE_CFG[vk]
    clean = prep_spoken(txt)
    h = hashlib.sha1(f"{voice}|{rate}|{pitch}|{clean}".encode("utf-8")).hexdigest()[:16]
    dest = os.path.join(CACHE_DIR, f"{vk}_{h}.mp3")
    if os.path.exists(dest) and os.path.getsize(dest) > 500:
        return dest
    async with sem:
        for attempt in range(5):
            try:
                comm = edge_tts.Communicate(clean, voice=voice, rate=rate, pitch=pitch)
                await asyncio.wait_for(comm.save(dest), timeout=45.0)
                if os.path.exists(dest) and os.path.getsize(dest) > 500:
                    return dest
            except Exception as e:
                if attempt == 4:
                    raise RuntimeError(f"TTS failed {vk}: {clean[:30]} ({e})")
                await asyncio.sleep(0.5 * (attempt + 1))
    return dest


def pull_latest_from_relay(topic: str, existing_ids: set[str]) -> dict | None:
    url = f"https://ntfy.sh/{topic}/json?poll=1&since=all"
    lines: list[str] = []
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GrandTourDailyPublisher/1.0"})
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                lines = resp.read().decode("utf-8", errors="replace").splitlines()
            break
        except Exception as e:
            if attempt == 2:
                print(f"[gt-publish] Relay poll failed after 3 tries ({e}); skipping cleanly.", flush=True)
                return None
            import time as _t_rel
            _t_rel.sleep(2.0 * (attempt + 1))
    buckets: dict[str, dict] = {}
    for line in lines:
        try:
            ev = json.loads(line)
            if ev.get("event") != "message":
                continue
            obj = json.loads(ev.get("message") or "")
            if obj.get("v") != 2:
                continue
            uid = f"{obj.get('date')}_{obj.get('uid')}"
            b = buckets.setdefault(uid, {"date": str(obj.get("date") or ""), "sha": str(obj.get("sha") or ""), "n": int(obj.get("n", 0)), "parts": {}})
            b["parts"][int(obj.get("i", -1))] = str(obj.get("d") or "")
        except Exception:
            continue
    # Sort newest date first
    complete = []
    for b in buckets.values():
        if b["n"] > 0 and len(b["parts"]) == b["n"]:
            try:
                b64 = "".join(b["parts"][i] for i in range(b["n"]))
                raw = gzip.decompress(base64.b64decode(b64))
                if hashlib.sha256(raw).hexdigest()[:12] != b["sha"]:
                    continue
                pkg = json.loads(raw.decode("utf-8"))
                lid = str((pkg.get("lesson") or {}).get("id") or "")
                if lid and lid not in existing_ids:
                    complete.append((b["date"], pkg))
            except Exception:
                continue
    if not complete:
        return None
    complete.sort(key=lambda x: x[0], reverse=True)
    return complete[0][1]


def bump_sw_shell_cache() -> None:
    txt = open(SW_JS, encoding="utf-8").read()
    m = re.search(r"grand-tour-shell-v(\d+)", txt)
    if m:
        nv = int(m.group(1)) + 1
        txt = txt.replace(m.group(0), f"grand-tour-shell-v{nv}", 1)
        open(SW_JS, "w", encoding="utf-8").write(txt)
        print(f"[gt-publish] Bumped sw.js SHELL_CACHE -> v{nv}", flush=True)


async def publish_pkg(pkg: dict, data: dict) -> None:
    _ensure_audio_deps()
    L = pkg["lesson"]
    lid = L["id"]
    os.makedirs(OUT_AUDIO_DIR, exist_ok=True)
    os.makedirs(OUT_QUIZ_DIR, exist_ok=True)

    # Strict pre-mastering validation (counts & duration are soft preferences; check structure & hygiene)
    blob = json.dumps(L, ensure_ascii=False)
    assert "—" not in blob, "Em-dash found in incoming lesson"
    for bad in PII_FORBIDDEN:
        assert bad not in blob.lower(), f"PII leak blocked: {bad}"
    assert 2 <= len(L["acts"]) <= 8 and 4 <= len(L["quiz"]) <= 20, (
        f"Unexpected lesson structure: {len(L['acts'])} acts, {len(L['quiz'])} quizzes"
    )

    sem = asyncio.Semaphore(10)
    tasks: dict[tuple[str, str], asyncio.Task] = {}

    def queue(vk: str, txt: str) -> None:
        key = (vk, txt)
        if key not in tasks:
            tasks[key] = asyncio.create_task(synth_clip(vk, txt, sem))

    for spk, lst in BACKCHANNELS.items():
        for btxt in lst:
            queue(f"{spk}_BC", btxt)
    for act in L["acts"]:
        for spk, txt in act["turns"]:
            queue(spk, txt)
    for qi, q in enumerate(L["quiz"]):
        queue("D", q["voice_stem"])
        for kw in q["choice_keywords"]:
            queue("D", f"{kw}。")
        queue("D", q["brief"])
        queue("X" if qi % 2 == 0 else "D", q["exp_spoken"])

    print(f"[gt-publish] Synthesizing {len(tasks)} voice clips for {lid}...", flush=True)
    done = {k: await t for k, t in tasks.items()}

    bc_pcm = {
        spk: [decode_pcm_f32(done[(f"{spk}_BC", b)], trim_speech=True) for b in lst]
        for spk, lst in BACKCHANNELS.items()
    }

    total_chars = sum(len(t) for a in L["acts"] for _, t in a["turns"])
    unique_keys = list({(spk, txt) for act in L["acts"] for spk, txt in act["turns"]})
    with ThreadPoolExecutor(max_workers=6) as dpool:
        decoded_map = dict(zip(unique_keys, dpool.map(lambda k: decode_pcm_f32(done[k], trim_speech=True), unique_keys)))

    mixer = StereoMixer(est_minutes=max(25.0, total_chars / 220.0 + 3.0))
    mixer.advance(0.45)

    acts_meta = []
    timeline = []
    bc_i = 0
    for a_idx, act in enumerate(L["acts"]):
        acts_meta.append({
            "id": act["id"],
            "short": act["short"],
            "title": act["title"],
            "cover": act["cover"],
            "start": round(mixer.sec, 1),
            "blackboard": act["blackboard"],
        })
        turns = act["turns"]
        is_last = a_idx == len(L["acts"]) - 1
        for t_idx, (spk, txt) in enumerate(turns):
            clip = decoded_map[(spk, txt)]
            s0, s1 = mixer.append_clip(clip, gain=HOST_GAIN[spk], pan=HOST_PAN[spk], room=True)
            timeline.append({"s": round(s0, 2), "e": round(s1, 2), "spk": spk})
            is_tail = is_last and (t_idx >= len(turns) - 6)
            dur = s1 - s0
            if dur >= 8.5 and not is_tail and (t_idx % 2 == 1):
                other = {"W": "D", "D": "X", "X": "W"}[spk]
                mixer.place_at(s0 + dur * 0.56, bc_pcm[other][bc_i % len(bc_pcm[other])], gain=0.42, pan=HOST_PAN[other], room=True)
                bc_i += 1
            mixer.advance(0.15 if is_tail else 0.25)
        if not is_last:
            mixer.advance(0.55)
    mixer.advance(1.6)

    out_mp3 = os.path.join(OUT_AUDIO_DIR, f"course_{lid}.mp3")
    dur_s = mixer.render_mp3(out_mp3, bitrate="64k")
    assert dur_s >= 240.0, f"Mastered lecture unexpectedly truncated/corrupted: {dur_s}s"
    print(f"[gt-publish] Mastered audio/course_{lid}.mp3 ({dur_s/60:.1f} min, {total_chars} chars)", flush=True)

    def _encode_quiz(args: tuple[int, dict]) -> dict:
        qi, q = args
        qid = q["id"]
        encode_mono_mp3(done[("D", q["voice_stem"])], os.path.join(OUT_QUIZ_DIR, f"{qid}_stem.mp3"))
        opt_urls = []
        for oi, kw in enumerate(q["choice_keywords"]):
            encode_mono_mp3(done[("D", f"{kw}。")], os.path.join(OUT_QUIZ_DIR, f"{qid}_k{oi}.mp3"))
            opt_urls.append(f"./audio/quiz/{qid}_k{oi}.mp3")
        encode_mono_mp3(done[("D", q["brief"])], os.path.join(OUT_QUIZ_DIR, f"{qid}_b.mp3"))
        encode_mono_mp3(done[("X" if qi % 2 == 0 else "D", q["exp_spoken"])], os.path.join(OUT_QUIZ_DIR, f"{qid}_e.mp3"))
        return {
            "id": qid,
            "act_idx": q["act_idx"],
            "tag": q["tag"],
            "prompt": q["prompt"],
            "choices": q["choices"],
            "choice_keywords": q["choice_keywords"],
            "choice_aliases": q["choice_aliases"],
            "answer_idx": q["answer_idx"],
            "voice_keywords": q["voice_keywords"],
            "blackboard_note": q["blackboard_note"],
            "field_cue": q["field_cue"],
            "q_audio": f"./audio/quiz/{qid}_stem.mp3",
            "q_parts": {"stem": f"./audio/quiz/{qid}_stem.mp3", "opts": opt_urls},
            "e_audio": f"./audio/quiz/{qid}_e.mp3",
            "b_audio": f"./audio/quiz/{qid}_b.mp3",
        }

    with ThreadPoolExecutor(max_workers=6) as qpool:
        quiz_out = list(qpool.map(_encode_quiz, list(enumerate(L["quiz"]))))

    new_entry = {
        "id": lid,
        "day_num": L["day_num"],
        "release_date": L["release_date"],
        "country_id": L["country_id"],
        "country_label": L["country_label"],
        "code": L["code"],
        "stage": L.get("stage") or "WHY + WHAT",
        "short": L["short"],
        "title": L["title"],
        "sub": L["sub"],
        "cover": L["cover"],
        "act_covers": L["act_covers"],
        "accent": L["accent"],
        "pass_ratio": L.get("pass_ratio", 0.75),
        "audio": f"./audio/course_{lid}.mp3",
        "duration_sec": dur_s,
        "acts": acts_meta,
        "timeline": timeline,
        "film": None,
        "quiz": quiz_out,
    }
    data["lessons"].append(new_entry)
    data["updated_at"] = L["release_date"]
    if pkg.get("remaining_schedule") is not None:
        data["daily_schedule"] = pkg["remaining_schedule"]
    else:
        data["daily_schedule"] = [x for x in (data.get("daily_schedule") or []) if x.get("id") != lid]

    raw = json.dumps(data, ensure_ascii=False, indent=2)
    assert "—" not in raw, "Em-dash leaked into tour_data.json"
    for bad in PII_FORBIDDEN:
        assert bad not in raw.lower(), f"PII leak into tour_data.json: {bad}"
    open(DATA_JSON, "w", encoding="utf-8").write(raw)
    bump_sw_shell_cache()
    subprocess.run(["node", "--check", SW_JS], check=True)
    print(f"[gt-publish] SUCCESS! Published {L['code']} ({lid}) -> total {len(data['lessons'])} lessons!", flush=True)


def _write_github_output(key: str, val: str) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={val}\n")


def main() -> int:
    check_only = "--check-only" in sys.argv[1:]
    topic = (os.environ.get("GT_COURSE_NTFY_TOPIC") or DEFAULT_NTFY_TOPIC).strip()
    data = json.load(open(DATA_JSON, encoding="utf-8"))
    existing = {str(l.get("id") or "") for l in (data.get("lessons") or [])}
    pkg = pull_latest_from_relay(topic, existing)
    if not pkg:
        print("[gt-publish] No new unpublished lesson waiting on relay; already up to date.", flush=True)
        _write_github_output("has_new", "false")
        return 0
    lid = str((pkg.get("lesson") or {}).get("id") or "")
    _write_github_output("has_new", "true")
    if check_only:
        print(f"[gt-publish] New unpublished lesson detected on relay: {lid}", flush=True)
        return 0
    _ensure_audio_deps()
    asyncio.run(publish_pkg(pkg, data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
