"""Lecture mode: keep a transcript of the last minutes of a lecture.

    duxai.py listen     runs listen() below (the widget starts it while
                        lecture mode is on, and stops it again)

How it works:
  * Audio: the system sound (what your PC plays, e.g. a recorded lecture) or
    the microphone (a lecture in the room). Linux: `parec` (PipeWire/Pulse),
    Windows: the `soundcard` package (WASAPI loopback).
  * Every ~20 s the audio so far is turned into text with faster-whisper,
    on this PC. The audio itself is never saved; only the text of the last
    KEEP_MINUTES minutes is kept, in <data>/lecture/, and that folder is
    emptied when lecture mode stops.
  * When you ask about the lecture, the asking process (recent_text) asks the
    listener for the bit that hasn't been transcribed yet (the "flush" file),
    waits for it and then reads the transcript.

Files in <data>/lecture/:
    status.json      heartbeat, rewritten every second: {"pid", "updated", "source", "ready"}
    transcript.json  [{"start": unix time, "end": unix time, "text": "..."}, ...]
    flush            exists while a question waits for the latest audio

Needs numpy + faster-whisper (and soundcard on Windows). The rest of Argos
works without them.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

RATE = 16000             # samples per second (what Whisper wants)
CHUNK_SECONDS = 20       # transcribe about this much audio at a time...
MIN_CUT_SECONDS = 12     # ...cut at the quietest moment after this many seconds
KEEP_MINUTES = 15        # transcript kept (the longest you can ask about is 10)
SILENCE_RMS = 0.0015     # quieter chunks are skipped (no work, no "Thank you." hallucinations)
STALE_SECONDS = 10       # heartbeat older than this: the listener is gone
FLUSH_WAIT = 60          # seconds a question waits for the latest audio

IS_WINDOWS = os.name == "nt"
FAKE = os.environ.get("DUXAI_LECTURE_FAKE")   # tests: fake audio + fake speech-to-text


class ListenError(Exception):
    """Something the user should see (shown as a message in the chat/toast)."""


def install_hint():
    if IS_WINDOWS:
        return "Lecture mode needs a one-time install: run  windows\\install.ps1 -Lecture  (about 300 MB)."
    return "Lecture mode needs a one-time install: run  ./install.sh --lecture  in the Argos folder (about 300 MB)."


# ---------------------------------------------------------------- files ----

def read_json(path, default):
    for _ in range(5):              # Windows: the listener may be replacing it right now
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            time.sleep(0.05)
    return default


def write_json(path, data):
    """Write atomically, so a reader never sees half a file."""
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for _ in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:     # Windows: a reader has it open for a moment
            time.sleep(0.05)


def clear(folder):
    """Forget everything that was heard."""
    shutil.rmtree(folder, ignore_errors=True)


def status(folder):
    """The listener's heartbeat, or None if it isn't running."""
    st = read_json(Path(folder) / "status.json", None)
    if not st or time.time() - st.get("updated", 0) > STALE_SECONDS:
        return None
    return st


# --------------------------------------------------------------- asking ----

def recent_text(folder, seconds, wait=FLUSH_WAIT):
    """Text of the last `seconds` of the lecture, including the latest words.

    Raises ListenError if lecture mode isn't on (or the listener is stuck)."""
    folder = Path(folder)
    st = status(folder)
    if st is None:
        raise ListenError("Lecture mode is off. Turn it on first (gear menu, or the lecture shortcut), "
                          "then ask again once the lecturer has said something.")
    asked = time.time()
    flush = folder / "flush"
    flush.write_text(str(asked), encoding="utf-8")
    deadline = asked + wait
    while flush.exists() and time.time() < deadline:
        if status(folder) is None:
            raise ListenError("Lecture mode stopped while transcribing.")
        time.sleep(0.15)
    if flush.exists():
        flush.unlink(missing_ok=True)
        if not (status(folder) or {}).get("ready"):
            raise ListenError("The speech model is still loading (the first time it is downloaded). Try again in a minute.")
        # Still slow: use what's there rather than nothing.
    entries = read_json(folder / "transcript.json", [])
    since = asked - seconds
    return " ".join(e["text"] for e in entries if e["end"] > since).strip()


# ---------------------------------------------------------------- audio ----

def fake_audio(stop):
    """Tests: 0.2 s blocks of quiet noise, in real time."""
    import numpy as np
    rng = np.random.default_rng(1)
    while not stop.is_set():
        time.sleep(0.2)
        yield (rng.standard_normal(RATE // 5) * 0.05).astype(np.float32)


def linux_audio(source, stop):
    """System sound (monitor of the default output) or the default microphone, via parec."""
    import numpy as np
    if not shutil.which("parec"):
        raise ListenError("Lecture mode needs `parec`: sudo dnf install pulseaudio-utils")
    device = "@DEFAULT_MONITOR@" if source == "system" else "@DEFAULT_SOURCE@"
    proc = subprocess.Popen(["parec", f"--device={device}", "--format=s16le", f"--rate={RATE}",
                             "--channels=1", "--raw", "--latency-msec=200"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while not stop.is_set():
            data = proc.stdout.read(RATE // 5 * 2)     # 0.2 s of 16-bit samples
            if not data:
                err = proc.stderr.read().decode("utf-8", "replace").strip()
                raise ListenError("Could not record audio" + (f": {err}" if err else "."))
            yield np.frombuffer(data[: len(data) // 2 * 2], np.int16).astype(np.float32) / 32768
    finally:
        proc.kill()


def windows_audio(source, stop):
    """System sound (WASAPI loopback of the default speakers) or the default microphone."""
    import numpy as np
    try:
        import soundcard as sc
    except ImportError:
        raise ListenError(install_hint()) from None
    warnings.filterwarnings("ignore", module="soundcard")   # "data discontinuity" now and then
    try:
        if source == "system":
            device = sc.get_microphone(id=str(sc.default_speaker().name), include_loopback=True)
        else:
            device = sc.default_microphone()
    except Exception as exc:  # noqa: BLE001 - no speakers/microphone
        raise ListenError(f"No {'speakers' if source == 'system' else 'microphone'} found ({exc}).") from None
    # Windows converts to 16 kHz itself (and sends silence as zeros).
    with device.recorder(samplerate=RATE) as rec:
        while not stop.is_set():
            data = rec.record(numframes=RATE // 5)     # 0.2 s
            yield (data.mean(axis=1) if data.ndim > 1 else data).astype(np.float32)


# --------------------------------------------------------- speech -> text --

class Transcriber:
    """faster-whisper on the CPU (int8: small and fast enough for real time)."""

    def __init__(self, size, language):
        self.language = None if language in ("", "auto") else language
        if FAKE:
            self.model, self.count = None, 0
            return
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            raise ListenError(install_hint()) from None
        try:
            self.model = WhisperModel(size, device="cpu", compute_type="int8")
        except Exception as exc:  # noqa: BLE001 - mostly: no internet for the first download
            raise ListenError(f"Could not load the speech model '{size}': {exc}") from None

    def __call__(self, audio, prompt=""):
        """[(start_s, end_s, text), ...] for one chunk of audio."""
        if self.model is None:              # fake: one "sentence" per chunk
            self.count += 1
            return [(0.0, len(audio) / RATE, f"Sentence {self.count}.")]
        segments, _info = self.model.transcribe(
            audio, language=self.language, beam_size=1, vad_filter=True,
            initial_prompt=prompt or None, condition_on_previous_text=False)
        return [(s.start, s.end, s.text.strip()) for s in segments
                if s.text.strip() and s.no_speech_prob < 0.6]


def quietest_cut(audio, start, window=RATE * 3 // 10):
    """Index of the quietest 0.3 s after `start` samples (cutting there is
    least likely to split a word)."""
    import numpy as np
    part = audio[start:]
    if len(part) < window * 2:
        return len(audio)
    frames = len(part) // window
    energy = (part[: frames * window].reshape(frames, window) ** 2).mean(axis=1)
    return start + int(np.argmin(energy)) * window + window // 2


class Buffer:
    """Audio waiting to be transcribed, with the wall-clock time of every block
    (so gaps, e.g. no sound at all for a while, don't shift the times)."""

    def __init__(self):
        self.blocks = []        # [(unix time of first sample, samples)]
        self.lock = threading.Lock()

    def add(self, samples):
        with self.lock:
            self.blocks.append((time.time() - len(samples) / RATE, samples))

    def seconds(self):
        with self.lock:
            return sum(len(b) for _, b in self.blocks) / RATE

    def take(self):
        """Remove and return everything: (audio, times), where times is
        [(sample offset, unix time)] to turn offsets into times (see at_time)."""
        import numpy as np
        with self.lock:
            blocks, self.blocks = self.blocks, []
        if not blocks:
            return np.zeros(0, np.float32), []
        times, offset = [], 0
        for t, b in blocks:
            times.append((offset, t))
            offset += len(b)
        return np.concatenate([b for _, b in blocks]), times

    def put_back(self, start_time, samples):
        """Return the part after a cut, in front of what arrived meanwhile."""
        with self.lock:
            self.blocks.insert(0, (start_time, samples))


def at_time(times, sample):
    """Unix time of sample number `sample` in a chunk (see Buffer.take)."""
    best = times[0]
    for offset, t in times:
        if offset <= sample:
            best = (offset, t)
    return best[1] + (sample - best[0]) / RATE


# ------------------------------------------------------------- listener ----

def listen(folder, source="system", model="small", language="auto", emit=None):
    """Record + transcribe until stopped (SIGTERM, or {"stop": true} on stdin)."""
    import numpy as np
    emit = emit or (lambda **o: print(json.dumps(o), flush=True))
    folder = Path(folder)
    clear(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    state = {"ready": False, "error": None}
    buffer = Buffer()
    entries = []

    def on_signal(_sig, _frame):
        stop.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def read_stdin():   # Windows has no SIGTERM: the app writes {"stop": true}
        for line in sys.stdin:
            if '"stop"' in line:
                stop.set()
                return

    def heartbeat():
        while not stop.is_set():
            write_json(folder / "status.json", {"pid": os.getpid(), "updated": time.time(),
                                                "source": source, "ready": state["ready"]})
            stop.wait(1)

    def transcribe_loop():
        try:
            emit(type="loading", model=model)
            whisper = Transcriber(model, language)
            state["ready"] = True
            emit(type="ready", source=source)
            prompt = ""
            while not stop.is_set():
                stop.wait(0.3)
                flush = folder / "flush"
                flush_time = flush.stat().st_mtime if flush.exists() else None
                if flush_time is None and buffer.seconds() < CHUNK_SECONDS:
                    continue
                audio, times = buffer.take()
                if flush_time is None:      # a full chunk: cut where it's quiet, keep the rest
                    cut = quietest_cut(audio, MIN_CUT_SECONDS * RATE)
                    if cut < len(audio):
                        buffer.put_back(at_time(times, cut), audio[cut:])
                        audio = audio[:cut]
                # (else a question is waiting: everything, now)
                if len(audio) and float(np.sqrt((audio ** 2).mean())) >= SILENCE_RMS:
                    for start, end, text in whisper(audio, prompt):
                        entries.append({"start": round(at_time(times, int(start * RATE)), 2),
                                        "end": round(at_time(times, min(int(end * RATE), len(audio))), 2),
                                        "text": text})
                        prompt = " ".join((prompt + " " + text).split()[-40:])
                    keep_after = time.time() - KEEP_MINUTES * 60
                    entries[:] = [e for e in entries if e["end"] > keep_after]
                    write_json(folder / "transcript.json", entries)
                # Answer the question (unless a newer one came in meanwhile).
                if flush_time is not None and flush.exists() and flush.stat().st_mtime <= flush_time:
                    flush.unlink(missing_ok=True)
        except ListenError as exc:
            state["error"] = str(exc)
            stop.set()
        except Exception as exc:  # noqa: BLE001 - shown to the user instead of a silent death
            state["error"] = f"Lecture mode stopped: {exc}"
            stop.set()

    threading.Thread(target=read_stdin, daemon=True).start()
    threading.Thread(target=heartbeat, daemon=True).start()
    worker = threading.Thread(target=transcribe_loop, daemon=True)
    worker.start()

    # Recording happens here, in the main thread (Windows' audio API wants that).
    try:
        audio = fake_audio(stop) if FAKE else windows_audio(source, stop) if IS_WINDOWS else linux_audio(source, stop)
        for block in audio:
            buffer.add(block)
            if stop.is_set():
                break
    except ListenError as exc:
        state["error"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        state["error"] = f"Could not record audio: {exc}"
    stop.set()
    worker.join(timeout=5)
    clear(folder)          # nothing that was heard stays on disk
    if state["error"]:
        emit(type="error", message=state["error"])
        return 1
    emit(type="stopped")
    return 0
