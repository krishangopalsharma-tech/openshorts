"""source_sidecar: transcripts and the usage ledger saved beside the source."""

import json
import os

import pytest

import source_sidecar as sc

DEVANAGARI = {
    "text": "नमस्ते दोस्तों",
    "language": "hi",
    "segments": [{"start": 0.0, "end": 1.5, "text": " नमस्ते दोस्तों",
                  "words": [{"word": " नमस्ते", "start": 0.0, "end": 0.7},
                            {"word": " दोस्तों", "start": 0.7, "end": 1.5}]}],
}
ENGLISH = {
    "text": "Hello there. Second line.",
    "language": "en",
    "segments": [
        {"start": 0.0, "end": 1.2, "text": " Hello there.",
         "words": [{"word": " Hello", "start": 0.0, "end": 0.5}, {"word": " there.", "start": 0.5, "end": 1.2}]},
        {"start": 61.0, "end": 62.5, "text": " Second line.",
         "words": [{"word": " Second", "start": 61.0, "end": 61.6}, {"word": " line.", "start": 61.6, "end": 62.5}]},
    ],
}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("SIDECAR_CACHE_DIR", str(tmp_path / "cache"))
    for k in ("BILLING_ENABLED", "SOURCE_SIDECARS", "TRANSCRIBE_LANGUAGE", "TRANSCRIBE_PROMPT",
              "TRANSCRIBE_VOCALS", "TRANSCRIBE_BACKEND", "WHISPER_MODEL"):
        monkeypatch.delenv(k, raising=False)


def _video(tmp_path, name="MyVideo.mp4", content=b"fake video bytes"):
    d = tmp_path / "library"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_bytes(content)
    return str(p)


class Counter:
    def __init__(self, transcript):
        self.transcript = transcript
        self.calls = 0

    def __call__(self, path):
        self.calls += 1
        return json.loads(json.dumps(self.transcript))


def test_first_run_saves_beside_and_second_run_reuses(tmp_path):
    video = _video(tmp_path)
    t = Counter(ENGLISH)
    first = sc.get_or_transcribe(video, transcriber=t)
    second = sc.get_or_transcribe(video, transcriber=t)
    assert t.calls == 1
    assert first == second
    assert "openshorts" not in second
    base = os.path.splitext(video)[0]
    for suffix in (".transcript.json", ".transcript.srt", ".transcript.vtt", ".transcript.txt"):
        assert os.path.isfile(base + suffix), suffix
    srt = open(base + ".transcript.srt", encoding="utf-8").read()
    assert "00:01:01,000 --> 00:01:02,500" in srt
    assert open(base + ".transcript.vtt", encoding="utf-8").read().startswith("WEBVTT")
    assert "[01:01] Second line." in open(base + ".transcript.txt", encoding="utf-8").read()


def test_never_overwrites_the_films_own_srt(tmp_path):
    video = _video(tmp_path)
    own = os.path.splitext(video)[0] + ".srt"
    with open(own, "w", encoding="utf-8") as f:
        f.write("the real subtitles")
    sc.get_or_transcribe(video, transcriber=Counter(ENGLISH))
    assert open(own, encoding="utf-8").read() == "the real subtitles"


def test_different_file_with_the_same_name_is_not_reused(tmp_path):
    video = _video(tmp_path)
    t = Counter(ENGLISH)
    sc.get_or_transcribe(video, transcriber=t)
    with open(video, "wb") as f:
        f.write(b"another video entirely")
    sc.get_or_transcribe(video, transcriber=t)
    assert t.calls == 2


def test_renamed_file_still_matches(tmp_path):
    video = _video(tmp_path)
    t = Counter(ENGLISH)
    sc.get_or_transcribe(video, transcriber=t)
    renamed = os.path.join(os.path.dirname(video), "Renamed.mp4")
    os.rename(video, renamed)
    sc.get_or_transcribe(renamed, transcriber=t)
    assert t.calls == 1


def test_hinglish_is_stored_raw_and_romanised_on_the_way_out(tmp_path, monkeypatch):
    video = _video(tmp_path)
    t = Counter(DEVANAGARI)
    monkeypatch.setenv("TRANSCRIBE_LANGUAGE", "hinglish")
    out = sc.get_or_transcribe(video, transcriber=t)
    assert out["language"] == "hinglish"
    assert "नमस्ते" not in out["text"]
    stored = json.load(open(os.path.splitext(video)[0] + ".transcript.json", encoding="utf-8"))
    assert "नमस्ते" in stored["text"]
    # The same saved transcript serves a plain Hindi job, in Devanagari.
    monkeypatch.setenv("TRANSCRIBE_LANGUAGE", "hi")
    out_hi = sc.get_or_transcribe(video, transcriber=t)
    assert t.calls == 1
    assert "नमस्ते" in out_hi["text"]


def test_language_mismatch_transcribes_again(tmp_path, monkeypatch):
    video = _video(tmp_path)
    t = Counter(ENGLISH)
    sc.get_or_transcribe(video, transcriber=t)          # auto -> detected en
    monkeypatch.setenv("TRANSCRIBE_LANGUAGE", "en")
    sc.get_or_transcribe(video, transcriber=t)          # en matches detected en
    assert t.calls == 1
    monkeypatch.setenv("TRANSCRIBE_LANGUAGE", "hi")
    sc.get_or_transcribe(video, transcriber=t)
    assert t.calls == 2


@pytest.mark.parametrize("stored,wanted,ok", [
    ({"model": "large-v3-turbo"}, {"model": "large-v3"}, False),
    ({"model": "large-v3"}, {"model": "large-v3-turbo"}, True),
    ({"model": "large-v3", "vocals": False}, {"model": "large-v3", "vocals": True}, False),
    ({"model": "large-v3", "vocals": True}, {"model": "large-v3", "vocals": False}, True),
    ({"model": "large-v3", "prompt": None}, {"model": "large-v3", "prompt": "Ajay"}, False),
    ({"model": "large-v3", "prompt": "Ajay"}, {"model": "large-v3", "prompt": None}, True),
    ({"asr_language": "hi", "model": "m"}, {"asr_language": "hi", "model": "m"}, True),
    ({"asr_language": None, "model": "m"}, {"asr_language": "es", "model": "m"}, False),
    # An empty request (the ledger and status read) takes anything.
    ({"model": "large-v3-turbo", "vocals": False}, {}, True),
])
def test_compatible(stored, wanted, ok):
    assert sc.compatible(stored, wanted, detected_language="en")[0] is ok


def test_files_of_an_upload_go_to_the_cache_not_uploads(tmp_path, monkeypatch):
    uploads = tmp_path / "app" / "uploads"
    uploads.mkdir(parents=True)
    video = uploads / "job123_Episode.mp4"
    video.write_bytes(b"uploaded bytes")
    monkeypatch.setattr(sc, "_managed_dirs", lambda: {os.path.normcase(str(uploads))})
    t = Counter(ENGLISH)
    sc.get_or_transcribe(str(video), transcriber=t)
    assert not any(n.endswith(".transcript.json") for n in os.listdir(uploads))
    # Same bytes uploaded again under another job id: reused from the cache.
    again = uploads / "job456_Episode.mp4"
    again.write_bytes(b"uploaded bytes")
    sc.get_or_transcribe(str(again), transcriber=t)
    assert t.calls == 1


def test_ledger_records_and_replaces_by_job(tmp_path):
    video = _video(tmp_path)
    sc.get_or_transcribe(video, transcriber=Counter(ENGLISH))
    assert sc.record_use(video, "clips", job_id="j1", ranges=[[10, 40], {"start": 65, "end": 95}], count=2)
    assert sc.record_use(video, "clips", job_id="j1", ranges=[[10, 40]], count=1)
    assert sc.record_use(video, "recap", job_id="s1/recap-1", ranges=[[100, 160]], count=1, note="part 1")
    st = sc.status(video)
    assert st["transcribed"] and st["transcript"]["reusable_now"]
    assert st["by_module"] == {"clips": 1, "recap": 1}
    assert sc.used_ranges(video) == [[10.0, 40.0], [100.0, 160.0]]
    notes = open(os.path.splitext(video)[0] + ".clips.txt", encoding="utf-8").read()
    assert "clip maker (AI picks)" in notes and "movie recap" in notes
    assert "00:10-00:40" in notes and "01:40-02:40" in notes


def test_off_in_cloud_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "1")
    video = _video(tmp_path)
    t = Counter(ENGLISH)
    sc.get_or_transcribe(video, transcriber=t)
    sc.get_or_transcribe(video, transcriber=t)
    assert t.calls == 2
    assert not sc.record_use(video, "clips", job_id="j1")
    assert os.listdir(os.path.dirname(video)) == ["MyVideo.mp4"]


def test_unwritable_folder_falls_back_to_cache(tmp_path, monkeypatch):
    video = _video(tmp_path)
    beside = os.path.splitext(video)[0]
    real = sc._write_json

    def refuse(path, data):
        if path.startswith(beside):
            raise PermissionError("read-only share")
        return real(path, data)
    monkeypatch.setattr(sc, "_write_json", refuse)
    t = Counter(ENGLISH)
    sc.get_or_transcribe(video, transcriber=t)
    sc.get_or_transcribe(video, transcriber=t)
    assert t.calls == 1
    assert not os.path.exists(beside + ".transcript.json")


def test_no_audio_error_propagates(tmp_path):
    from transcribe_backends import NoAudioError
    video = _video(tmp_path)

    def silent(path):
        raise NoAudioError("no audio")
    with pytest.raises(NoAudioError):
        sc.get_or_transcribe(video, transcriber=silent)


def test_status_reports_a_transcript_the_current_settings_would_not_reuse(tmp_path, monkeypatch):
    video = _video(tmp_path)
    monkeypatch.setenv("WHISPER_MODEL", "large-v3-turbo")
    sc.get_or_transcribe(video, transcriber=Counter(ENGLISH))
    monkeypatch.setenv("WHISPER_MODEL", "large-v3")
    sc.record_use(video, "clips", job_id="j1", ranges=[[1, 2]], count=1)
    st = sc.status(video)
    assert st["transcribed"] is True
    assert st["transcript"]["reusable_now"] is False
    assert "large-v3-turbo" in st["transcript"]["not_reusable_because"]
    ledger = json.load(open(os.path.splitext(video)[0] + ".openshorts.json", encoding="utf-8"))
    assert ledger["transcript"]["settings"]["model"] == "large-v3-turbo"
