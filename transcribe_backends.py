"""Transcription backends: NVIDIA Parakeet (onnx-asr) with faster-whisper fallback.

Every caller goes through transcribe_media(), which returns the transcript
contract the whole pipeline depends on:

    {
      "text": str,          # full punctuated transcript
      "language": str,      # whisper-style short code ("es", "en", ...)
      "segments": [
        {"start": float, "end": float, "text": str,
         "words": [{"word": str, "start": float, "end": float}, ...]},
      ],
    }

Invariants the consumers rely on (clip cutting, karaoke subtitles, Remotion):
  - word["word"] carries a LEADING SPACE on true word starts; continuation
    fragments are merged into their base word (merge_continuation_words).
  - all numerics are native Python floats (json.dump of the transcript).
  - words sorted by start, segments chronological, absolute file timestamps.

TRANSCRIBE_LANGUAGE env forces the spoken language instead of letting whisper
detect it (unset/"auto" = detect). Worth forcing on Hindustani sources: whisper
auto-detect on Hindi frequently slides into ENGLISH TRANSLATION mid-file, which
is how a Hindi upload comes back with English captions. The extra value
"hinglish" is not a whisper language — it transcribes as Hindi (Devanagari) and
romanises the result (translit.py), so the Latin caption presets still apply.

TRANSCRIBE_BACKEND env: "whisper" (default) | "parakeet".
The parakeet path falls back to whisper automatically when the model errors,
produces no usable words, or the detected language is outside its 25
supported European languages (e.g. Japanese/Chinese/Arabic uploads).
GPU whisper in turn falls back to CPU whisper on CUDA errors (VRAM is shared
with other models on the host, so loads can OOM under load).
"""
import os
import subprocess
import sys
import tempfile
import threading
import time

from subtitles import (
    get_whisper_config,
    WHISPER_TRANSCRIBE_PARAMS,
    merge_continuation_words,
    transcribe_prompt,
    whisper_supports_prompt,
)

import vocal_isolation

PARAKEET_MODEL_ID = "nemo-parakeet-tdt-0.6b-v3"

# Not a whisper language code: Hindi audio, Latin script. See translit.py.
HINGLISH = "hinglish"

# The 25 European languages parakeet-tdt-0.6b-v3 supports (ISO 639-1).
PARAKEET_LANGS = {
    "bg", "hr", "cs", "da", "nl", "en", "et", "fi", "fr", "de", "el", "hu",
    "it", "lv", "lt", "mt", "pl", "pt", "ro", "sk", "sl", "es", "sv", "ru",
    "uk",
}

def transcribe_language():
    """The language forced for this job, or None to let the backend detect it."""
    raw = (os.environ.get("TRANSCRIBE_LANGUAGE") or "").strip().lower()
    return None if raw in ("", "auto") else raw


def _asr_language(language):
    """The code the ASR model gets — hinglish is transcribed as Hindi."""
    return "hi" if language == HINGLISH else language


# Serializes GPU transcription across concurrent jobs so N jobs can't stack
# N model contexts / decode batches in VRAM. CPU whisper stays ungated
# (CTranslate2 models are thread-safe and that matches the old behavior).
_ASR_SLOTS = int(os.environ.get("ASR_GPU_CONCURRENCY", "1"))
_ASR_GATE = threading.Semaphore(_ASR_SLOTS)


class _NullGate:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_NULL_GATE = _NullGate()


class _TranscribeProgress:
    """Emits '🎙️ Transcribing… NN% (Xs)' lines at 25% steps.

    These are the only transcription lines cloud users see (log_view keeps
    them), so they must stay free of technical detail.
    """

    def __init__(self, total_seconds):
        self.total = max(float(total_seconds or 0), 0.0)
        self.started = time.time()
        self.next_pct = 25

    def update(self, position_seconds):
        if self.total <= 0:
            return
        pct = min(int(position_seconds / self.total * 100), 100)
        while pct >= self.next_pct and self.next_pct <= 100:
            elapsed = int(time.time() - self.started)
            print(f"🎙️ Transcribing… {self.next_pct}% ({elapsed}s)", flush=True)
            self.next_pct += 25

# --- whisper singleton ------------------------------------------------------

_whisper_model = None
_whisper_key = None
_whisper_lock = threading.Lock()
# Set after a CUDA failure (e.g. VRAM exhausted by other models on the GPU)
# so every later transcription goes straight to CPU instead of re-failing.
_whisper_force_cpu = False


def _get_whisper_model(language=None):
    """Process-wide WhisperModel singleton, rebuilt if the env config changes.

    Keeping the model resident avoids a full reload per transcription (which
    on GPU would also mean re-allocating a couple of GB of VRAM per job).
    ``language`` can change which model that is (a turbo build is not usable
    on Hindustani — see subtitles.TURBO_UNSAFE_LANGUAGES), and it is part of
    the cache key through the resolved model size.
    """
    global _whisper_model, _whisper_key
    cfg = get_whisper_config(language)
    if _whisper_force_cpu:
        cfg["device"] = "cpu"
        cfg["compute_type"] = "int8"
    key = (cfg["model_size"], cfg["device"], cfg["compute_type"])
    with _whisper_lock:
        if _whisper_model is None or _whisper_key != key:
            # torch FIRST, and not because this module uses it: the CUDA
            # userspace libs CTranslate2 needs ship inside torch's own package
            # (torch/lib/cublas64_12.dll), and it is torch's import that adds
            # that directory to the DLL search path. Import faster_whisper
            # first and the GPU load dies with "Library cublas64_12.dll is not
            # found or cannot be loaded", which trips _whisper_force_cpu for
            # the whole process. main.py only got away with it because
            # ultralytics happens to import torch before transcription starts.
            try:
                import torch  # noqa: F401
            except ImportError:
                pass
            from faster_whisper import WhisperModel
            _whisper_model = WhisperModel(key[0], device=key[1], compute_type=key[2])
            _whisper_key = key
    return _whisper_model, cfg["device"]


def _whisper_device():
    return "cpu" if _whisper_force_cpu else get_whisper_config()["device"]


def _run_whisper_once(media_path, **params):
    gate = _ASR_GATE if _whisper_device() != "cpu" else _NULL_GATE
    # The model is fetched inside the gate: release_models() drains the gate
    # before unloading, so a transcription can never start on a model that is
    # being dropped underneath it. The language still picks the build (a turbo
    # model is swapped for large-v3 on Hindustani, see subtitles.get_whisper_config).
    with gate:
        model, _device = _get_whisper_model(params.get("language"))
        segments, info = model.transcribe(media_path, **params)
        progress = _TranscribeProgress(getattr(info, "duration", 0))
        materialized = []
        for segment in segments:
            materialized.append(segment)
            progress.update(segment.end)
        # VAD trims trailing silence, so the last segment can end short of the
        # media duration — force the 100% line.
        progress.update(progress.total)
        return materialized, info


def run_whisper_transcription(media_path, **params):
    """Transcribe and FULLY materialize the segments inside the GPU gate.

    faster-whisper returns a lazy generator — decoding happens while
    iterating, so the gate must wrap list(segments), not just transcribe().
    Returns (segments_list, info).

    A CUDA failure (model load OOM, mid-decode, or a missing/mismatched
    library like libcublas) retries once on CPU and pins CPU for the rest of
    the process — the GPU is shared with other models, so a job must degrade
    instead of dying when VRAM runs out or the CUDA userspace libs are broken.

    Gated on the configured device rather than sniffing the error message for
    the word "cuda": CTranslate2's own library-load failure reads "Library
    libcublas.so.12 is not found or cannot be loaded" — no "cuda" in it — so
    message-sniffing missed exactly the failure this fallback exists for.
    """
    global _whisper_model, _whisper_force_cpu
    intended_device = ("cpu" if _whisper_force_cpu
                       else get_whisper_config(params.get("language"))["device"])
    try:
        return _run_whisper_once(media_path, **params)
    except RuntimeError as e:
        if _whisper_force_cpu or intended_device != "cuda":
            raise
        print(f"⚠️ [ASR] whisper GPU failed ({e}) — retrying on CPU", flush=True)
        _whisper_force_cpu = True
        with _whisper_lock:
            _whisper_model = None  # drop the GPU model to release its VRAM
        return _run_whisper_once(media_path, **params)


def _transcribe_with_whisper(media_path, romanize=True):
    language = transcribe_language()
    params = dict(WHISPER_TRANSCRIBE_PARAMS)
    if language:
        params["language"] = _asr_language(language)

    # Names and domain words, when the job supplied them. Dropped rather than
    # sent to a turbo model, which answers a prompt by translating to English.
    prompt = transcribe_prompt()
    if prompt:
        model_size = get_whisper_config(params.get("language"))["model_size"]
        if whisper_supports_prompt(model_size):
            # NOT also sent as hotwords, though that is the only thing that
            # would survive past the first 30s window: measured, it dropped
            # ~52s of a 110s Hindi slice. See CLAUDE.md.
            params["initial_prompt"] = prompt
        else:
            print(f"🎙️ [ASR] initial_prompt skipped — '{model_size}' "
                  f"translates instead of transcribing when prompted")

    # Laughter, crowd and music are the biggest remaining cause of dropped
    # lines on comedy sources, so optionally transcribe the voice alone. Fails
    # open to the original audio (vocal_isolation returns None), and the stem
    # is cached beside the transcript checkpoint so a resumed job pays once.
    asr_path = media_path
    if vocal_isolation.enabled():
        # Cached beside the source rather than in the job dir: this function
        # is not told where that is, and uploads/ is already swept by age and
        # capped by UPLOADS_MAX_GB, so the stem ages out with the video it
        # came from. A resumed job then reuses it instead of separating twice.
        stem = vocal_isolation.isolate_vocals(
            media_path, cache_path=f"{media_path}.vocals.wav", gate=_ASR_GATE)
        if stem:
            asr_path = stem

    segments, info = run_whisper_transcription(asr_path, **params)

    out_segments = []
    text_parts = []
    for segment in segments:
        words = [
            {"word": w.word, "start": float(w.start), "end": float(w.end)}
            for w in (segment.words or [])
        ]
        out_segments.append({
            "start": float(segment.start),
            "end": float(segment.end),
            "text": segment.text,
            "words": merge_continuation_words(words),
        })
        text_parts.append(segment.text.strip())

    transcript = {
        "text": " ".join(part for part in text_parts if part),
        "language": info.language,
        "segments": out_segments,
    }
    if language == HINGLISH and romanize:
        import translit
        transcript = translit.romanize_transcript(transcript)
    return transcript


# --- parakeet ---------------------------------------------------------------

_parakeet_model = None
_parakeet_lock = threading.Lock()


def _get_parakeet_model():
    global _parakeet_model
    with _parakeet_lock:
        if _parakeet_model is None:
            import onnx_asr
            model = onnx_asr.load_model(
                PARAKEET_MODEL_ID,
                providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
            )
            vad = onnx_asr.load_vad("silero")
            _parakeet_model = model.with_vad(vad).with_timestamps()
    return _parakeet_model


def release_models():
    """Drop the resident ASR models and hand their VRAM back to the GPU.

    main.py runs one job per process, so its singletons die with the job.
    The API process is different: ``/api/subtitle`` on a dubbed clip and the
    thumbnail studio transcribe in-process, and after the first such request
    the models sit in the long-lived uvicorn process for good. Measured in
    prod on 17-sep-2026: the API held 7.7 GB of a 20 GB GPU while idle
    (ctranslate2 whisper + onnxruntime CUDA parakeet + torch), and with eight
    jobs running alongside it NVENC could not open a session ("Generic error
    in an external library", exit 187, 0 bytes) and TransNetV2 hit CUDA OOM:
    5 of 12 jobs failed. The API calls this after each in-process
    transcription; a job process never needs to.

    Drains every gate slot first, so no transcription is mid-decode on the
    model being dropped, and both loaders fetch their model inside the gate.
    """
    global _whisper_model, _whisper_key, _parakeet_model
    for _ in range(_ASR_SLOTS):
        _ASR_GATE.acquire()
    try:
        with _whisper_lock:
            whisper, _whisper_model, _whisper_key = _whisper_model, None, None
        with _parakeet_lock:
            parakeet, _parakeet_model = _parakeet_model, None
    finally:
        for _ in range(_ASR_SLOTS):
            _ASR_GATE.release()
    if whisper is not None:
        try:
            # ctranslate2 frees the weights on unload, not on garbage
            # collection: the Python wrapper can outlive the last reference.
            whisper.model.unload_model()
        except Exception as e:
            print(f"⚠️ [ASR] whisper unload failed ({type(e).__name__}: {e})")
    del whisper, parakeet
    import gc
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    if "onnxruntime" in sys.modules or "faster_whisper" in sys.modules:
        print("🧹 [ASR] resident models released")


def _extract_wav(media_path):
    """Parakeet wants 16kHz mono PCM wav; ffmpeg-extract to a temp file."""
    fd, wav_path = tempfile.mkstemp(suffix=".wav", prefix="asr_")
    os.close(fd)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-i", media_path,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE, timeout=1800)
    return wav_path


def _words_from_tokens(tokens, timestamps, seg_start, seg_end):
    """Group parakeet BPE tokens into words with absolute timestamps.

    Verified on the prod model: tokens already carry the leading-space
    word-start convention (" T", "odo", " el", ...) and timestamps are token
    START times in seconds relative to the VAD segment. A token without a
    leading space (subword continuations, punctuation like ",") belongs to
    the previous word — same semantics merge_continuation_words expects.
    Word end is inferred: next word's start, capped near the word's last
    token so a long inter-word silence doesn't stretch the highlight.
    """
    words = []
    last_token_ts = []
    for token, ts in zip(tokens, timestamps):
        if not token:
            continue
        abs_ts = float(ts) + seg_start
        if token.startswith(" ") or not words:
            words.append({
                "word": token if token.startswith(" ") else " " + token,
                "start": abs_ts,
            })
            last_token_ts.append(abs_ts)
        else:
            words[-1]["word"] += token
            last_token_ts[-1] = abs_ts

    for i, word in enumerate(words):
        next_start = words[i + 1]["start"] if i + 1 < len(words) else seg_end
        cap = last_token_ts[i] + 0.6
        word["end"] = float(max(word["start"] + 0.05, min(next_start, cap)))

    return words


def _transcribe_with_parakeet(media_path):
    wav_path = _extract_wav(media_path)
    try:
        # 16kHz mono s16le wav -> 32000 bytes per second of audio.
        try:
            duration = os.path.getsize(wav_path) / 32000.0
        except OSError:
            duration = 0.0
        with _ASR_GATE:
            model = _get_parakeet_model()  # inside the gate: see release_models
            progress = _TranscribeProgress(duration)
            results = []
            for seg in model.recognize(wav_path):
                results.append(seg)
                progress.update(float(seg.end))
            progress.update(progress.total)
    finally:
        try:
            os.remove(wav_path)
        except OSError:
            pass

    out_segments = []
    text_parts = []
    for seg in results:
        seg_start = float(seg.start)
        seg_end = float(seg.end)
        seg_text = str(seg.text or "").strip()
        if not seg_text:
            continue
        out_segments.append({
            "start": seg_start,
            "end": seg_end,
            "text": seg_text,
            "words": _words_from_tokens(
                list(seg.tokens or []), list(seg.timestamps or []),
                seg_start, seg_end,
            ),
        })
        text_parts.append(seg_text)

    text = " ".join(text_parts)
    return {
        "text": text,
        "language": _detect_language(text),
        "segments": out_segments,
    }


def _detect_language(text):
    """Parakeet doesn't report a language; classify the transcribed text.

    py3langid is pure-Python and returns ISO 639-1 codes compatible with the
    whisper codes the pipeline expects (thumbnail titles, Gemini prompts).
    """
    sample = (text or "").strip()
    if len(sample) < 20:
        return "en"
    try:
        import py3langid
        lang, _score = py3langid.classify(sample[:4000])
        return lang
    except Exception:
        return "en"


def _parakeet_fallback_reason(transcript, duration_hint=None):
    """Return why the parakeet result is untrustworthy, or None if it's fine."""
    segments = transcript.get("segments") or []
    total_words = sum(len(s.get("words") or []) for s in segments)
    if total_words == 0:
        return "no words recognized"
    language = transcript.get("language")
    if language not in PARAKEET_LANGS:
        return f"language '{language}' outside parakeet's supported set"
    duration = duration_hint or (segments[-1]["end"] if segments else 0)
    # Real speech averages >100 wpm; under ~12 wpm on a long video means the
    # audio was mostly not recognized (e.g. unsupported language or music).
    if duration > 60 and total_words < duration * 0.2:
        return f"only {total_words} words in {duration:.0f}s of audio"
    return None


# --- public entry point -----------------------------------------------------

class NoAudioError(Exception):
    """The media has no audio track — nothing to transcribe."""


def _has_audio_stream(media_path) -> bool:
    """True if the file has at least one audio stream (ffprobe)."""
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", media_path],
            capture_output=True, text=True, timeout=60,
        )
        return bool(out.stdout.strip())
    except Exception:
        return True  # probe failed — don't block, let the backend try


def transcribe_media(media_path, romanize=True):
    """Transcribe with the configured backend, falling back to whisper.

    ``romanize=False`` keeps a Hinglish job's transcript in Devanagari: the
    source sidecar (source_sidecar.py) stores it raw so one transcript can
    serve both a ``hi`` and a ``hinglish`` job, and romanises on the way out.
    """
    # Silent videos (AI-generated clips, muted screen recordings) have no audio
    # stream; every ASR backend then crashes deep inside libav with an opaque
    # "tuple index out of range". Detect it up front and fail with a clear,
    # actionable reason instead.
    if not _has_audio_stream(media_path):
        raise NoAudioError(
            "This video has no audio track. OpenShorts finds viral moments from "
            "speech, so it needs a video with audio.")

    backend = os.environ.get("TRANSCRIBE_BACKEND", "whisper").strip().lower()

    # Parakeet only speaks 25 European languages and reports none of them back
    # for a forced choice, so a forced language outside that set goes straight
    # to whisper instead of paying for a run we would reject anyway.
    forced = transcribe_language()
    if backend == "parakeet" and forced and _asr_language(forced) not in PARAKEET_LANGS:
        print(f"🎙️ [ASR] language '{forced}' unsupported by parakeet — using whisper")
        backend = "whisper"

    if backend == "parakeet":
        try:
            transcript = _transcribe_with_parakeet(media_path)
            reason = _parakeet_fallback_reason(transcript)
            if reason is None:
                print(f"🎙️ [ASR] parakeet ok: lang={transcript['language']} "
                      f"segments={len(transcript['segments'])}")
                return transcript
            print(f"⚠️ [ASR] parakeet result rejected ({reason}) — "
                  f"falling back to whisper")
        except Exception as e:
            print(f"⚠️ [ASR] parakeet failed ({type(e).__name__}: {e}) — "
                  f"falling back to whisper")

    return _transcribe_with_whisper(media_path, romanize=romanize)
