"""Transcripts and a usage ledger saved NEXT TO the source video.

Every module that transcribes a source (the clip maker, the chat route, the
comedy studio, the Thumbnail Studio, Movie Recap / Shorts / Edits) goes
through :func:`get_or_transcribe`, so a video is heard once, ever, however
many kinds of clips are later cut from it. Beside ``MyVideo.mp4`` it leaves:

    MyVideo.transcript.json   the master: the transcribe_media() shape with
                              word timings, plus an ``openshorts`` block (the
                              file fingerprint and the settings it was heard
                              with). Only this file is ever READ back.
    MyVideo.transcript.srt    exports for a human (or another editor). Named
    MyVideo.transcript.vtt    ``.transcript.*`` on purpose: a film arrives with
    MyVideo.transcript.txt    its own ``MyVideo.srt`` and that must never be
                              overwritten.
    MyVideo.openshorts.json   the ledger: which module made what, when, from
                              which time ranges.
    MyVideo.clips.txt         the same ledger written for a person.

Why the JSON and not the SRT is the thing reused: captions need a time per
WORD, and an SRT only keeps one per line.

Matching is by CONTENT, not by name (size + sha256 of the first and last
4 MB), so a renamed file still matches and a different file that happens to
share a name does not. A transcript is reused only when the settings it was
heard with are at least as good as the ones asked for now (see
:func:`compatible`): a turbo transcript of a Hindi source is not silently
handed to a job that asked for large-v3, and one made without vocal
isolation is not reused by a job that asked for it. Hinglish is stored RAW
(Devanagari) and romanised on the way out, so one Hindi transcript serves
both ``hi`` and ``hinglish`` jobs.

Where the files go: beside the video when it is the user's own file. A
video under the app's own ``uploads/`` or ``output/`` (a browser upload, a
YouTube download) has no meaningful "source folder" and those are swept by
age, so its files go to ``output/.sources/<hash>/`` instead (dot-dirs are
skipped by both output sweeps) — the content key still finds them when the
same video comes back. A folder that refuses the write (read-only share)
falls back to the same cache.

Nothing here may fail a job: every write is best effort and every read that
goes wrong means "transcribe normally". Off in cloud mode
(``BILLING_ENABLED``) and with ``SOURCE_SIDECARS=0``.
"""

import hashlib
import json
import os
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))

TRANSCRIPT_SUFFIX = ".transcript.json"
EXPORT_SUFFIXES = (".transcript.srt", ".transcript.vtt", ".transcript.txt")
LEDGER_SUFFIX = ".openshorts.json"
NOTES_SUFFIX = ".clips.txt"

HASH_CHUNK = 4 * 1024 * 1024
LEDGER_VERSION = 1

# Human names for the ledger's ``module`` keys.
MODULE_LABELS = {
    "clips": "clip maker (AI picks)",
    "manual_clips": "clip maker (chat picks)",
    "comedy": "comedy studio",
    "thumbnail": "thumbnail studio",
    "recap": "movie recap",
    "movie_shorts": "movie shorts",
    "movie_edits": "movie edits",
}

_LOCK = threading.Lock()


def _truthy(value):
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def enabled():
    if _truthy(os.environ.get("BILLING_ENABLED")):
        return False
    return (os.environ.get("SOURCE_SIDECARS") or "1").strip().lower() not in {"0", "false", "no", "off"}


def cache_root():
    return os.environ.get("SIDECAR_CACHE_DIR") or os.path.join(ROOT, "output", ".sources")


def _managed_dirs():
    dirs = set()
    for name in ("uploads", "output"):
        dirs.add(os.path.normcase(os.path.abspath(os.path.join(ROOT, name))))
        dirs.add(os.path.normcase(os.path.abspath(name)))
    return dirs


def _is_managed(video_path):
    p = os.path.normcase(os.path.abspath(video_path))
    for d in _managed_dirs():
        if p == d or p.startswith(d + os.sep):
            return True
    return False


# --- fingerprint --------------------------------------------------------------

def fingerprint(video_path):
    """``{"size", "sha256"}`` over the first and last 4 MB. Reads 8 MB at most,
    whatever the file size, so checking a 4 GB film costs nothing."""
    size = os.path.getsize(video_path)
    h = hashlib.sha256()
    h.update(str(size).encode())
    with open(video_path, "rb") as f:
        h.update(f.read(HASH_CHUNK))
        if size > 2 * HASH_CHUNK:
            f.seek(size - HASH_CHUNK)
            h.update(f.read(HASH_CHUNK))
    return {"size": size, "sha256": h.hexdigest()}


def _same_file(a, b):
    return bool(a and b) and a.get("size") == b.get("size") and a.get("sha256") == b.get("sha256")


# --- where the files live -------------------------------------------------------

def _beside_base(video_path):
    return os.path.splitext(os.path.abspath(video_path))[0]


def _cache_base(video_path, fp):
    stem = os.path.splitext(os.path.basename(video_path))[0]
    return os.path.join(cache_root(), fp["sha256"][:16], stem)


def _candidate_bases(video_path, fp):
    """Where to LOOK, preferred first."""
    bases = []
    if not _is_managed(video_path):
        bases.append(_beside_base(video_path))
    bases.append(_cache_base(video_path, fp))
    # A file renamed or moved after it was transcribed: the cache keeps a
    # pointer to where its sidecars were written.
    for base in _read_pointer(fp):
        if base not in bases:
            bases.append(base)
    d = os.path.dirname(_cache_base(video_path, fp))
    if os.path.isdir(d):
        # The cache dir is keyed by content, so a renamed upload still has
        # its files under the OLD stem.
        for name in sorted(os.listdir(d)):
            if name.endswith(TRANSCRIPT_SUFFIX) or name.endswith(LEDGER_SUFFIX):
                stem = name[: -len(TRANSCRIPT_SUFFIX if name.endswith(TRANSCRIPT_SUFFIX) else LEDGER_SUFFIX)]
                base = os.path.join(d, stem)
                if base not in bases:
                    bases.append(base)
    return bases


def _pointer_path(fp):
    return os.path.join(cache_root(), fp["sha256"][:16], "pointer.json")


def _read_pointer(fp):
    try:
        with open(_pointer_path(fp), encoding="utf-8") as f:
            return [b for b in json.load(f).get("bases") or [] if isinstance(b, str)]
    except Exception:  # noqa: BLE001
        return []


def _remember_base(fp, base):
    """Best effort: note in the cache where this file's sidecars live."""
    try:
        bases = _read_pointer(fp)
        if base in bases:
            return
        bases = ([base] + bases)[:10]
        _write_json(_pointer_path(fp), {"bases": bases})
    except Exception:  # noqa: BLE001
        pass


def _write_json(path, data):
    import jsonfile
    jsonfile.dump_atomic(path, data, indent=2)


def _write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def _write_bundle(video_path, fp, files):
    """Write ``{suffix: (kind, data)}`` beside the video, or in the cache when
    the folder is managed or refuses the write. Returns the base used."""
    bases = []
    if not _is_managed(video_path):
        bases.append(_beside_base(video_path))
    bases.append(_cache_base(video_path, fp))
    last = None
    for base in bases:
        try:
            for suffix, (kind, data) in files.items():
                if kind == "json":
                    _write_json(base + suffix, data)
                else:
                    _write_text(base + suffix, data)
            if base != _cache_base(video_path, fp):
                _remember_base(fp, base)
            return base
        except OSError as e:
            last = e
            print(f"⚠️ [sidecar] could not write next to {base} ({e}) — trying the cache")
    if last:
        raise last
    return None


# --- settings ---------------------------------------------------------------------

def current_settings():
    """What a transcription started now would be heard with."""
    from subtitles import get_whisper_config, transcribe_prompt, whisper_supports_prompt
    import transcribe_backends as tb
    import vocal_isolation
    language = tb.transcribe_language()
    asr_language = tb._asr_language(language) if language else None
    backend = (os.environ.get("TRANSCRIBE_BACKEND") or "whisper").strip().lower()
    model = get_whisper_config(asr_language)["model_size"]
    prompt = transcribe_prompt()
    if prompt and not whisper_supports_prompt(model):
        prompt = None  # transcribe_backends drops it on turbo too
    return {
        "language": language,
        "asr_language": asr_language,
        "backend": backend,
        "model": model,
        "vocals": bool(vocal_isolation.enabled()),
        "prompt": prompt,
    }


def _is_turbo(model):
    return "turbo" in (model or "").lower()


def compatible(stored, wanted, detected_language=None):
    """``(ok, reason)``: may a transcript heard with ``stored`` serve a job
    asking for ``wanted``? Reuse when the stored one is at least as good."""
    stored = stored or {}
    want_lang = wanted.get("asr_language")
    if want_lang:
        have = stored.get("asr_language") or detected_language
        if have != want_lang:
            return False, f"heard as '{have or 'auto'}', this job asks for '{want_lang}'"
    want_model, have_model = wanted.get("model"), stored.get("model")
    if want_model and want_model != have_model and stored.get("backend") != "parakeet":
        if _is_turbo(have_model) and not _is_turbo(want_model):
            return False, f"heard with '{have_model}', this job asks for '{want_model}'"
    if wanted.get("vocals") and not stored.get("vocals"):
        return False, "heard without vocal isolation, this job asks for it"
    if wanted.get("prompt") and wanted.get("prompt") != stored.get("prompt"):
        return False, "this job lists names/terms the saved transcript was not heard with"
    return True, ""


# --- exports ----------------------------------------------------------------------

def _ts(seconds, sep=","):
    seconds = max(float(seconds or 0), 0.0)
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def _clock(seconds):
    seconds = int(max(float(seconds or 0), 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _segments(transcript):
    return [s for s in (transcript or {}).get("segments") or [] if (s.get("text") or "").strip()]


def to_srt(transcript):
    out = []
    for i, seg in enumerate(_segments(transcript), 1):
        out.append(f"{i}\n{_ts(seg['start'])} --> {_ts(seg['end'])}\n{seg['text'].strip()}\n")
    return "\n".join(out)


def to_vtt(transcript):
    out = ["WEBVTT", ""]
    for seg in _segments(transcript):
        out.append(f"{_ts(seg['start'], '.')} --> {_ts(seg['end'], '.')}\n{seg['text'].strip()}\n")
    return "\n".join(out)


def to_txt(transcript):
    return "\n".join(f"[{_clock(seg['start'])}] {seg['text'].strip()}"
                     for seg in _segments(transcript)) + "\n"


# --- transcript -------------------------------------------------------------------

def _finalize(raw):
    """What the job gets: the raw transcript, romanised for a Hinglish job."""
    import copy
    import transcribe_backends as tb
    transcript = copy.deepcopy(raw)
    transcript.pop("openshorts", None)
    if tb.transcribe_language() == tb.HINGLISH:
        import translit
        transcript = translit.romanize_if_needed(transcript)
    return transcript


def find_transcript(video_path, wanted=None, fp=None):
    """``(raw_transcript, path, reason)``. ``raw_transcript`` is None when
    nothing usable is saved; ``reason`` then says why (for the log)."""
    fp = fp or fingerprint(video_path)
    wanted = current_settings() if wanted is None else wanted
    reason = "no saved transcript"
    for base in _candidate_bases(video_path, fp):
        path = base + TRANSCRIPT_SUFFIX
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8-sig") as f:
                raw = json.load(f)
            meta = raw.get("openshorts") or {}
            if not _same_file(meta.get("source"), fp):
                reason = f"{os.path.basename(path)} belongs to a different file"
                continue
            if not raw.get("segments"):
                reason = f"{os.path.basename(path)} has no segments"
                continue
            ok, why = compatible(meta.get("settings"), wanted, raw.get("language"))
            if not ok:
                reason = why
                continue
            return raw, path, ""
        except Exception as e:  # noqa: BLE001
            reason = f"{os.path.basename(path)} is unreadable ({e})"
    return None, None, reason


def save_transcript(video_path, raw, settings, fp=None, finalized=None):
    """Write the master JSON and the three exports. Returns the JSON path."""
    fp = fp or fingerprint(video_path)
    body = dict(raw)
    body["openshorts"] = {
        "source": {**fp, "name": os.path.basename(video_path)},
        "settings": settings,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    readable = finalized if finalized is not None else raw
    base = _write_bundle(video_path, fp, {
        TRANSCRIPT_SUFFIX: ("json", body),
        ".transcript.srt": ("text", to_srt(readable)),
        ".transcript.vtt": ("text", to_vtt(readable)),
        ".transcript.txt": ("text", to_txt(readable)),
    })
    return base + TRANSCRIPT_SUFFIX if base else None


def _default_transcriber(media_path):
    from transcribe_backends import transcribe_media
    return transcribe_media(media_path, romanize=False)


def get_or_transcribe(video_path, transcriber=None):
    """The transcript of ``video_path`` for this job: reused from a sidecar
    when one fits, otherwise transcribed and saved for the next module.

    ``transcriber`` must return the RAW transcript (no Hinglish romanisation);
    the default calls ``transcribe_media(..., romanize=False)``. NoAudioError
    and every transcription error propagate exactly as before.
    """
    transcriber = transcriber or _default_transcriber
    if not enabled():
        return _finalize(transcriber(video_path))

    fp = settings = None
    try:
        fp = fingerprint(video_path)
        settings = current_settings()
        raw, path, reason = find_transcript(video_path, settings, fp)
        if raw is not None:
            print(f"♻️ Reusing the transcript saved with this video "
                  f"({len(raw['segments'])} segments, {path}) — skipping transcription.")
            return _finalize(raw)
        if reason != "no saved transcript":
            print(f"🎙️ Saved transcript not reused: {reason}.")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [sidecar] lookup skipped ({e})")

    raw = transcriber(video_path)
    finalized = _finalize(raw)
    if fp is not None:
        try:
            path = save_transcript(video_path, raw, settings, fp, finalized)
            if path:
                print(f"💾 Transcript saved for reuse: {path}")
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [sidecar] transcript not saved ({e})")
    return finalized


# --- ledger -----------------------------------------------------------------------

def _ledger_path(video_path, fp):
    """The existing ledger for this file, or None."""
    for base in _candidate_bases(video_path, fp):
        path = base + LEDGER_SUFFIX
        if os.path.isfile(path):
            return path
    return None


def _read_ledger(path, fp):
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if _same_file(data.get("source"), fp):
            return data
    except Exception:  # noqa: BLE001
        pass
    return None


def _norm_ranges(ranges):
    out = []
    for r in ranges or []:
        try:
            if isinstance(r, dict):
                s, e = float(r.get("start")), float(r.get("end"))
            else:
                s, e = float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if e > s:
            out.append([round(s, 2), round(e, 2)])
    return out


def render_notes(ledger, video_name):
    lines = [f"OpenShorts: what has been made from {video_name}", ""]
    t = ledger.get("transcript") or {}
    if t:
        s = t.get("settings") or {}
        lines.append(f"Transcribed: {t.get('created', '?')}  language={t.get('language') or '?'}  "
                     f"model={s.get('model') or '?'}  file={t.get('file') or '?'}")
        lines.append("")
    uses = ledger.get("uses") or []
    if not uses:
        lines.append("No clips made yet.")
    for u in uses:
        label = MODULE_LABELS.get(u.get("module"), u.get("module") or "?")
        count = u.get("count")
        what = f"{count} clip{'s' if count != 1 else ''}" if count is not None else ""
        job = f"job {u['job_id']}" if u.get("job_id") else ""
        lines.append("  ".join(x for x in (u.get("at", "?"), label, what, job) if x))
        if u.get("note"):
            lines.append(f"    {u['note']}")
        ranges = u.get("ranges") or []
        if ranges:
            lines.append("    " + ", ".join(f"{_clock(s)}-{_clock(e)}" for s, e in ranges))
    return "\n".join(lines) + "\n"


def _acquire(lock_path, timeout=10.0, stale=60.0):
    """Cross-process lock: clip jobs are separate processes."""
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > stale:
                    os.remove(lock_path)
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                return False
            time.sleep(0.1)


def record_use(video_path, module, job_id=None, ranges=None, count=None, note=None):
    """Append (or replace, same module + job) one entry in the ledger and
    rewrite ``.clips.txt``. Best effort: never raises."""
    if not enabled() or not video_path or not os.path.isfile(video_path):
        return False
    try:
        fp = fingerprint(video_path)
        entry = {
            "module": module,
            "job_id": job_id,
            "at": time.strftime("%Y-%m-%d %H:%M"),
            "count": count,
            "ranges": _norm_ranges(ranges),
        }
        if note:
            entry["note"] = str(note)[:300]
        with _LOCK:
            existing = _ledger_path(video_path, fp)
            lock_base = existing[: -len(LEDGER_SUFFIX)] if existing else (
                _cache_base(video_path, fp) if _is_managed(video_path) else _beside_base(video_path))
            os.makedirs(os.path.dirname(lock_base), exist_ok=True)
            lock = lock_base + ".openshorts.lock"
            got = _acquire(lock)
            try:
                ledger = (_read_ledger(existing, fp) if existing else None) or {
                    "version": LEDGER_VERSION,
                    "source": {**fp, "name": os.path.basename(video_path)},
                    "uses": [],
                }
                ledger["source"]["name"] = os.path.basename(video_path)
                t_raw, t_path, _ = find_transcript(video_path, wanted={}, fp=fp)
                if t_raw is not None:
                    meta = t_raw.get("openshorts") or {}
                    ledger["transcript"] = {
                        "file": os.path.basename(t_path),
                        "created": meta.get("created"),
                        "language": t_raw.get("language"),
                        "settings": meta.get("settings"),
                    }
                uses = [u for u in ledger.get("uses") or []
                        if not (job_id and u.get("module") == module and u.get("job_id") == job_id)]
                uses.append(entry)
                ledger["uses"] = uses
                ledger["updated"] = entry["at"]
                _write_bundle(video_path, fp, {
                    LEDGER_SUFFIX: ("json", ledger),
                    NOTES_SUFFIX: ("text", render_notes(ledger, os.path.basename(video_path))),
                })
            finally:
                if got:
                    try:
                        os.remove(lock)
                    except OSError:
                        pass
        return True
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [sidecar] usage not recorded ({e})")
        return False


def status(video_path):
    """What the dashboard shows for a source: transcribed? used by whom?"""
    out = {"enabled": enabled(), "transcribed": False, "transcript": None,
           "uses": [], "by_module": {}}
    if not enabled() or not os.path.isfile(video_path):
        return out
    fp = fingerprint(video_path)
    raw, path, _ = find_transcript(video_path, wanted={}, fp=fp)
    if raw is not None:
        meta = raw.get("openshorts") or {}
        ok, why = compatible(meta.get("settings"), current_settings(), raw.get("language"))
        out["transcribed"] = True
        out["transcript"] = {
            "path": path, "created": meta.get("created"), "language": raw.get("language"),
            "segments": len(raw.get("segments") or []), "settings": meta.get("settings"),
            "reusable_now": ok, "not_reusable_because": why or None,
        }
    lpath = _ledger_path(video_path, fp)
    ledger = _read_ledger(lpath, fp) if lpath else None
    if ledger:
        out["uses"] = ledger.get("uses") or []
        out["ledger_path"] = lpath
        for u in out["uses"]:
            m = u.get("module") or "?"
            out["by_module"][m] = out["by_module"].get(m, 0) + 1
    return out


def used_ranges(video_path, modules=None):
    """Every ``[start, end]`` already cut from this file (optionally only by
    ``modules``), for a picker that should prefer fresh moments."""
    st = status(video_path)
    out = []
    for u in st["uses"]:
        if modules and u.get("module") not in modules:
            continue
        out.extend(u.get("ranges") or [])
    return sorted(out)
