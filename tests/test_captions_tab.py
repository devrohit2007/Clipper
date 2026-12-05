"""Captions for any video: the video keeps its own size, Whisper words become plain bottom subtitles."""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules import captions, pipeline, transcription, webapp  # noqa: E402
from modules.utilities import Config, probe  # noqa: E402
from test_server import HAVE_FFMPEG, Client, env, wait_for  # noqa: E402,F401

needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")
WORDS = "Hello and welcome to this short test of the caption maker today".split()


def fake_transcript(duration=4.0):
    step = duration / len(WORDS)
    words = [{"word": w, "start": i * step, "end": i * step + step * 0.9} for i, w in enumerate(WORDS)]
    return {"language": "en", "duration": duration, "engine": "fake-whisper", "word_level": True,
            "segments": [{"start": 0.0, "end": duration, "text": " ".join(WORDS), "words": words}]}


def make_video(path, size="320x240", codec="libx264", audio=True, extra=()):
    cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=0x3070c0:s={size}:r=15:d=4"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=300:duration=4"]
    cmd += [*extra, "-c:v", codec, "-pix_fmt", "yuv420p", *(["-c:a", "aac"] if audio else []), "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return str(path)


def luma_bottom(path, t):
    """Average brightness of the bottom strip of the frame at time t."""
    p = probe(path)
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
                          "-vf", f"crop={p['width']}:{p['height'] // 5}:0:{p['height'] * 4 // 5},scale=1:1,format=gray",
                          "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return out[0]


def make_ctx(tmp_path, src, **cfg_kw):
    cfg = Config(output_dir=str(tmp_path / "out"), **cfg_kw)
    return pipeline.Ctx(url=src, cfg=cfg, state=MemState(), tag="j1_")


class MemState:
    def __init__(self):
        self.data = {}

    def set(self, **kw):
        self.data.update(kw)


# ---------------------------------------------------------------- subtitle file
def test_subtitle_size_follows_the_frame():
    land, port = captions.subtitle_metrics(1920, 1080), captions.subtitle_metrics(1080, 1920)
    assert 40 <= land["size"] <= 60 and land["line_chars"] > port["line_chars"]
    assert captions.subtitle_metrics(320, 240)["size"] >= 18


def test_subtitle_ass_is_plain_bottom_text_in_the_video_size():
    words = [{"w": w, "s": i * 0.4, "e": i * 0.4 + 0.35} for i, w in enumerate(WORDS)]
    box = captions.generate_subtitle_ass(words, 1280, 720, "box")
    assert "PlayResX: 1280" in box and "PlayResY: 720" in box
    style = next(l for l in box.splitlines() if l.startswith("Style: Sub,"))
    f = style.split(",")
    assert f[15] == "3" and f[18] == "2"                      # opaque box, bottom centre
    assert "\\k" not in box and "\\fad" not in box              # no karaoke, no animation
    outline = captions.generate_subtitle_ass(words, 1280, 720, "outline")
    assert next(l for l in outline.splitlines() if l.startswith("Style: Sub,")).split(",")[15] == "1"
    hindi = captions.generate_subtitle_ass([{"w": "नमस्ते", "s": 0, "e": 1}], 1280, 720)
    assert "Dialogue: 0,0:00:00.00,0:00:01.35,SubHi" in hindi


# ---------------------------------------------------------------- the render
@needs_ffmpeg
@pytest.mark.parametrize("size", ["320x240", "240x320"])
def test_video_keeps_its_size_and_gets_captions(tmp_path, monkeypatch, size):
    src = make_video(tmp_path / "in.mp4", size)
    monkeypatch.setattr(transcription, "transcribe", lambda *a, **k: fake_transcript())
    ctx = make_ctx(tmp_path, src)
    res = pipeline.caption_video(ctx, "box")
    a, b = probe(src), probe(res["file"])
    assert (b["width"], b["height"]) == (a["width"], a["height"]) and b["has_audio"]
    assert abs(b["duration"] - a["duration"]) < 0.3
    assert luma_bottom(res["file"], 1.5) < luma_bottom(src, 1.5) - 15           # a dark bar sits under the text
    assert ctx.state.data["captioned"]["file"] == res["file"]
    srt = open(res["srt"], encoding="utf-8").read()
    assert "Hello" in srt and "-->" in srt
    assert not any(n.startswith(".") for n in os.listdir(os.path.dirname(res["file"])))    # work folder removed


@needs_ffmpeg
def test_odd_sized_video_is_handled(tmp_path, monkeypatch):
    src = make_video(tmp_path / "odd.mp4", "321x241", codec="mpeg4")
    monkeypatch.setattr(transcription, "transcribe", lambda *a, **k: fake_transcript())
    res = pipeline.caption_video(make_ctx(tmp_path, src), "outline")
    b = probe(res["file"])
    assert (b["width"], b["height"]) == (320, 240)


@needs_ffmpeg
def test_video_without_sound_or_speech_is_explained(tmp_path, monkeypatch):
    mute = make_video(tmp_path / "mute.mp4", audio=False)
    with pytest.raises(Exception, match="no sound"):
        pipeline.caption_video(make_ctx(tmp_path, mute))
    src = make_video(tmp_path / "talk.mp4")
    monkeypatch.setattr(transcription, "transcribe",
                        lambda *a, **k: {"language": "en", "duration": 4, "engine": "x", "word_level": True,
                                         "segments": [{"start": 0, "end": 1, "text": "", "words": []}]})
    with pytest.raises(Exception, match="No speech"):
        pipeline.caption_video(make_ctx(tmp_path, src))


@needs_ffmpeg
def test_a_retry_reuses_the_transcript(tmp_path, monkeypatch):
    src = make_video(tmp_path / "in.mp4")
    calls = []
    monkeypatch.setattr(transcription, "transcribe", lambda *a, **k: calls.append(1) or fake_transcript())
    real_run = pipeline.video_editor.run

    def flaky(cmd, **k):
        if cmd[0] == "ffmpeg" and "-vf" in cmd and not calls[1:]:
            calls.append(2)
            raise pipeline.ClipperError("boom")
        return real_run(cmd, **k)
    monkeypatch.setattr(pipeline.video_editor, "run", flaky)
    with pytest.raises(pipeline.ClipperError):
        pipeline.caption_video(make_ctx(tmp_path, src))
    pipeline.caption_video(make_ctx(tmp_path, src))
    assert calls.count(1) == 1                                                  # Whisper ran only once


# ---------------------------------------------------------------- through the web app
def upload(c, path, name="clip.mp4"):
    s, r, b = c.call("POST", f"/api/videos?name={name}", raw=open(path, "rb").read())
    assert s == 201, b
    return name


@needs_ffmpeg
def test_caption_job_runs_lists_downloads_and_deletes(env, monkeypatch):
    app, c, tmp = env
    monkeypatch.setattr(transcription, "transcribe", lambda *a, **k: fake_transcript())
    name = upload(c, make_video(tmp / "src.mp4", "256x144"))
    assert c.j("POST", "/api/captions", {"file": name, "look": "neon"})[0] == 400
    assert c.j("POST", "/api/captions", {"file": name, "language": "klingon"})[0] == 400
    assert c.j("POST", "/api/captions", {"file": "missing.mp4"})[0] == 404
    s, r = c.j("POST", "/api/captions", {"file": name, "look": "box", "language": "auto"})
    assert s == 201
    jid = r["id"]
    wait_for(lambda: c.j("GET", f"/api/jobs/{jid}")[1]["status"] in ("done", "failed"), timeout=120)
    job = [j for j in c.j("GET", "/api/jobs")[1]["jobs"] if j["id"] == jid][0]
    assert job["status"] == "done" and job["tool"] == "captions", job
    assert (job["captions"]["width"], job["captions"]["height"]) == (256, 144) and job["captions"]["look"] == "box"
    s, resp, body = c.call("GET", f"/media/captions/{jid}/video")
    assert s == 200 and resp.getheader("Content-Disposition") is None and len(body) > 1000
    s, resp, body = c.call("GET", f"/media/captions/{jid}/video?dl=1")
    assert "attachment" in resp.getheader("Content-Disposition") and "captioned.mp4" in resp.getheader("Content-Disposition")
    s, resp, body = c.call("GET", f"/media/captions/{jid}/srt?dl=1")
    assert s == 200 and b"-->" in body
    assert c.call("GET", "/media/captions/999/video")[0] == 404
    out = os.path.join(str(tmp / "out"), "captioned")
    assert any(f.endswith("-captioned.mp4") for f in os.listdir(out))
    assert c.j("DELETE", f"/api/jobs/{jid}")[0] == 200
    assert not [f for f in os.listdir(out) if f.endswith((".mp4", ".srt"))]
    assert os.path.exists(str(tmp / "data" / "videos" / name))                  # the video you uploaded stays


@needs_ffmpeg
def test_failed_caption_job_can_be_retried(env, monkeypatch):
    app, c, tmp = env
    name = upload(c, make_video(tmp / "src.mp4", "256x144"))
    boom = {"on": True}

    def tr(*a, **k):
        if boom["on"]:
            raise transcription.TranscriptionError("no key")
        return fake_transcript()
    monkeypatch.setattr(transcription, "transcribe", tr)
    jid = c.j("POST", "/api/captions", {"file": name})[1]["id"]
    wait_for(lambda: c.j("GET", f"/api/jobs/{jid}")[1]["status"] == "failed", timeout=60)
    assert "no key" in c.j("GET", f"/api/jobs/{jid}")[1]["error"]
    boom["on"] = False
    assert c.j("POST", f"/api/jobs/{jid}/retry", {})[0] == 200
    wait_for(lambda: c.j("GET", f"/api/jobs/{jid}")[1]["status"] == "done", timeout=120)
