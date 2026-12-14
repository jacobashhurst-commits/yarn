"""Orchestration: recording -> transcript -> index.

Two entry points that matter.

`finalize` runs the moment recording stops. It splits the aggregate-device
capture into the two channels, writes the manifest into the inbox last, and
returns. It never transcribes, because Jacob has just walked out of a meeting
and the only job here is getting the audio safe.

`process` runs in the watcher. It is the slow half: transcribe, diarize the
multi-person channels, merge, detect names, write the transcript, index it,
archive the audio.

Diarization sits between transcription and merging because the merge groups
turns by voice, so the speaker has to be attached to each segment before turns
are formed.

`ingest` is split out from `process` so notes arriving late, or an embedding
model change, only cost a reindex rather than a re-transcription.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from datetime import datetime
from pathlib import Path

from . import audio, jobs, metrics, records, resources
from .chunking import chunk_turns, context_header
from .config import Config
from .languages import resolve_spoken, uses_english_names
from .diarize import (
    Diarizer,
    DiarizationUnavailable,
    absorb_short_voices,
    settle_brief_voices,
    assign_speakers,
)
from .merge import merge_segments, split_long_turns
from .models import MIC, ROOM, SYS, Segment, SpeakerSpan
from .names import (
    attendee_suggestion,
    detect_names,
    infer_speaker_names,
    speaker_guess_map,
)
from .quips import apply_guesses, profile_speakers
from .records import Manifest, Transcript
from .store import MeetingStore
from .summarize import (
    DEFERRED_SUMMARY,
    Summarizer,
    SummaryUnavailable,
    deferred_summary_reason,
    should_attempt_summary,
)
from .transcribe import Transcriber

log = logging.getLogger(__name__)

# A killed Whisper run loses at most one slice. Fifteen minutes is long enough
# that a word cut on the boundary is rare, and short enough that closing the
# laptop during a three-hour meeting does not mean starting the transcript over.
WHISPER_CHUNK_S = 15 * 60


def _about(cfg: Config, meeting_id: str) -> str:
    """Whatever Jacob typed when the recording stopped, if anything yet."""
    notes = records.read_notes(cfg.notes_json(meeting_id))
    text = str(notes.get("notes") or "").strip()
    if text:
        return " ".join(text.splitlines()[0].split())[:56]
    job = jobs.load(cfg, meeting_id)
    title = str(getattr(job, "title", "") or "").strip()
    if title and title.lower() != "meeting":
        return title[:56]
    return ""


def _processing_status(
    cfg: Config,
    meeting_id: str,
    phase: str,
    percent: int,
    detail: str = "",
    *,
    audio_position_s: float | None = None,
    audio_duration_s: float | None = None,
    indeterminate: bool = False,
    steal: bool = True,
) -> None:
    """Publish a tiny atomic status file for the SwiftBar menu.

    `percent` is stage-local and only meaningful when we have a real signal.
    Indeterminate stages still send 0 rather than inventing 65 or 82.
    Pass steal=False for short side work (summaries) so a longer stage keeps
    the menu bar.
    """
    from . import queue as queue_mod

    if not steal and _status_owned_by_other(cfg, meeting_id):
        return

    batch = queue_mod.begin_work(cfg, meeting_id)
    now = int(datetime.now().timestamp())
    previous = records.read_notes(cfg.processing_status)
    phase_started = now
    if previous.get("meeting_id") == meeting_id and previous.get("phase") == phase:
        phase_started = int(previous.get("phase_started_epoch") or now)
    job = jobs.load(cfg, meeting_id)
    meeting_s = float(audio_duration_s or (job.duration_s if job else 0.0) or 0.0)
    percent = min(max(int(percent), 0), 100)
    elapsed = max(0, now - phase_started)
    expected_s, learned = _expected_phase(cfg, phase, meeting_s)
    after_s = _expected_after(cfg, job, phase, meeting_s)
    eta, estimated = _phase_estimate(
        expected_s, after_s, learned, elapsed, percent, indeterminate
    )
    payload = {
        "meeting_id": meeting_id,
        "phase": phase,
        "percent": percent,
        "detail": detail,
        "updated_epoch": now,
        "indeterminate": bool(indeterminate),
        "title": _about(cfg, meeting_id),
        "remaining": int(batch.get("remaining") or 0),
        "current": int(batch.get("current") or 0),
        "total": int(batch.get("total") or 0),
        "phase_started_epoch": phase_started,
        "elapsed": _fmt_span(elapsed),
        "eta": eta,
        "estimated_percent": estimated,
        # Long silent stages (voice separation) never rewrite this file, so
        # the menu works out elapsed / remaining itself from these two.
        "expected_s": int(expected_s),
        # What is still to come after this step, so the time shown is for
        # the meeting and does not jump back up when a step finishes.
        "after_s": int(after_s),
        # Seconds already spent on earlier steps. The bar is spent / (spent
        # + still to come), so voice separation is most of the wait instead
        # of a thin slice near the end.
        "before_s": int(_seconds_before(cfg, job, phase, meeting_s)),
        "estimate_learned": bool(learned),
        "stale_after_epoch": now + int(max(7200, expected_s * 2.5)),
        "recording_length": _fmt_span(meeting_s) if meeting_s else "",
        **_step_summary(job, phase),
    }
    if audio_position_s is not None:
        payload["audio_position_s"] = round(float(audio_position_s), 1)
    if audio_duration_s is not None:
        payload["audio_duration_s"] = round(float(audio_duration_s), 1)
    records.write_json_atomic(cfg.processing_status, payload)


_PHASE_STAGE = {
    "Transcribing": "transcribe",
    "Identifying speakers": "diarize",
    "Recognising known speakers": "recognise",
    "Cleaning transcript": "cleanup",
    "Indexing": "index",
    "Indexing for search": "index",
    "Writing summary": "summarize",
}

# Display order follows what actually runs: the summary is attempted after
# the meeting is already indexed.
_STEP_LABELS = (
    ("transcribe", "Transcribe"),
    ("diarize", "Separate voices"),
    ("recognise", "Match known voices"),
    ("index", "Search index"),
    ("cleanup", "Clean up"),
    ("summarize", "Summary"),
)


def _fmt_span(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _step_summary(job, phase: str) -> dict:
    """"Step 2 of 5" plus a one-line checklist, for the menu bar."""
    if job is None:
        return {"step": "", "steps": ""}
    active = _PHASE_STAGE.get(phase, job.current_stage)
    shown = [
        (name, label)
        for name, label in _STEP_LABELS
        if job.stages[name].status != jobs.SKIPPED or name == active
    ]
    parts: list[str] = []
    step = ""
    for position, (name, label) in enumerate(shown, start=1):
        stage = job.stages[name]
        if name == active and stage.status in (jobs.RUNNING, jobs.PENDING):
            parts.append(f"▶ {label}")
            step = f"Step {position} of {len(shown)}: {label}"
        elif stage.status == jobs.DONE:
            took = f" {_fmt_span(stage.duration_s)}" if stage.duration_s >= 1 else ""
            parts.append(f"✓ {label}{took}")
        elif stage.status == jobs.STAGE_FAILED:
            parts.append(f"✗ {label}")
        else:
            parts.append(f"○ {label}")
    return {"step": step, "steps": "  ".join(parts)}


# The order the steps actually run in. Tidy-up and the summary come after
# the transcript is saved and indexed.
_RUN_ORDER = ("transcribe", "diarize", "recognise", "index", "cleanup", "summarize")


def stage_seconds_left(
    expected_s: float, elapsed: float, percent: int, indeterminate: bool
) -> float:
    """Seconds left in the current step, or -1 when there is nothing to go on.

    A step with a real progress signal starts on the estimate from past
    meetings and moves to its own measured pace as it gets further in. Early
    progress is the least reliable number there is: the first few percent
    include loading the model, so trusting it alone gave "about 40m left"
    that fell to five within a minute.
    """
    by_history = expected_s - elapsed if expected_s > 0 else None
    by_progress = None
    if not indeterminate and 3 <= percent < 100 and elapsed >= 10:
        by_progress = elapsed * (100 - percent) / percent
    if by_progress is not None and by_history is not None:
        trust = percent / 100.0
        return max(0.0, trust * by_progress + (1 - trust) * max(0.0, by_history))
    if by_progress is not None:
        return by_progress
    if by_history is not None:
        return by_history
    return -1.0


def meeting_percent(
    before_s: float,
    expected_s: float,
    after_s: float,
    elapsed: float,
    percent: int,
    indeterminate: bool,
) -> int:
    """0–99 for the whole meeting, from time spent and time still to come.

    A fixed slice per step made voice separation, which is most of the wait,
    look nearly finished. The bar uses the same seconds as the time-left line.
    A step with no measured fraction stops at the end of its own estimate.
    Minutes past that are "taking longer", not progress through the steps
    that have not started.
    """
    before_s = max(0.0, float(before_s))
    expected_s = max(0.0, float(expected_s))
    after_s = max(0.0, float(after_s))
    elapsed = max(0.0, float(elapsed))
    if before_s <= 0 and expected_s <= 0 and after_s <= 0:
        return 0
    if indeterminate and expected_s > 0:
        elapsed = min(elapsed, expected_s)
    left = stage_seconds_left(expected_s, elapsed, int(percent), indeterminate)
    if left < 0:
        left = 0.0
    remain = max(0.0, left) + after_s
    spent = before_s + elapsed
    total = spent + remain
    if total <= 0:
        return 0
    value = int(round(spent * 100 / total))
    if remain > 0:
        value = min(value, 99)
    return max(0, min(100, value))


def _phase_estimate(
    expected_s: float,
    after_s: float,
    learned: bool,
    elapsed: int,
    percent: int,
    indeterminate: bool,
) -> tuple[str, int]:
    """("About 6m left", estimated percent) for the whole meeting."""
    left = stage_seconds_left(expected_s, elapsed, percent, indeterminate)
    if left < 0:
        if after_s <= 0:
            return "", 0
        left = 0.0
    if not indeterminate and percent >= 3:
        estimated = percent
    elif expected_s > 0:
        estimated = min(95, int(elapsed * 100 / expected_s))
    else:
        estimated = 0
    if left <= 0 and (indeterminate or percent < 3):
        # Past the estimate with no signal of its own. Later steps are still
        # known; hiding them made a long tidy-up look like it had stalled.
        if after_s >= 60:
            return f"Taking longer than usual, then about {_fmt_span(after_s)}", 95
        if after_s > 0:
            return "Taking longer than usual, then less than a minute", 95
        return "Taking longer than usual, still working", 95
    total = max(0.0, left) + max(0.0, after_s)
    text = "Less than a minute left" if total < 60 else f"About {_fmt_span(total)} left"
    if not learned:
        text += " (rough, Yarn is still learning this Mac)"
    return text, estimated


def _expected_phase(cfg: Config, phase: str, meeting_s: float) -> tuple[float, bool]:
    stage = _PHASE_STAGE.get(phase)
    if not stage or meeting_s <= 0:
        return 0.0, False
    return metrics.expected_wall_s(cfg, stage, meeting_s)


def _expected_phase_s(cfg: Config, phase: str, meeting_s: float) -> float:
    return _expected_phase(cfg, phase, meeting_s)[0]


def _will_run(cfg: Config, stage: str) -> bool:
    """Steps the time-left line should count. Recognising is seconds."""
    return {
        "transcribe": True,
        "diarize": cfg.diarize.enabled,
        "recognise": False,
        "index": True,
        "cleanup": cfg.cleanup.enabled and cfg.summary.enabled,
        "summarize": cfg.summary.enabled and cfg.summary.when == "after_meeting",
    }.get(stage, False)


def _seconds_before(cfg: Config, job, phase: str, meeting_s: float) -> float:
    """Seconds already spent before this step, measured when we have it."""
    current = _PHASE_STAGE.get(phase)
    if current not in _RUN_ORDER or job is None:
        return 0.0
    total = 0.0
    for stage in _RUN_ORDER:
        if stage == current:
            break
        done = job.stages[stage]
        if done.status == jobs.DONE and done.duration_s > 0:
            total += done.duration_s
        elif done.status in (jobs.SKIPPED, jobs.STAGE_FAILED):
            continue
        elif _will_run(cfg, stage) and meeting_s > 0:
            total += metrics.expected_wall_s(cfg, stage, meeting_s)[0]
    return total


def _expected_after(cfg: Config, job, phase: str, meeting_s: float) -> float:
    """Expected seconds for the steps still to run after this one."""
    current = _PHASE_STAGE.get(phase)
    if current not in _RUN_ORDER or meeting_s <= 0:
        return 0.0
    total = 0.0
    for stage in _RUN_ORDER[_RUN_ORDER.index(current) + 1 :]:
        if not _will_run(cfg, stage):
            continue
        if job is not None and job.stages[stage].status in (jobs.DONE, jobs.STAGE_FAILED):
            continue
        total += metrics.expected_wall_s(cfg, stage, meeting_s)[0]
    return total


# How often the status clock is rewritten, and how long a gap has to be
# before it counts as the laptop sleeping rather than a late tick.
_STATUS_PULSE_S = 20
_STATUS_SLEEP_GAP_S = 90


def touch_status_clock(data: dict, now: int, meeting_id: str, phase: str) -> bool:
    """Keep a long stage visible. False when the file has moved on.

    Speaker separation does not return to Python until the recording is
    done, so nothing inside that call can rewrite the status. The menu
    hides a file that has sat still for a few hours, which is what a
    closed laptop does to an otherwise healthy run. The hours asleep are
    not hours of work, so the step's start moves forward by the same gap.
    """
    if data.get("meeting_id") != meeting_id or data.get("phase") != phase:
        return False
    try:
        previous = int(data.get("updated_epoch") or 0)
    except (TypeError, ValueError):
        previous = 0
    gap = now - previous if previous else 0
    if gap > _STATUS_SLEEP_GAP_S:
        try:
            started = int(data.get("phase_started_epoch") or 0)
        except (TypeError, ValueError):
            started = 0
        if started > 0:
            data["phase_started_epoch"] = started + gap - _STATUS_PULSE_S
    data["updated_epoch"] = now
    try:
        expected = int(data.get("expected_s") or 0)
    except (TypeError, ValueError):
        expected = 0
    data["stale_after_epoch"] = now + max(7200, int(expected * 2.5))
    return True


def status_pulse(path: str, meeting_id: str, phase: str, parent_pid: int) -> None:
    """Rewrite the status clock until the stage ends or the watcher exits."""
    import os
    import time

    status = Path(path)
    while True:
        time.sleep(_STATUS_PULSE_S)
        if os.getppid() != parent_pid:
            return
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not touch_status_clock(data, int(time.time()), meeting_id, phase):
            return
        records.write_json_atomic(status, data)


def _start_status_pulse(cfg: Config, meeting_id: str, phase: str) -> subprocess.Popen:
    """A child process, because the diarizer holds the GIL for the whole file."""
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from meeting_archive.pipeline import status_pulse; "
            "status_pulse(sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]))",
            str(cfg.processing_status),
            meeting_id,
            phase,
            str(os.getpid()),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stop_status_pulse(pulse: subprocess.Popen | None) -> None:
    if pulse is None or pulse.poll() is not None:
        return
    pulse.terminate()
    try:
        pulse.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pulse.kill()


def _clear_processing_status(cfg: Config, meeting_id: str) -> None:
    from . import queue as queue_mod

    try:
        current = records.read_notes(cfg.processing_status)
        if current.get("meeting_id") == meeting_id:
            cfg.processing_status.unlink(missing_ok=True)
            queue_mod.end_work(cfg, meeting_id)
    except OSError:
        pass


def _status_owned_by_other(cfg: Config, meeting_id: str) -> bool:
    """True when another meeting still owns the menu-bar status file.

    Summaries and one-shot `ma process` runs must not wipe the in-flight
    diarize status of a longer job - that is what made the bar go idle while
    voice separation was still running after the lid opened.
    """
    current = records.read_notes(cfg.processing_status)
    owner = str(current.get("meeting_id") or "")
    if not owner or owner == meeting_id:
        return False
    try:
        stale_after = int(current.get("stale_after_epoch") or 0)
    except (TypeError, ValueError):
        stale_after = 0
    if stale_after and int(datetime.now().timestamp()) >= stale_after:
        return False
    return True


# ---------------------------------------------------------------------------
# stop-of-recording
# ---------------------------------------------------------------------------

def active_capture(cfg: Config) -> Path | None:
    """The raw file the current recording is writing to, if one is running."""
    try:
        lines = (cfg.root / ".recording").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return Path(lines[2]) if len(lines) > 2 and lines[2] else None


def stranded_captures(cfg: Config) -> list[Path]:
    """Raw captures in in-progress that no longer belong to a recording.

    finalize deliberately leaves a capture it refuses exactly where it is, so a
    rejected meeting stays recoverable instead of being deleted. The cost is
    that nothing then points at it, so it has to be reported -- two meetings
    once sat here for an hour with no sign of them anywhere.
    """
    active = active_capture(cfg)
    if not cfg.in_progress_dir.exists():
        return []
    return sorted(p for p in cfg.in_progress_dir.glob("*__raw.wav") if p != active)


# A failed `rec start` can leave a few seconds of audio behind: the capture
# process outlived the menu's "exited before started" error. Those stubs are
# not unpublished meetings. Real refused captures (silence, clock slip) are
# usually much longer.
ABORTED_START_MAX_S = 15.0


def aborted_start_captures(cfg: Config) -> list[Path]:
    """Short leftover wavs from a Start that the menu already treated as failed."""
    aborted: list[Path] = []
    for path in stranded_captures(cfg):
        try:
            info = audio.probe(path)
        except (OSError, audio.AudioError, ValueError, KeyError):
            continue
        if float(info.get("duration") or 0.0) <= ABORTED_START_MAX_S:
            aborted.append(path)
    return aborted


def discard_aborted_starts(cfg: Config) -> list[str]:
    removed: list[str] = []
    for path in aborted_start_captures(cfg):
        path.unlink(missing_ok=True)
        removed.append(path.name)
        log.info("discarded aborted start %s", path.name)
    return removed


def _channels_in_file(wanted: list[int], channel_count: int) -> list[int]:
    return [channel for channel in wanted if 0 <= channel < channel_count]


def _call_mic_channels(cfg: Config, channel_count: int) -> list[int]:
    """Channels of the microphone file for a video call.

    The saved layout indexes the aggregate device. A headset microphone is
    one channel, and applying that layout would look for a channel that is
    not there.
    """
    present = _channels_in_file(cfg.audio.mic_channels, channel_count)
    if present:
        return present
    if channel_count > 0:
        return list(range(channel_count))
    return [0]


def _call_sys_fallback(cfg: Config, channel_count: int) -> list[int]:
    """Aggregate channels that are the far side, and not the microphone.

    When the microphone file is only the headset, there is no second channel
    to fall back on. Returning nothing stops the wearer's voice being copied
    into the "everyone else" channel.
    """
    mic = set(_call_mic_channels(cfg, channel_count))
    return [
        channel
        for channel in cfg.audio.sys_channels
        if 0 <= channel < channel_count and channel not in mic
    ]


def _take_call_audio(call_path: Path, sys_path: Path, sample_rate: int) -> bool:
    """Copy a headphone recording of system audio into the sys channel.

    The file is written by the video-call recorder while the headphones stay
    on. Missing, unreadable, or digital silence means the aggregate device is
    the fallback, which only hears a call that was routed into BlackHole.
    """
    if not call_path.is_file():
        return False
    try:
        silent = audio.is_silent(call_path)
        info = audio.probe(call_path)
    except audio.AudioError:
        log.info(
            "call recording %s could not be read; using the aggregate device",
            call_path.name,
        )
        return False
    if silent or float(info["duration"]) < 0.2 or int(info["channels"]) < 1:
        log.info(
            "call recording %s has no system audio; using the aggregate device",
            call_path.name,
        )
        return False
    audio.extract_mono(
        call_path,
        sys_path,
        list(range(int(info["channels"]))),
        sample_rate,
    )
    return True


def finalize(
    cfg: Config,
    raw_path: Path,
    started_at: str = "",
    mode: str = "call",
    expected_duration_s: float = 0.0,
) -> Manifest:
    """Split a raw capture into channels and publish it to the inbox.

    mode="call"  two channels: Jacob on the mic, everyone else on system audio.
    mode="room"  one channel from the microphone, carrying several people none
                 of whom can be told apart. Labelled "Unknown" rather than
                 "Jacob", because attributing the whole room to Jacob would be
                 wrong in a way nobody would ever notice afterwards.
    """
    if mode not in ("call", "room"):
        raise ValueError(f"unknown recording mode {mode!r}; expected call or room")
    cfg.ensure_dirs()
    raw_path = Path(raw_path)
    if not raw_path.exists():
        raise FileNotFoundError(raw_path)

    meeting_id = raw_path.name.split("__")[0]
    info = audio.probe(raw_path)

    # A capture of literal zeros is never a quiet meeting; it means the audio
    # never arrived. Refusing here leaves the raw file where it is and tells
    # Jacob now, instead of publishing a meeting whose transcript would come
    # back empty an hour later with nothing to explain why.
    if audio.is_silent(raw_path):
        raise audio.AudioError(
            f"{raw_path.name} contains no audio at all (digital silence for "
            f"{info['duration']:.0f}s). The recording was not saved.\n"
            f"macOS gives an app that lacks microphone access silence rather "
            f"than an error, so check System Settings > Privacy & Security > "
            f"Microphone and enable Yarn, or the terminal if you started "
            f"the recording from there."
        )

    # File duration must track elapsed wall time. A live 48 -> 16 kHz
    # conversion once wrote only 52 seconds of samples during a 193-second
    # meeting, making both playback and speech roughly 3.7x too fast. A valid
    # recording can differ by a fraction of a second while ffmpeg starts and
    # stops, but never by minutes.
    if expected_duration_s > 0:
        difference = abs(info["duration"] - expected_duration_s)
        tolerance = max(2.0, expected_duration_s * 0.05)
        if difference > tolerance:
            raise audio.AudioError(
                f"{raw_path.name} has {info['duration']:.1f}s of audio but the "
                f"recording ran for {expected_duration_s:.1f}s. The capture "
                f"clock lost {difference:.1f}s, so publishing it would create "
                f"a sped-up, incomplete transcript. The raw file was kept at "
                f"{raw_path} for recovery."
            )

    channels: dict[str, str] = {}
    if mode == "room":
        # System audio is ignored entirely: in a meeting room there is nothing
        # playing through the laptop, and a silent channel would only give
        # Whisper somewhere to hallucinate.
        room_path = cfg.inbox_dir / f"{meeting_id}__room.wav"
        audio.extract_mono(raw_path, room_path, cfg.audio.mic_channels, cfg.audio.sample_rate)
        channels[ROOM] = room_path.name
    else:
        mic_path = cfg.inbox_dir / f"{meeting_id}__mic.wav"
        sys_path = cfg.inbox_dir / f"{meeting_id}__sys.wav"
        channel_count = int(info["channels"])
        audio.extract_mono(
            raw_path,
            mic_path,
            _call_mic_channels(cfg, channel_count),
            cfg.audio.sample_rate,
        )
        # The far side is the audio sent to the headphones, recorded beside
        # the microphone. An aggregate device that still contains BlackHole
        # is only a fallback, and only when it has channels that are not the
        # microphone. Otherwise a silent tap must stay silent: copying the
        # headset microphone into sys would name the wearer as everybody else.
        call_path = raw_path.with_name(f"{meeting_id}__call.wav")
        if not _take_call_audio(call_path, sys_path, cfg.audio.sample_rate):
            fallback = _call_sys_fallback(cfg, channel_count)
            if fallback:
                audio.extract_mono(raw_path, sys_path, fallback, cfg.audio.sample_rate)
            else:
                audio.write_silence(sys_path, float(info["duration"]), cfg.audio.sample_rate)
            call_path.unlink(missing_ok=True)
        else:
            call_path.unlink(missing_ok=True)
        if audio.is_silent(sys_path):
            log.warning(
                "CALL_AUDIO_SILENT %s: the other side of the video call was "
                "silent. Yarn records that from the audio going to the "
                "headphones. Click + under Privacy & Security, "
                "Screen & System Audio Recording, and choose Yarn from the "
                "Applications folder in your home folder. On Ventura and "
                "Sonoma the row is called Screen Recording.",
                meeting_id,
            )
        channels[MIC] = mic_path.name
        channels[SYS] = sys_path.name

    # Keep the raw multi-channel capture next to the split channels until the
    # meeting is processed. It is the only copy of the unmixed audio, and if
    # the channel mapping in config turns out to be wrong, it is what makes
    # that recoverable rather than lost.
    raw_kept = cfg.inbox_dir / raw_path.name
    shutil.move(str(raw_path), str(raw_kept))

    manifest = Manifest(
        meeting_id=meeting_id,
        channels=channels,
        started_at=started_at,
        ended_at=datetime.now().isoformat(timespec="seconds"),
        duration_s=info["duration"],
        raw_file=raw_kept.name,
        source="native",
        language=(cfg.whisper.language or "en"),
    )
    # Written last: the watcher triggers on manifests only, so nothing can be
    # picked up before both channels are fully on disk.
    manifest.write(cfg.inbox_dir / f"{meeting_id}.json")
    jobs.enqueue(cfg, meeting_id, source="native", duration_s=info["duration"])
    from . import queue as queue_mod

    queue_mod.refresh(cfg)
    log.info(
        "finalized meeting=%s mode=%s duration=%.1fs", meeting_id, mode, info["duration"]
    )
    return manifest


# ---------------------------------------------------------------------------
# indexing
# ---------------------------------------------------------------------------

def _channel_wavs(cfg: Config, meeting_id: str, turns) -> dict[str, Path]:
    """Recordings still on disk for these turns. Empty once audio is pruned."""
    from .speakers import find_channel_audio

    wavs: dict[str, Path] = {}
    for channel in {turn.channel for turn in turns}:
        found = find_channel_audio(cfg, meeting_id, channel)
        if found is not None:
            wavs[channel] = found
    return wavs


def ingest(cfg: Config, meeting_id: str, store: MeetingStore) -> int:
    """(Re)index a meeting from its stored transcript and notes."""
    transcript_path = cfg.transcript_json(meeting_id)
    if not transcript_path.exists():
        raise FileNotFoundError(
            f"no transcript for {meeting_id} at {transcript_path}"
        )

    transcript = Transcript.read(transcript_path)
    from .glossary import apply_glossary_to_transcript
    from .quips import apply_spoken_durations

    if apply_glossary_to_transcript(transcript, cfg.glossary.replacements):
        transcript.write(transcript_path)
    # Who spoke was using Whisper's padded span. Measure the recording while
    # it is still on disk, so a later reindex shows how long each person spoke.
    apply_spoken_durations(transcript, _channel_wavs(cfg, meeting_id, transcript.turns))
    notes = records.read_notes(cfg.notes_json(meeting_id))
    previous_md = cfg.transcript_md(meeting_id)
    transcript.title = records.meeting_title(notes, transcript)
    transcript.md_name = records.markdown_filename(meeting_id, transcript.title)
    transcript.write(transcript_path)
    label = records.date_label(meeting_id)

    # Names Jacob has confirmed for diarized voices. Read at index time rather
    # than baked into the transcript, so naming a voice later is a reindex.
    roster = records.speaker_roster(notes)
    from .models import speaker_display_indices

    display = speaker_display_indices(transcript.speaker_profiles)
    labeller = cfg.turn_labeller(roster, display)

    detected = attendee_suggestion(transcript.detected_names)
    header = ""
    if cfg.chunk.include_context_header:
        from .speakers import labels_for_search

        header = context_header(
            date_label=label,
            attendees=notes.get("attendees", ""),
            detected_names=detected,
            notes=notes.get("notes", ""),
            identified=labels_for_search(cfg, list(roster.values())),
        )

    chunks = chunk_turns(
        transcript.turns,
        target_chars=cfg.chunk.target_chars,
        overlap_turns=cfg.chunk.overlap_turns,
        label_fn=labeller,
        header=header,
    )

    try:
        epoch = int(records.parse_meeting_id(meeting_id).timestamp())
        date_only = records.parse_meeting_id(meeting_id).date().isoformat()
    except ValueError:
        epoch, date_only = 0, ""

    def describe(index: int, start: float, end: float, speakers: list) -> dict:
        return {
            "meeting_id": meeting_id,
            "date": date_only,
            "date_label": label,
            "epoch": epoch,
            "chunk_index": index,
            "start_s": round(start, 2),
            "end_s": round(end, 2),
            # The resolved labels actually used in the chunk text, so
            # filtering on a speaker and reading the chunk agree.
            "speakers": speakers,
            "attendees": notes.get("attendees", ""),
            "notes": notes.get("notes", ""),
            "detected_names": detected,
            "identified_speakers": ", ".join(
                sorted({v for v in roster.values() if v})
            ),
            "has_notes": bool(
                notes.get("notes") or notes.get("attendees") or notes.get("detail")
            ),
            "duration_s": round(transcript.duration_s, 1),
            "title": transcript.title,
            "transcript_path": str(cfg.transcript_md(meeting_id)),
        }

    documents = [c.text for c in chunks]
    metadatas = [
        describe(
            chunk.index,
            chunk.start,
            chunk.end,
            chunk.speakers or [cfg.label(c) for c in chunk.channels],
        )
        for chunk in chunks
    ]
    # What the person wrote about the meeting, as a passage of its own. It
    # is not speech, so it is labelled as written notes and never as a
    # speaker, and it is kept out of the spoken chunks so a search hit on
    # the transcript is still only what was said.
    own_notes = str(notes.get("detail") or "").strip()
    if own_notes:
        prefix = f"{header}\n" if header else ""
        documents.append(f"{prefix}Written notes on this meeting: {own_notes}")
        metadatas.append(describe(len(chunks), 0.0, 0.0, ["Written notes"]))

    count = store.replace_meeting(
        meeting_id,
        documents=documents,
        metadatas=metadatas,
    )

    # Re-render the markdown so notes and speaker names show up in the
    # readable transcript too. The file is named from the title, so a later
    # notes popup can rename it; drop the previous name if it changed.
    from .speakers import library_details

    titles, companies = library_details(cfg)
    md_path = cfg.transcript_md(meeting_id)
    records.write_text_atomic(
        md_path,
        records.render_markdown(
            transcript,
            labeller,
            notes,
            processing=records.processing_from_job(jobs.load(cfg, meeting_id)),
            titles=titles,
            companies=companies,
        ),
    )
    html_path = cfg.transcript_html(meeting_id)
    from . import space_saver

    if space_saver.keeps_page(cfg, meeting_id):
        from .library import disk_notes_form

        records.write_text_atomic(
            html_path,
            records.render_transcript_html(
                transcript,
                labeller,
                notes,
                titles=titles,
                companies=companies,
                recordings=records.meeting_recordings(cfg, meeting_id),
                notes_form=disk_notes_form(cfg),
            ),
        )
    else:
        # Reindexing an old meeting must not quietly bring its page back.
        html_path.unlink(missing_ok=True)
    if previous_md != md_path and previous_md.exists():
        previous_md.unlink()
        previous_md.with_suffix(".html").unlink(missing_ok=True)
    stamped = cfg.transcript_json(meeting_id).with_suffix(".md")
    if stamped != md_path and stamped.exists():
        stamped.unlink()
        stamped.with_suffix(".html").unlink(missing_ok=True)

    if notes and not notes.get("applied", True):
        records.mark_notes_applied(cfg.notes_json(meeting_id))

    return count


def apply_summary(
    cfg: Config,
    meeting_id: str,
    summarizer: Summarizer,
    store: MeetingStore,
) -> bool:
    """Fill in a deferred summary and re-render the readable transcript.

    Returns True when a summary was written. Leaves the meeting unchanged if
    there is no speech to summarise.
    """
    path = cfg.transcript_json(meeting_id)
    if not path.exists():
        raise FileNotFoundError(path)
    transcript = Transcript.read(path)
    if not transcript.turns:
        return False
    notes = records.read_notes(cfg.notes_json(meeting_id))
    roster = records.speaker_roster(notes)
    from . import queue as queue_mod

    queue_mod.refresh(cfg, exclude=meeting_id)
    owned_status = not _status_owned_by_other(cfg, meeting_id)
    _processing_status(
        cfg,
        meeting_id,
        "Writing summary",
        0,
        indeterminate=True,
        steal=False,
    )
    summary_started = time.perf_counter()
    try:
        from .glossary import apply_glossary

        from .models import speaker_display_indices

        display = speaker_display_indices(transcript.speaker_profiles)
        transcript.summary = apply_glossary(
            summarizer.summarize(
                transcript.turns,
                cfg.turn_labeller(roster, display),
                language=transcript.language,
            ),
            cfg.glossary.replacements,
        )
        transcript.summary_model = cfg.summary.model
        transcript.summary_error = ""
        transcript.write(path)
        metrics.record(
            cfg,
            meeting_id=meeting_id,
            stage="summarize",
            model=cfg.summary.model,
            meeting_duration_s=transcript.duration_s,
            wall_s=time.perf_counter() - summary_started,
        )
        ingest(cfg, meeting_id, store)
        return True
    except SummaryUnavailable as exc:
        # Interrupted or deferred: keep the transcript, drop any partial
        # summary, retry later. An empty summary is the signal to try again.
        transcript.summary = ""
        transcript.summary_error = str(exc)
        transcript.write(path)
        raise
    finally:
        # Only clear when this call owned the status file - never erase an
        # in-flight Separate-voices card belonging to another meeting.
        if owned_status:
            _clear_processing_status(cfg, meeting_id)
        queue_mod.refresh(cfg)


def apply_cleanup(
    cfg: Config,
    meeting_id: str,
    summarizer: Summarizer,
    store: MeetingStore,
) -> bool:
    """Tidy a transcript that is already saved, and keep the original turns.

    Returns True when the wording changed. A meeting tidied once is left
    alone: `raw_turns` holds what Whisper wrote, and tidying the tidied text
    would lose that.
    """
    path = cfg.transcript_json(meeting_id)
    if not path.exists():
        raise FileNotFoundError(path)
    transcript = Transcript.read(path)
    if not transcript.turns or transcript.raw_turns:
        return False
    from . import cleanup as cleanup_mod
    from . import queue as queue_mod
    from .glossary import apply_glossary
    from .models import speaker_display_indices

    notes = records.read_notes(cfg.notes_json(meeting_id))
    roster = records.speaker_roster(notes)
    display = speaker_display_indices(transcript.speaker_profiles)
    _processing_status(
        cfg,
        meeting_id,
        "Cleaning transcript",
        0,
        "Checking punctuation and mishearings. The transcript is already saved.",
        indeterminate=True,
        steal=False,
    )
    cleanup_started = time.perf_counter()
    # Tidy-up stays on Fast or Accurate even when summaries use another
    # model already installed on this Mac. The shared summarizer is put
    # back before the summary runs.
    from .resources import tidy_model_for

    tidy_model = tidy_model_for(cfg)
    config = getattr(summarizer, "config", None)
    previous_model = None
    previous_checked = None
    if config is not None and getattr(config, "model", None) != tidy_model:
        previous_model = config.model
        previous_checked = getattr(summarizer, "_checked", None)
        config.model = tidy_model
        if previous_checked is not None:
            summarizer._checked = False
    try:
        cleaned = cleanup_mod.cleanup_turns(
            transcript.turns, cfg.turn_labeller(roster, display), summarizer
        )
        metrics.record(
            cfg,
            meeting_id=meeting_id,
            stage="cleanup",
            model=tidy_model,
            meeting_duration_s=transcript.duration_s,
            wall_s=time.perf_counter() - cleanup_started,
        )
        for turn in cleaned:
            turn.text = apply_glossary(turn.text, cfg.glossary.replacements)
        transcript.raw_turns = list(transcript.turns)
        transcript.turns = cleaned
        transcript.write(path)
        ingest(cfg, meeting_id, store)
        return True
    finally:
        if previous_model is not None and config is not None:
            config.model = previous_model
            if previous_checked is not None:
                summarizer._checked = previous_checked
        # Leave the status up. The summary, or the end of process(), clears
        # it. Clearing here made the menu go idle between tidy-up and the summary.
        queue_mod.refresh(cfg)


def needs_summary(transcript: Transcript) -> bool:
    """True when capture finished without a summary, and there is speech."""
    if not transcript.turns:
        return False
    if transcript.summary.strip():
        return False
    return True


def _keep_known_voices(cfg: Config, meeting_id: str, guesses: list) -> None:
    """A voice match is a suggestion for the identify dialog, not a saved name.

    Writing it into the notes named the voice and skipped the dialog. A known
    Jack then landed on a meeting whose other person was someone else, and
    there was no window in which to correct it. The dialog is what saves a name.
    """
    del cfg, meeting_id, guesses


def rediarize(
    cfg: Config,
    meeting_id: str,
    diarizer: Diarizer,
    store: MeetingStore,
    summarizer: Summarizer | None = None,
) -> Transcript:
    """Recompute speakers from archived audio without rerunning Whisper.

    Speaker count corrections should cost minutes, not a second full
    transcription. The original channel WAVs are retained for exactly this
    sort of derived-data rebuild.
    """
    transcript_path = cfg.transcript_json(meeting_id)
    if not transcript_path.exists():
        raise FileNotFoundError(transcript_path)
    transcript = Transcript.read(transcript_path)

    targets: list[tuple[str, Path]] = []
    for channel in diarizer.config.diarize_channels:
        path = cfg.audio_archive_dir / f"{meeting_id}__{channel}.wav"
        if path.exists() and diarizer.channel_enabled(channel):
            targets.append((channel, path))
    if not targets:
        raise FileNotFoundError(
            f"no retained diarizable audio for meeting {meeting_id}"
        )

    notes = records.read_notes(cfg.notes_json(meeting_id))
    expected_speakers = records.expected_diarized_speakers(
        notes,
        {channel for channel, _ in targets},
        cfg.names.own_names,
    )
    _processing_status(
        cfg,
        meeting_id,
        "Identifying speakers",
        0,
        "automatic speaker count",
        indeterminate=True,
    )
    pulse = _start_status_pulse(cfg, meeting_id, "Identifying speakers")
    try:
        spans: list[SpeakerSpan] = []
        for channel, path in targets:
            spans.extend(
                diarizer.diarize_file(
                    path,
                    channel,
                    expected_speakers=expected_speakers,
                )
            )
    finally:
        _stop_status_pulse(pulse)
    try:

        target_channels = {channel for channel, _ in targets}
        for segment in transcript.segments:
            if segment.channel in target_channels:
                segment.speaker = None
        assign_speakers(
            transcript.segments,
            spans,
            min_participant_s=cfg.diarize.min_participant_s,
        )

        turns = merge_segments(
            transcript.segments,
            coalesce_gap_s=cfg.chunk.coalesce_gap_s,
            max_turn_s=cfg.chunk.max_turn_s,
            backchannel_max_s=cfg.chunk.backchannel_max_s,
        )
        transcript.turns = split_long_turns(
            turns, max_chars=cfg.chunk.max_turn_chars
        )
        transcript.speaker_spans = spans
        transcript.speaker_guesses = (
            infer_speaker_names(
                transcript.turns,
                own_names=cfg.names.own_names,
                own_label=cfg.own_label,
            )
            if cfg.names.enabled and spans and uses_english_names(transcript.language)
            else []
        )
        transcript.speaker_profiles = profile_speakers(
            transcript.turns,
            guesses=speaker_guess_map(transcript.speaker_guesses),
            audio=_channel_wavs(cfg, meeting_id, transcript.turns),
        )
        # Rediarizing renumbers the voices, so any known-speaker match has to
        # be recomputed against the new keys rather than carried over. Kept
        # non-fatal: losing a suggestion must not cost the rediarize.
        if cfg.speakers_memory.recognise_known and spans:
            try:
                from . import speakers as speaker_memory

                extra = speaker_memory.suggest_matches(
                    transcript.speaker_profiles,
                    speaker_memory.load_library(cfg),
                    embeddings=speaker_memory.embeddings_for_profiles(
                        cfg,
                        meeting_id,
                        transcript.turns,
                        transcript.speaker_profiles,
                        spans=spans,
                        segments=transcript.segments,
                    ),
                    min_confidence=cfg.speakers_memory.min_confidence,
                    min_margin=cfg.speakers_memory.min_margin,
                )
                named = {guess.speaker for guess in transcript.speaker_guesses}
                transcript.speaker_guesses.extend(
                    g for g in extra if g.speaker not in named
                )
            except Exception:
                log.exception("speaker memory failed on rediarize for %s", meeting_id)
        apply_guesses(
            transcript.speaker_profiles,
            speaker_guess_map(transcript.speaker_guesses),
        )
        _keep_known_voices(cfg, meeting_id, transcript.speaker_guesses)
        transcript.diarize_model = cfg.diarize.model if spans else ""
        transcript.diarize_error = ""

        # The old summary referred to obsolete Speaker N labels. Rewrite it
        # now when Ollama is available; otherwise remove the misleading text
        # and let `ma summarize --today` fill it later. A refused summary
        # must not throw away the speaker labels we just computed.
        transcript.summary = ""
        transcript.summary_model = ""
        if summarizer is not None and summarizer.enabled and summarizer.is_running():
            _processing_status(
                cfg, meeting_id, "Writing summary", 0, indeterminate=True
            )
            roster = records.speaker_roster(notes)
            from .models import speaker_display_indices

            display = speaker_display_indices(transcript.speaker_profiles)
            try:
                transcript.summary = summarizer.summarize(
                    transcript.turns,
                    cfg.turn_labeller(roster, display),
                    language=transcript.language,
                )
                transcript.summary_model = cfg.summary.model
                transcript.summary_error = ""
            except SummaryUnavailable as exc:
                transcript.summary_error = str(exc)
                log.error("summary unavailable after rediarize meeting=%s: %s", meeting_id, exc)
        else:
            transcript.summary_error = DEFERRED_SUMMARY

        transcript.write(transcript_path)
        _processing_status(
            cfg, meeting_id, "Indexing for search", 0, indeterminate=True
        )
        ingest(cfg, meeting_id, store)
        return Transcript.read(transcript_path)
    finally:
        _clear_processing_status(cfg, meeting_id)


def consolidate_voices(cfg: Config, meeting_id: str, store: MeetingStore) -> int:
    """Merge diarized tracks that are the same person, without re-segmenting.

    A long call can leave one clear voice as several tracks. The names already
    confirmed stay on the track we keep. Returns how many tracks were absorbed.
    """
    from .diarize import (
        SAME_VOICE_COSINE,
        _cosine,
        _embed_samples,
        _speaker_waveform,
        group_same_voices,
    )
    from .models import SpeakerSpan
    import wave

    import numpy as np

    transcript_path = cfg.transcript_json(meeting_id)
    transcript = Transcript.read(transcript_path)
    if not transcript.speaker_spans:
        return 0
    by_channel: dict[str, list] = {}
    for span in transcript.speaker_spans:
        by_channel.setdefault(span.channel, []).append(span)

    mapping: dict[str, str] = {}
    for channel, spans in by_channel.items():
        wav_path = cfg.audio_archive_dir / f"{meeting_id}__{channel}.wav"
        if not wav_path.exists():
            continue
        with wave.open(str(wav_path), "rb") as wav:
            frames = wav.readframes(wav.getnframes())
            sample_rate = wav.getframerate()
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        durations: dict[str, float] = {}
        for span in spans:
            durations[span.speaker] = durations.get(span.speaker, 0.0) + span.duration
        speakers = [speaker for speaker, total in durations.items() if total >= 1.5]
        vectors: dict[str, list[float]] = {}
        for speaker in speakers:
            clip = _speaker_waveform(samples, sample_rate, spans, speaker, max_s=8.0)
            if clip is None:
                continue
            vector = _embed_samples(cfg.diarize, clip, sample_rate)
            if vector:
                vectors[speaker] = vector
        if len(vectors) < 2:
            continue

        def cosine(left: str, right: str, _vectors=vectors) -> float:
            return _cosine(_vectors[left], _vectors[right])

        mapping.update(
            group_same_voices(list(vectors), cosine, durations, SAME_VOICE_COSINE)
        )

    absorbed = sum(1 for speaker, root in mapping.items() if speaker != root)
    if absorbed == 0:
        return 0

    def canon(speaker: str | None) -> str | None:
        if not speaker:
            return speaker
        return mapping.get(speaker, speaker)

    transcript.speaker_spans = [
        SpeakerSpan(
            channel=span.channel,
            start=span.start,
            end=span.end,
            speaker=canon(span.speaker) or span.speaker,
        )
        for span in transcript.speaker_spans
    ]
    for segment in transcript.segments:
        segment.speaker = canon(segment.speaker)
    turns = merge_segments(
        transcript.segments,
        coalesce_gap_s=cfg.chunk.coalesce_gap_s,
        max_turn_s=cfg.chunk.max_turn_s,
        backchannel_max_s=cfg.chunk.backchannel_max_s,
    )
    transcript.turns = split_long_turns(turns, max_chars=cfg.chunk.max_turn_chars)
    from .quips import profile_speakers

    transcript.speaker_profiles = profile_speakers(
        transcript.turns,
        audio=_channel_wavs(cfg, meeting_id, transcript.turns),
    )
    notes_path = cfg.notes_json(meeting_id)
    notes = records.read_notes(notes_path)
    roster = dict(notes.get("speakers") or {})
    kept: dict[str, str] = {}
    for speaker, name in roster.items():
        root = mapping.get(speaker, speaker)
        if name and root not in kept:
            kept[root] = name
    notes["speakers"] = kept
    records.write_json_atomic(notes_path, notes)
    transcript.write(transcript_path)
    ingest(cfg, meeting_id, store)
    log.info("consolidated %d extra voice track(s) in %s", absorbed, meeting_id)
    return absorbed


def fold_short_voices(cfg: Config, meeting_id: str, store: MeetingStore) -> int:
    """Apply the short-voice rules to a meeting already on disk.

    A meeting can already be transcribed when these rules change, and its
    audio may be gone. The spans on disk are enough to apply them. A voice
    under `min_participant_s` joins a participant it sounds like, or loses
    its number and becomes the channel's neutral label. A voice under
    `short_voice_fold_s` joins a longer one it sounds like. With the audio
    pruned nothing can be compared, so a moment of speech is unnamed rather
    than guessed onto a neighbour.

    A voice Jacob has already named is never touched, however short. He
    told us who it was, which no duration rule can overrule. Keys are not
    renumbered, so the names he saved still point at the same voices.
    Returns how many voices were joined or unnamed.
    """
    import wave

    import numpy as np

    transcript_path = cfg.transcript_json(meeting_id)
    transcript = Transcript.read(transcript_path)
    if not transcript.speaker_spans:
        return 0

    by_channel: dict[str, list] = {}
    for span in transcript.speaker_spans:
        by_channel.setdefault(span.channel, []).append(span)

    notes_path = cfg.notes_json(meeting_id)
    notes = records.read_notes(notes_path)
    named = {
        speaker
        for speaker, name in (notes.get("speakers") or {}).items()
        if str(name or "").strip()
    }
    removed: set[str] = set()
    mapping: dict[str, str] = {}
    rewritten: list[SpeakerSpan] = []
    for channel, spans in by_channel.items():
        wav_path = cfg.audio_archive_dir / f"{meeting_id}__{channel}.wav"
        samples = None
        sample_rate = None
        if wav_path.exists():
            with wave.open(str(wav_path), "rb") as wav:
                frames = wav.readframes(wav.getnframes())
                sample_rate = wav.getframerate()
            samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        before = {span.speaker for span in spans}
        settled = settle_brief_voices(
            spans,
            samples,
            sample_rate,
            cfg.diarize,
            min_participant_s=cfg.diarize.min_participant_s,
            keep=named,
            renumber=False,
        )
        # Which key each vanished voice went to, or that it went nowhere.
        # Spans keep their start, end and order, so they can be matched up.
        where = {(span.start, span.end): span.speaker for span in settled}
        for span in spans:
            target = where.get((span.start, span.end))
            if target is None:
                removed.add(span.speaker)
            elif target != span.speaker:
                mapping[span.speaker] = target
        folded = absorb_short_voices(
            settled,
            samples,
            sample_rate,
            cfg.diarize,
            min_speaking_s=cfg.diarize.short_voice_fold_s,
        )
        for old, span in zip(settled, folded):
            if old.speaker != span.speaker and old.speaker not in named:
                mapping[old.speaker] = span.speaker
        if any(old.speaker in named and old.speaker != new.speaker for old, new in zip(settled, folded)):
            # The longer fold would have moved a named voice. Leave this
            # channel as the blip pass left it.
            folded = settled
            for speaker in [k for k in mapping if k in named]:
                mapping.pop(speaker)
        del before
        rewritten.extend(folded)

    removed -= set(mapping)
    if not mapping and not removed:
        return 0

    def canon(speaker: str | None) -> str | None:
        if not speaker:
            return speaker
        seen = set()
        while speaker in mapping and speaker not in seen:
            seen.add(speaker)
            speaker = mapping[speaker]
        return speaker

    transcript.speaker_spans = rewritten
    for segment in transcript.segments:
        if segment.speaker in removed:
            segment.speaker = None
    assign_speakers(
        transcript.segments,
        rewritten,
        min_participant_s=cfg.diarize.min_participant_s,
        keep=named,
    )
    for segment in transcript.segments:
        segment.speaker = canon(segment.speaker)
    turns = merge_segments(
        transcript.segments,
        coalesce_gap_s=cfg.chunk.coalesce_gap_s,
        max_turn_s=cfg.chunk.max_turn_s,
        backchannel_max_s=cfg.chunk.backchannel_max_s,
    )
    transcript.turns = split_long_turns(turns, max_chars=cfg.chunk.max_turn_chars)
    for turn in transcript.raw_turns:
        turn.speaker = None if turn.speaker in removed else canon(turn.speaker)
    transcript.speaker_guesses = [
        guess for guess in transcript.speaker_guesses if guess.speaker not in removed
    ]
    for guess in transcript.speaker_guesses:
        guess.speaker = canon(guess.speaker) or guess.speaker
    transcript.speaker_profiles = profile_speakers(
        transcript.turns,
        audio=_channel_wavs(cfg, meeting_id, transcript.turns),
    )
    apply_guesses(transcript.speaker_profiles, speaker_guess_map(transcript.speaker_guesses))
    # The summary was written with the old speaker numbers in it. Clearing
    # it lets the watcher write a new one; leaving it would describe people
    # who are no longer listed.
    transcript.summary = ""
    transcript.summary_model = ""
    transcript.summary_error = DEFERRED_SUMMARY

    roster = dict(notes.get("speakers") or {})
    kept: dict[str, str] = {}
    for speaker, name in roster.items():
        root = canon(speaker) or speaker
        if root == speaker and name:
            kept[root] = name
    for speaker, name in roster.items():
        root = canon(speaker) or speaker
        if name and root not in kept:
            kept[root] = name
    notes["speakers"] = kept
    records.write_json_atomic(notes_path, notes)
    transcript.write(transcript_path)
    ingest(cfg, meeting_id, store)
    log.info(
        "short voices in %s: %d joined a longer voice, %d left unnamed (%d voices remain)",
        meeting_id,
        len(mapping),
        len(removed),
        len({span.speaker for span in rewritten}),
    )
    return len(mapping) + len(removed)


# ---------------------------------------------------------------------------
# processing
# ---------------------------------------------------------------------------

def _fmt_clock(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _release_if_needed(obj) -> None:
    if not resources.is_low_memory_machine():
        return
    unload = getattr(obj, "unload", None)
    if callable(unload):
        unload()


def _whisper_engine(transcriber) -> str:
    config = getattr(transcriber, "config", None)
    return str(getattr(config, "engine", "") or "")


def process(
    cfg: Config,
    manifest_path: Path,
    transcriber: Transcriber,
    store: MeetingStore,
    diarizer: "Diarizer | None" = None,
    summarizer: "Summarizer | None" = None,
    *,
    force: bool = False,
) -> str:
    """Process one inbox manifest end to end. Returns the meeting id."""
    cfg.ensure_dirs()
    manifest_path = Path(manifest_path)
    manifest = Manifest.read(manifest_path)
    meeting_id = manifest.meeting_id

    # Claim the meeting by moving its files out of the inbox. A move is atomic
    # within a filesystem, so two watchers could never both claim it.
    claimed = _claim(cfg, manifest, manifest_path)
    job = jobs.enqueue(
        cfg,
        meeting_id,
        source=manifest.source or "native",
        duration_s=manifest.duration_s,
        title=manifest.title,
    )
    from . import queue as queue_mod

    queue_mod.refresh(cfg, exclude=meeting_id)
    _processing_status(cfg, meeting_id, "Preparing audio", 0, indeterminate=True)

    try:
        # Driven by the manifest, not a fixed list, so a room recording with a
        # single channel and a call with two go through the same path.
        segments: list[Segment] = []
        if not manifest.channels:
            raise ValueError(f"manifest for {meeting_id} lists no channels")

        checkpoint_path = jobs.whisper_checkpoint_path(cfg, meeting_id)
        requested_language = manifest.language or "en"
        detected_language = ""
        skip_whisper = job.stage_done("transcribe") and (
            jobs.whisper_checkpoint_is_complete(checkpoint_path)
            or cfg.transcript_json(meeting_id).exists()
        )
        if skip_whisper:
            segments = _load_whisper_segments(cfg, meeting_id, checkpoint_path)
            if not segments and not jobs.whisper_checkpoint_is_complete(checkpoint_path):
                skip_whisper = False
        if skip_whisper:
            detected_language = _checkpoint_language(checkpoint_path)
            log.info(
                "resuming meeting=%s from Whisper checkpoint (%d segments)",
                meeting_id,
                len(segments),
            )
        else:
            if hasattr(transcriber, "set_language"):
                transcriber.set_language(requested_language)
            jobs.begin_stage(cfg, job, "transcribe")
            transcribe_started = time.perf_counter()
            segments = _transcribe_channels(
                cfg,
                meeting_id,
                manifest,
                transcriber,
                checkpoint_path,
            )
            detected_language = str(getattr(transcriber, "detected_language", "") or "")
            if not detected_language:
                detected_language = _checkpoint_language(checkpoint_path)
            jobs.finish_stage(cfg, job, "transcribe")
            # Persist before the long diarize stage so a reboot / kill can
            # skip Whisper and pick up at Separate voices.
            _write_whisper_checkpoint(
                cfg,
                meeting_id,
                segments,
                model=cfg.whisper.model,
                engine=_whisper_engine(transcriber),
                language=detected_language,
            )
            metrics.record(
                cfg,
                meeting_id=meeting_id,
                stage="transcribe",
                engine=_whisper_engine(transcriber),
                model=cfg.whisper.model,
                meeting_duration_s=manifest.duration_s,
                wall_s=time.perf_counter() - transcribe_started,
            )
            _release_if_needed(transcriber)

        jobs.begin_stage(cfg, job, "diarize")
        _processing_status(
            cfg,
            meeting_id,
            "Identifying speakers",
            0,
            "Analysing speaker segments",
            indeterminate=True,
        )
        diarize_started = time.perf_counter()
        spans, diarize_error = _diarize_channels(
            cfg,
            manifest,
            segments,
            diarizer,
            status_meeting_id=meeting_id,
        )
        jobs.finish_stage(
            cfg,
            job,
            "diarize",
            status=jobs.STAGE_FAILED if diarize_error else jobs.DONE,
            error=diarize_error,
        )
        metrics.record(
            cfg,
            meeting_id=meeting_id,
            stage="diarize",
            engine=cfg.diarize.engine,
            model=cfg.diarize.model,
            meeting_duration_s=manifest.duration_s,
            wall_s=time.perf_counter() - diarize_started,
            success=not diarize_error,
            error=diarize_error,
        )
        _release_if_needed(diarizer)

        turns = merge_segments(
            segments,
            coalesce_gap_s=cfg.chunk.coalesce_gap_s,
            max_turn_s=cfg.chunk.max_turn_s,
            backchannel_max_s=cfg.chunk.backchannel_max_s,
        )
        turns = split_long_turns(turns, max_chars=cfg.chunk.max_turn_chars)
        spoken = resolve_spoken(requested_language, detected_language)
        english_names = uses_english_names(spoken)

        candidates = (
            detect_names(turns, own_names=cfg.names.own_names, min_count=cfg.names.min_count)
            if cfg.names.enabled and english_names
            else []
        )

        # Which name belongs to which voice. Only ever a suggestion for the
        # dialog; nothing here labels a turn. The patterns are English, so a
        # meeting in another language does not run them.
        guesses = (
            infer_speaker_names(
                turns, own_names=cfg.names.own_names, own_label=cfg.own_label
            )
            if cfg.names.enabled and english_names and spans
            else []
        )
        profiles = profile_speakers(
            turns,
            guesses=speaker_guess_map(guesses),
            audio=_channel_wavs(cfg, meeting_id, turns),
        )

        if cfg.speakers_memory.recognise_known:
            jobs.begin_stage(cfg, job, "recognise")
            _processing_status(
                cfg,
                meeting_id,
                "Recognising known speakers",
                0,
                f"0 / {len(profiles)} voices",
                indeterminate=True,
            )
            try:
                from . import speakers as speaker_memory

                extra = speaker_memory.suggest_matches(
                    profiles,
                    speaker_memory.load_library(cfg),
                    embeddings=speaker_memory.embeddings_for_profiles(
                        cfg, meeting_id, turns, profiles, spans=spans, segments=segments
                    ),
                    min_confidence=cfg.speakers_memory.min_confidence,
                    min_margin=cfg.speakers_memory.min_margin,
                )
                named = {guess.speaker for guess in guesses}
                guesses.extend(g for g in extra if g.speaker not in named)
                jobs.finish_stage(
                    cfg, job, "recognise", detail=f"{len(extra)} suggestion(s)"
                )
            except Exception as exc:
                log.exception("speaker memory failed for meeting=%s", meeting_id)
                jobs.finish_stage(
                    cfg, job, "recognise", status=jobs.STAGE_FAILED, error=str(exc)
                )
        else:
            jobs.finish_stage(cfg, job, "recognise", status=jobs.SKIPPED)

        # Voice matches only exist after the recognise stage, which needs the
        # profiles in order to embed them. Re-stamp so the identify dialog
        # offers the same name the transcript records. Outside the try above,
        # so a failed or skipped recognise degrades to a no-op rather than
        # leaving the conversation-derived guesses unapplied.
        apply_guesses(profiles, speaker_guess_map(guesses))
        _keep_known_voices(cfg, meeting_id, guesses)

        # Tidy-up runs after the transcript is on disk, further down. It is
        # a second pass by the local model over the whole meeting, and doing
        # it here meant a long meeting had no transcript at all until that
        # pass finished.
        raw_turns: list = []
        attempt_cleanup = bool(
            cfg.cleanup.enabled and summarizer is not None and english_names
        )
        jobs.finish_stage(cfg, job, "cleanup", status=jobs.SKIPPED)

        summary, summary_error = "", ""
        attempt_summary = False
        if summarizer is not None and summarizer.enabled:
            if not force and not should_attempt_summary(cfg, meeting_id):
                summary_error = deferred_summary_reason(cfg)
                log.info(
                    "summary deferred for meeting=%s (%s)",
                    meeting_id,
                    summary_error,
                )
                jobs.finish_stage(
                    cfg, job, "summarize", status=jobs.SKIPPED, error=summary_error
                )
            elif not summarizer.is_running():
                summary_error = DEFERRED_SUMMARY
                log.info("ollama not running; summary deferred for meeting=%s", meeting_id)
                jobs.finish_stage(
                    cfg, job, "summarize", status=jobs.SKIPPED, error=summary_error
                )
            else:
                # Write the transcript first. If the lid closes during Ollama,
                # the meeting is already archived and the watcher retries.
                attempt_summary = True
                jobs.finish_stage(
                    cfg, job, "summarize", status=jobs.SKIPPED, error=DEFERRED_SUMMARY
                )
        else:
            jobs.finish_stage(cfg, job, "summarize", status=jobs.SKIPPED)

        _processing_status(cfg, meeting_id, "Saving transcript", 0, indeterminate=True)
        from .glossary import apply_glossary

        for segment in segments:
            segment.text = apply_glossary(segment.text, cfg.glossary.replacements)
        for turn in turns:
            turn.text = apply_glossary(turn.text, cfg.glossary.replacements)

        transcript = Transcript(
            meeting_id=meeting_id,
            segments=segments,
            turns=turns,
            detected_names=candidates,
            duration_s=manifest.duration_s,
            started_at=manifest.started_at,
            ended_at=manifest.ended_at,
            model=cfg.whisper.model,
            created_at=datetime.now().isoformat(timespec="seconds"),
            summary=summary,
            summary_model=cfg.summary.model if summary else "",
            summary_error=summary_error,
            speaker_spans=spans,
            speaker_profiles=profiles,
            speaker_guesses=guesses,
            diarize_model=cfg.diarize.model if spans else "",
            diarize_error=diarize_error,
            source=manifest.source or "native",
            whisper_engine=_whisper_engine(transcriber),
            raw_turns=raw_turns,
            language=spoken,
        )
        transcript.write(cfg.transcript_json(meeting_id))
        checkpoint_path.unlink(missing_ok=True)

        jobs.begin_stage(cfg, job, "index")
        _processing_status(
            cfg, meeting_id, "Indexing", 0, "Writing search chunks", indeterminate=True
        )
        n_chunks = ingest(cfg, meeting_id, store)
        jobs.finish_stage(cfg, job, "index", detail=f"{n_chunks} chunks")

        # Only now is it safe to move the audio out of processing: the
        # transcript is on disk and the chunks are in Chroma.
        _archive_audio(cfg, claimed)
        titled = Transcript.read(cfg.transcript_json(meeting_id))
        log.info(
            "processed meeting=%s turns=%d voices=%d names=%s",
            meeting_id,
            len(turns),
            len(profiles),
            attendee_suggestion(candidates) or "-",
        )
        if attempt_cleanup:
            # Before the summary, so the summary reads the tidied wording.
            # Nothing here can cost the meeting: the transcript is saved,
            # indexed and its audio archived already.
            try:
                jobs.begin_stage(cfg, job, "cleanup")
                done = apply_cleanup(cfg, meeting_id, summarizer, store)
                jobs.finish_stage(
                    cfg,
                    job,
                    "cleanup",
                    status=jobs.DONE if done else jobs.SKIPPED,
                )
            except SummaryUnavailable as exc:
                log.info("cleanup skipped for meeting=%s: %s", meeting_id, exc)
                jobs.finish_stage(
                    cfg, job, "cleanup", status=jobs.SKIPPED, error=str(exc)
                )
            except Exception as exc:
                log.exception("cleanup failed for meeting=%s", meeting_id)
                jobs.finish_stage(
                    cfg, job, "cleanup", status=jobs.STAGE_FAILED, error=str(exc)
                )
        if attempt_summary:
            try:
                apply_summary(cfg, meeting_id, summarizer, store)
                jobs.finish_stage(cfg, job, "summarize")
            except SummaryUnavailable as exc:
                log.error("summary unavailable for meeting=%s: %s", meeting_id, exc)
                jobs.finish_stage(
                    cfg, job, "summarize", status=jobs.SKIPPED, error=str(exc)
                )
            except Exception as exc:
                log.exception("summary failed for meeting=%s", meeting_id)
                jobs.finish_stage(
                    cfg, job, "summarize", status=jobs.STAGE_FAILED, error=str(exc)
                )
        # Tidy-up and the summary run after the transcript is saved. Completing
        # here, not before them, is what stops the job staying "running" after
        # the watcher has finished.
        jobs.complete(cfg, job, title=titled.title)
        _clear_processing_status(cfg, meeting_id)
        queue_mod.refresh(cfg)
        return meeting_id

    except Exception as exc:
        checkpoint = jobs.whisper_checkpoint_path(cfg, meeting_id)
        # A closed lid usually only freezes this process, and it carries on
        # when the Mac wakes. If the process is actually killed mid-whisper,
        # the slices already saved are enough to continue. Quarantining that
        # meeting would throw away hours of transcript.
        if checkpoint.exists():
            log.exception(
                "processing interrupted for meeting=%s; it will resume",
                meeting_id,
            )
            _park_for_resume(cfg, job, claimed)
            _clear_processing_status(cfg, meeting_id)
            from . import queue as queue_mod

            queue_mod.refresh(cfg)
            raise
        jobs.fail(cfg, job, str(exc), stage=job.current_stage)
        _clear_processing_status(cfg, meeting_id)
        from . import queue as queue_mod

        queue_mod.refresh(cfg)
        log.exception("processing failed for meeting=%s, moving to failed/", meeting_id)
        _move_all(claimed, cfg.failed_dir)
        raise


def _park_for_resume(cfg: Config, job: jobs.Job, claimed: list[Path]) -> None:
    """Put an interrupted meeting back in the inbox without marking it failed.

    Whisper slices already on disk stay there. The next watcher pass claims
    the audio again and continues from the last finished slice.
    """
    checkpoint = jobs.whisper_checkpoint_path(cfg, job.meeting_id)
    if jobs.whisper_checkpoint_is_complete(checkpoint) and not job.stage_done("transcribe"):
        jobs.finish_stage(
            cfg, job, "transcribe", status=jobs.DONE, detail="resumed from checkpoint"
        )
    for name in jobs.STAGE_ORDER:
        stage = job.stages[name]
        if stage.status == jobs.RUNNING:
            stage.status = jobs.PENDING
            stage.started_at = ""
            stage.ended_at = ""
            stage.duration_s = 0.0
            stage.error = ""
    job.state = jobs.QUEUED
    job.worker_pid = 0
    job.current_stage = job.next_pending() or "transcribe"
    job.error = "interrupted; will resume"
    jobs.save(cfg, job)
    _move_all(claimed, cfg.inbox_dir)


def _wav_duration(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate() or 0
            if rate <= 0:
                return None
            return wav.getnframes() / float(rate)
    except (wave.Error, OSError, EOFError):
        return None


def _load_channel_progress(checkpoint_path: Path) -> dict:
    if not checkpoint_path.exists():
        return {}
    try:
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    channels = data.get("channels") or {}
    return channels if isinstance(channels, dict) else {}


def _transcribe_channels(
    cfg: Config,
    meeting_id: str,
    manifest: Manifest,
    transcriber,
    checkpoint_path: Path,
    *,
    chunk_s: float = WHISPER_CHUNK_S,
) -> list[Segment]:
    """Transcribe each channel, saving a slice at a time so a kill can resume.

    A file shorter than one slice is transcribed in a single call, which is
    the path every existing meeting already used. A longer file is cut into
    slices. Closing the laptop loses at most the slice that was in progress.
    """
    saved = _load_channel_progress(checkpoint_path)
    channels = sorted(manifest.channels.items())
    n_channels = max(len(channels), 1)
    last_progress = -1
    segments: list[Segment] = []
    channel_state: dict[str, dict] = {}

    def report(fraction: float, *, name: str, index: int, origin: float, length: float) -> None:
        nonlocal last_progress
        overall = (index + fraction) / n_channels
        percent = int(overall * 100)
        if percent <= last_progress:
            return
        last_progress = percent
        position = origin + max(0.0, fraction) * length
        detail = f"{name} audio"
        if manifest.duration_s:
            detail = (
                f"{_fmt_clock(position)} / "
                f"{_fmt_clock(manifest.duration_s)} {name}"
            )
        _processing_status(
            cfg,
            meeting_id,
            "Transcribing",
            percent,
            detail,
            audio_position_s=position,
            audio_duration_s=manifest.duration_s or None,
        )

    for channel_index, (channel, filename) in enumerate(channels):
        path = cfg.processing_dir / filename
        prior = saved.get(channel) or {}
        if prior.get("complete"):
            segments.extend(
                Segment.from_dict(item) for item in (prior.get("segments") or [])
            )
            channel_state[channel] = prior
            log.info(
                "channel=%s already transcribed (%.0fs), skipping",
                channel,
                float(prior.get("through_s") or 0.0),
            )
            continue

        carried = [
            Segment.from_dict(item) for item in (prior.get("segments") or [])
        ]
        start = float(prior.get("through_s") or 0.0)
        file_s = _wav_duration(path)
        if file_s is None or file_s <= 0:
            file_s = float(manifest.duration_s or 0.0)

        def remember(done_through: float, complete: bool) -> None:
            channel_state[channel] = {
                "complete": complete,
                "through_s": round(done_through, 3),
                "segments": [segment.to_dict() for segment in carried],
            }
            _write_whisper_checkpoint(
                cfg,
                meeting_id,
                segments + carried,
                model=cfg.whisper.model,
                engine=_whisper_engine(transcriber),
                language=str(getattr(transcriber, "detected_language", "") or ""),
                partial=not complete or channel_index < n_channels - 1,
                channels=channel_state,
            )

        # One call for a short file, or for the tail when it fits in a slice.
        # Slicing a two-second test wav would change nothing and would hand
        # the transcriber a different path than the one the tests assert on.
        whole = file_s <= 0 or (start <= 0.05 and file_s <= chunk_s + 0.05)
        if whole or file_s - start <= chunk_s + 0.05:
            piece_path = path
            origin = 0.0
            if start > 0.05 and file_s > start:
                piece_path = _slice_channel(path, start, file_s)
                origin = start
            length = max(file_s - origin, 0.0) or float(manifest.duration_s or 0.0)
            report(0.0, name=channel, index=channel_index, origin=origin, length=length)
            piece = transcriber.transcribe_file(
                piece_path,
                channel,
                duration_s=length,
                progress=lambda fraction, name=channel, index=channel_index, origin=origin, length=length: report(
                    fraction, name=name, index=index, origin=origin, length=length
                ),
            )
            for segment in piece:
                segment.start += origin
                segment.end += origin
            carried.extend(piece)
            remember(file_s, True)
        else:
            while start < file_s - 0.05:
                end = min(file_s, start + chunk_s)
                piece_path = _slice_channel(path, start, end)
                length = max(end - start, 0.0)
                report(0.0, name=channel, index=channel_index, origin=start, length=length)
                piece = transcriber.transcribe_file(
                    piece_path,
                    channel,
                    duration_s=length,
                    progress=lambda fraction, name=channel, index=channel_index, origin=start, length=length: report(
                        fraction, name=name, index=index, origin=origin, length=length
                    ),
                )
                for segment in piece:
                    segment.start += start
                    segment.end += start
                carried.extend(piece)
                start = end
                remember(start, start >= file_s - 0.05)
        segments.extend(carried)

    return segments


def _slice_channel(path: Path, start_s: float, end_s: float) -> Path:
    directory = Path(tempfile.mkdtemp(prefix="yarn-whisper-slice-"))
    dest = directory / f"{path.stem}-{int(start_s)}.wav"
    return audio.slice_wav(path, dest, start_s, end_s)


def _checkpoint_language(checkpoint_path: Path) -> str:
    if not checkpoint_path.exists():
        return ""
    try:
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("language") or "")


def _write_whisper_checkpoint(
    cfg: Config,
    meeting_id: str,
    segments: list[Segment],
    *,
    model: str,
    engine: str,
    language: str = "",
    partial: bool = False,
    channels: dict | None = None,
) -> Path:
    """Save Whisper output so a closed lid or a reboot can continue.

    ``partial`` means at least one channel still has audio left. The watcher
    keeps that file and transcribes only the remainder.
    """
    path = jobs.whisper_checkpoint_path(cfg, meeting_id)
    payload = {
        "meeting_id": meeting_id,
        "model": model,
        "whisper_engine": engine,
        "language": language,
        "partial": partial,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "segments": [segment.to_dict() for segment in segments],
    }
    if channels:
        payload["channels"] = channels
    records.write_json_atomic(path, payload)
    return path


def _load_whisper_segments(
    cfg: Config, meeting_id: str, checkpoint_path: Path
) -> list[Segment]:
    if checkpoint_path.exists():
        try:
            data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            return [Segment.from_dict(item) for item in data.get("segments") or []]
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("could not read Whisper checkpoint for %s", meeting_id)
    transcript_path = cfg.transcript_json(meeting_id)
    if transcript_path.exists():
        try:
            return list(Transcript.read(transcript_path).segments)
        except (OSError, ValueError):
            log.exception("could not read transcript segments for %s", meeting_id)
    return []


def _diarize_channels(
    cfg: Config,
    manifest: Manifest,
    segments: list[Segment],
    diarizer: "Diarizer | None",
    *,
    status_meeting_id: str = "",
) -> tuple[list[SpeakerSpan], str]:
    """Diarize the multi-person channels and attribute segments, in place.

    Returns the spans and an error string that is empty on success.

    Diarization failing is deliberately NOT fatal, which is the one place this
    module steps away from "fail loudly and keep the audio". The reasoning: a
    transcript with no speaker labels is a mild loss, and it is still complete,
    searchable and correct. Quarantining the meeting instead would turn a
    missing local model file into a lost meeting, and Jacob would not find out
    until he went looking for it. The error is recorded in the
    transcript and logged at error level, so the degradation is visible rather
    than silent.
    """
    if diarizer is None or not diarizer.enabled:
        return [], ""

    targets = [
        (channel, filename)
        for channel, filename in sorted(manifest.channels.items())
        if diarizer.channel_enabled(channel)
    ]
    if not targets:
        return [], ""

    notes = records.read_notes(cfg.notes_json(manifest.meeting_id))
    expected_speakers = records.expected_diarized_speakers(
        notes,
        {channel for channel, _ in targets},
        cfg.names.own_names,
    )
    if expected_speakers:
        log.info(
            "meeting=%s lists %d speaker(s) for diarization",
            manifest.meeting_id,
            expected_speakers,
        )

    owner = status_meeting_id or manifest.meeting_id
    pulse = _start_status_pulse(cfg, owner, "Identifying speakers")

    spans: list[SpeakerSpan] = []
    try:
        for channel, filename in targets:
            spans.extend(
                diarizer.diarize_file(
                    cfg.processing_dir / filename,
                    channel,
                    expected_speakers=expected_speakers,
                )
            )
    except DiarizationUnavailable as exc:
        log.error("diarization unavailable, continuing without speakers: %s", exc)
        return [], str(exc)
    except Exception as exc:
        log.exception("diarization failed, continuing without speakers")
        return [], f"diarization failed: {exc}"
    finally:
        _stop_status_pulse(pulse)

    assigned = assign_speakers(
        segments, spans, min_participant_s=cfg.diarize.min_participant_s
    )
    log.info(
        "diarized channels=%s spans=%d segments_attributed=%d/%d",
        ",".join(c for c, _ in targets),
        len(spans),
        assigned,
        len(segments),
    )
    return spans, ""


def _claim(cfg: Config, manifest: Manifest, manifest_path: Path) -> list[Path]:
    """Move a meeting's files from inbox to processing. Returns new paths."""
    moved: list[Path] = []
    names = list(manifest.channels.values())
    if manifest.raw_file:
        names.append(manifest.raw_file)
    for name in names:
        src = cfg.inbox_dir / name
        if src.exists():
            dst = cfg.processing_dir / name
            shutil.move(str(src), str(dst))
            moved.append(dst)
    dst_manifest = cfg.processing_dir / manifest_path.name
    shutil.move(str(manifest_path), str(dst_manifest))
    moved.append(dst_manifest)
    return moved


def _archive_audio(cfg: Config, claimed: list[Path]) -> None:
    for path in claimed:
        if not path.exists():
            continue
        if path.suffix == ".json":
            path.unlink()  # manifest has served its purpose
        else:
            dst = cfg.audio_archive_dir / path.name
            shutil.move(str(path), str(dst))


def _move_all(paths: list[Path], destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for path in paths:
        if path.exists():
            try:
                shutil.move(str(path), str(destination / path.name))
            except OSError:
                log.exception("could not move %s to %s", path, destination)
