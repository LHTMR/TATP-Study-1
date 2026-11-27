"""Session state, provenance and logging. SPEC.md 7.4, 14, 15, 16.

A `Session` owns the things every phase needs and nothing a phase does: the clock, the data
files, the garment, the allocation and the log. Phases are built on top of it.

Blinding (SPEC.md 16): the condition is read from the allocation, written to the data files and
returned by `Session.condition` for the software's own use. It is never put into anything shown
on either screen. `experimenter_view()` exists so that there is one obvious place where what the
experimenter may see is decided, and a test asserts the condition is not in it.
"""

from __future__ import annotations

import argparse
import dataclasses
import random
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from tatp import allocation as alloc
from tatp import provenance
from tatp import schedule as sched
from tatp.audio import Audio
from tatp.clock import ISO_FORMAT, Clock
from tatp.config import REPO_ROOT, Config, hash_files
from tatp.datafiles import DataFileCollection
from tatp.devices import (
    CHOICE_NAMES,
    KEY_SOURCE_CHANGE,
    KEYBOARD,
    PARTICIPANT_INPUTS,
    REMOTE,
    HardwareChoices,
    configured,
)
from tatp.garment.arduino_mosfet import ArduinoMosfetGarment
from tatp.garment.base import LINK_LOST, GarmentController, Limits, pilot_only_channel
from tatp.garment.mock import MockGarment
from tatp.garment.patterns import load_folder
from tatp.remote_keys import ANY_KEYBOARD, raw_input_available
from tatp.units import S_PER_MIN

# A drawn seed is recorded and reused (docs/LOG.md N6.13), so it only has to be large
# enough that two sessions do not collide and small enough to survive a round trip through the
# data file as text. 2**31 is the conventional choice for both.
SEED_RANGE = 2**31
# How long to wait before trying the filename stamp again. A polling interval, not a study
# timing: the stamp changes once a second, so anything well under that serves.
STAMP_RETRY_S = 0.05

# The controlled vocabulary of the `phase` column, from the Conventions section of
# docs/DATA_SCHEMA.md. A test asserts this tuple still matches the document.
PHASES = (
    "setup",
    "touch_calibration",
    "pre_sensitisation",
    "sensitisation",
    "capsaicin",
    "post_sensitisation",
    "intervention",
    "rekindle",
    "post_intervention",
    "session_end",
)


# The phases in which the garment delivers the condition's own touch. The experimenter view
# carries no per-channel pressure during them (SPEC.md 16, docs/LOG.md N7.D1).
CONDITION_PHASES = ("intervention", "rekindle")
# The session key `rating_cue_at`: the pain scale is cued at the experimenter's delivery press
# (LOG N7.F17a). A file without the key cued it 9 s after the stimulus.
RATING_CUE_AT_DELIVERY_PRESS = "delivery_press"
# What the experimenter's countdown can be counting down to (`Session.set_upcoming`).
UPCOMING_KINDS = ("block", "phase", "rekindle")

ORIGINS = ("software", "experimenter", "participant")
# The session file's words for a null screen index and a null sound device
# (docs/DATA_SCHEMA.md): a window where the system puts it, and the system's default output.
SHARED_SCREEN = "window"
DEFAULT_DEVICE = "default"
SEVERITIES = ("info", "warning", "error")

DRIVERS: dict[str, type[GarmentController]] = {
    "mock": MockGarment,
    "arduino_mosfet": ArduinoMosfetGarment,
}


def with_session_choices(
    config: Config, data_folder: Path | None = None, garment: str | None = None
) -> Config:
    """`config` with the choices made at launch rather than in hardware.yaml.

    The launcher and `run_session.py --garment` both come through here, so a session's garment
    is chosen the same way from either. hardware.yaml keeps `driver: mock`, so the test gate
    never opens a serial port. The driver actually used is written to the session file
    (`garment_driver`) either way.
    """
    hardware = dict(config.hardware)
    if data_folder is not None:
        hardware["data"] = {**hardware["data"], "folder": str(data_folder)}
    if garment is not None:
        if garment not in DRIVERS:
            raise SessionError(f"garment {garment!r} is not one of {sorted(DRIVERS)}")
        hardware["garment"] = {**hardware["garment"], "driver": garment}
    return dataclasses.replace(config, hardware=hardware)


def with_hardware_choices(config: Config, choices: HardwareChoices) -> Config:
    """`config` with the hardware page's choices (`tatp.devices`, docs/LOG.md N7.F12e1).

    The launcher loads every session's configuration through here, a demonstration's included,
    so what the page chose is what the preflight checks and the session runs with. Which choices
    differ from hardware.yaml's lab setup is kept as `hardware.changed_at_launch`, and the
    session file records it (`hardware_changed`), so a session run on other hardware is
    identifiable.
    """
    return dataclasses.replace(config, hardware=hardware_with_choices(config.hardware, choices))


def hardware_with_choices(hardware: dict, choices: HardwareChoices) -> dict:
    """`with_hardware_choices`, for the hardware alone: the page tests with it too.

    The alternative inputs read every keyboard (any_keyboard): neither is the remote, so there
    is nothing to tell apart. So does the remote off Windows, where it cannot be told apart.
    """
    assert choices.participant_input in PARTICIPANT_INPUTS, (
        f"participant input {choices.participant_input!r} is not one of {PARTICIPANT_INPUTS}"
    )
    responder = {**hardware["responder"], "participant_input": choices.participant_input}
    if choices.participant_input == KEYBOARD:
        responder["keys"] = dict(hardware["responder"]["alternative_keys"])
    if choices.participant_input != REMOTE or not raw_input_available():
        responder["key_source"] = ANY_KEYBOARD
    lab = configured(hardware)
    changed = [
        name for name in CHOICE_NAMES if getattr(choices, name) != getattr(lab, name)
    ]
    # Recorded, never silent: off Windows "the remote" is every keyboard, which preflight
    # refuses for a study participant (docs/LOG.md N7.F12e4).
    if responder["key_source"] != hardware["responder"]["key_source"]:
        changed.append(KEY_SOURCE_CHANGE)
    garment = hardware["garment"]
    return {
        **hardware,
        "screens": {
            **hardware["screens"],
            "participant_screen_index": choices.participant_screen_index,
            "experimenter_screen_index": choices.experimenter_screen_index,
        },
        "audio": {
            **hardware["audio"],
            "participant_device": choices.participant_audio_device,
            "experimenter_device": choices.experimenter_audio_device,
        },
        "garment": {**garment, "prototype": {**garment["prototype"],
                                             "port": choices.garment_port}},
        "responder": responder,
        "changed_at_launch": ";".join(changed),
    }


class SessionError(Exception):
    """The session cannot start or continue as asked. Fatal."""


def canonical_initials(initials: str) -> str:
    """One spelling per experimenter: "sm" and "SM" are the same person (S, lab run 5 Oct).

    Applied wherever initials are compared or stored, and to what earlier files recorded, so
    a session typed in lower case still matches, and resumes beside, one typed in upper case.
    Also `run_session.py`'s `--experimenter` type, so blank initials are refused there.
    """
    canonical = initials.strip().upper()
    if not canonical:
        raise argparse.ArgumentTypeError("experimenter initials are empty")
    return canonical


def earlier_experimenters(
    data_folder: Path, participant_code: str, exclude: Path | None = None
) -> set[str]:
    """Initials recorded in this participant's session files (SPEC.md 11, 14.2), canonical.

    Shared by the session's own `experimenter_changed` key and the launcher's preflight
    warning (`tatp/preflight.py`), so the two cannot disagree about what "differ" means.
    """
    pattern = f"TATP1_*_P{participant_code}_S*_session.csv"
    found = set()
    for path in sorted(data_folder.glob(pattern)):
        if path == exclude:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition(",")
            if key == "experimenter_initials" and value:
                found.add(canonical_initials(value))
    return found


class Session:
    """One participant-session. Created by the launcher, driven by the phases."""

    def __init__(
        self,
        config: Config,
        participant_code: str,
        session_number: int,
        experimenter_initials: str,
        pattern_folder: Path,
        clock: Clock | None = None,
        rng_seed: int | None = None,
        resumed_from: str = "",
        demo: bool = False,
    ):
        self.config = config
        self.clock = clock or Clock()
        # A demonstration (tatp/demo.py), recorded so its files can never pass for a session.
        self.demo = demo
        self.participant_code = participant_code
        self.session_number = session_number
        self.experimenter_initials = canonical_initials(experimenter_initials)
        assert self.experimenter_initials, "experimenter initials are empty"
        self.resumed_from = resumed_from
        self.session_start_iso = self.clock.wall_iso()

        # Recorded whether it was given or drawn, so a session is always reproducible from its
        # own data file (SPEC.md 14.2). Never defaulted to a constant, which would make every
        # session's randomisation identical.
        self.rng_seed = (
            random.SystemRandom().randrange(SEED_RANGE) if rng_seed is None else rng_seed
        )
        self.rng = random.Random(self.rng_seed)

        self.allocation_path = Path(config.study1["design"]["allocation_file"])
        if not self.allocation_path.is_absolute():
            self.allocation_path = REPO_ROOT / self.allocation_path
        design = config.study1["design"]
        self.allocation = alloc.load(
            self.allocation_path, design["conditions"], design["limbs"], design["n_sessions"]
        )
        assignment = self.allocation.get(participant_code, session_number)
        # Blinding (SPEC.md 16): recorded, never displayed.
        self._condition = assignment.condition
        self.limb = assignment.limb

        self.pattern_folder = pattern_folder
        self.patterns = load_folder(pattern_folder)
        # PILOTING ONLY (docs/LOG.md N7.F19h). A pilot limited to one channel is refused a
        # pattern folder that drives any other here, before a file is written, rather than at
        # the folder's first touch, part-way into the session.
        only = pilot_only_channel(config.hardware)
        if only is not None:
            strays = sorted(name for name, pattern in self.patterns.items()
                            if set(pattern.channel_ids) - {only})
            if strays:
                raise SessionError(
                    f"hardware.yaml limits the garment to channel {only} "
                    f"(garment.pilot_only_channel), but {pattern_folder} has patterns that "
                    f"drive other channels: {', '.join(strays)}. Use a pilot pattern folder, "
                    f"such as config/patterns/pilot_channel1."
                )

        self.schedule = sched.generate(config.schedule)

        self.phase = PHASES[0]
        self.block_index: int | None = None
        self._block: sched.Block | None = None
        self._block_start_s: float | None = None
        self._block_start_iso = ""
        self.aborted_reason = ""
        self.closed = False

        # What the experimenter screen counts down to (SPEC.md 11), set by the session runner:
        # (kind, label_key, block_index, block_type, due t_session_s). None when nothing is
        # scheduled -- before t=0, and after the last scheduled step.
        self._upcoming: tuple[str, str, int | None, str | None, float] | None = None
        # Which interruption is in force, read from `Interruptions` once a rig attaches it.
        self._read_interruption: Callable[[], str | None] = lambda: None
        self._read_resuming: Callable[[], bool] = lambda: False

        # SPEC.md 11.1. Off by default; a session run with it on shows the experimenter the
        # participant's ratings and is recorded as unblinded in that respect.
        self.fit_preview_enabled = config.study1["fit_preview"]["enabled"]
        self.fit_preview_reruns = 0
        # docs/LOG.md N7.F12a1. Stops and re-calibrations during the intervention are
        # intercurrent events, counted for the session file and never displayed; every
        # re-calibration counts against `touch_calibration.recalibrations_max`; and
        # `calibrations_used` numbers each calibration that governed the touch
        # (`touchcal_channels.calibration_index`). All carried across a crash
        # (`tatp/resume.py`).
        self.intervention_emergency_stops = 0
        self.intervention_recalibrations = 0
        self.recalibrations = 0
        self.calibrations_used = 0

        # SPEC.md 10.7, 10.9. Set by the masking check and the stop rehearsal and written to the
        # session file when each ends (`record_masking`, `record_stop_rehearsal`) -- the
        # participant picks their own noise level, so there is no configured value to default
        # these to. None means the procedure has not run, which is distinguishable from it
        # having run and failed.
        self.white_noise_level_dbfs: float | None = None
        self.masking_confirmed: bool | None = None
        self.masking_attempts = 0
        self.earplugs_used = False
        self.stop_rehearsal_ran: bool | None = None
        self.stop_rehearsal_press_detected: bool | None = None

        # SPEC.md 10.6: the scales whose proportionality training has been given this session.
        # Filled by `VasTraining` as each is confirmed, and by a resume from the crashed
        # session's log, so a resumed session does not give it twice.
        self.vas_trained: set[str] = set()
        training_sessions = config.study1["training"]["vas_proportionality_sessions"]
        # Stage boundary (CLAUDE.md): a session number no session has would never train.
        n_sessions = int(config.study1["design"]["n_sessions"])
        # An empty list is valid: no training in any session.
        assert all(
            isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= n_sessions
            for n in training_sessions
        ), (
            f"study1.yaml: training.vas_proportionality_sessions {training_sessions} names "
            f"something that is not a session 1..{n_sessions}"
        )
        self.vas_training_this_session = session_number in training_sessions
        # Every key is a scale: `config.load` refuses one that is not.
        self.trained_scales = frozenset(config.participant_text["training"])

        self.data_folder = Path(config.hardware["data"]["folder"])
        if not self.data_folder.is_absolute():
            self.data_folder = REPO_ROOT / self.data_folder
        self.cloud_sync_warning = provenance.cloud_sync_warning(
            self.data_folder, config.hardware["data"]["cloud_sync_markers"]
        )

        self.files = DataFileCollection(
            self.data_folder,
            participant_code,
            session_number,
            self._unused_stamp(participant_code, session_number),
        )

        driver_name = config.hardware["garment"]["driver"]
        if driver_name not in DRIVERS:
            raise SessionError(
                f"garment.driver is {driver_name!r}. Available drivers: {sorted(DRIVERS)}."
            )
        self.garment = DRIVERS[driver_name](
            Limits.from_config(config.hardware),
            self.clock,
            on_command=self._record_garment,
            hardware=config.hardware,
        )
        # SPEC.md 10.5, 10.7. Owned here beside the garment for the same reason: every phase
        # needs it and none of them does it.
        self.audio = Audio(config.hardware["audio"], self.clock, self.log)

    def _unused_stamp(self, participant_code: str, session_number: int) -> str:
        """A filename stamp no file of this participant and session already has.

        Files are named to the second (SPEC.md 14.2), so a session started within the same
        second as an earlier one -- a quick restart after a crash, say -- would append to the
        earlier session's files and make the new one resume from itself. It waits into the
        next second instead, which keeps the documented name.
        """
        while True:
            stamp = self.clock.filename_stamp()
            pattern = f"TATP1_{stamp}_P{participant_code}_S{session_number}_*.csv"
            if not any(self.data_folder.glob(pattern)):
                return stamp
            time.sleep(STAMP_RETRY_S)

    # -- blinding ----------------------------------------------------------------------

    @property
    def condition(self) -> str:
        """For the software's own use only. Never put this on a screen (SPEC.md 16)."""
        return self._condition

    def experimenter_view(self) -> dict:
        """Everything the experimenter screen may show about the session.

        One place, so that "the condition is hidden from the experimenter screen as well"
        (CLAUDE.md) is a property of a function with a test on it, rather than a habit.
        """
        return {
            "participant_code": self.participant_code,
            "session_number": self.session_number,
            "limb": self.limb,
            "experimenter_initials": self.experimenter_initials,
            "phase": self.phase,
            "block_index": self.block_index,
            "elapsed_s": self.clock.elapsed_s(),
            "t_session_s": self.clock.t_session_s(),
            "garment_connected": self.garment.connected,
            # The hardware.yaml key, which the window names in words (`terms.garments`); the
            # session file records the class, `driver_name`.
            "garment_driver": self.config.hardware["garment"]["driver"],
            "unresolved_open_items": [str(item) for item in self.config.unresolved],
            "placeholder_text": self.config.has_placeholder_text(),
            "reduced_capability_device": not self.garment.per_channel_pressure,
            "fit_preview_enabled": self.fit_preview_enabled,
            "demo": self.demo,
            "next_event": self.next_event(),
            "interruption": self._read_interruption(),
            # A resume's cue is playing: the session goes on in a moment (review of N7.F16).
            "resuming": self._read_resuming(),
            "hardware": {
                "connected": self.garment.connected,
                "link_lost": self.garment.link_lost,
                "faults": list(self.garment.faults),
                # Hidden while the condition's touch is being delivered (docs/LOG.md N7.D1):
                # the sham is static at a lower pressure, so per-channel pressure and activity
                # would name the condition. Everywhere else the garment runs the same in every
                # condition.
                "channel_pressure_kpa": (
                    None if self.phase in CONDITION_PHASES else dict(self.garment.pressure_kpa)
                ),
                # Which channels are on, withheld with the pressures, for the channel display
                # (docs/LOG.md N7.F16i).
                "channels_on": (
                    None if self.phase in CONDITION_PHASES
                    else sorted(self.garment.status()["channels_on"])
                ),
            },
        }

    def next_event(self) -> dict | None:
        """The scheduled step the countdown names, as the view gives it; None before one."""
        if self._upcoming is None:
            return None
        kind, label_key, block_index, block_type, due_s = self._upcoming
        now_s = self.clock.t_session_s()
        due_in_s = due_s - (0.0 if now_s is None else now_s)
        return {
            "kind": kind,
            "label_key": label_key,
            "block_index": block_index,
            "block_type": block_type,
            "due_in_s": due_in_s,
            "overdue": due_in_s < 0,
        }

    def set_upcoming(
        self,
        kind: str,
        label_key: str,
        due_t_session_s: float,
        block: sched.Block | None = None,
    ) -> None:
        """What the countdown counts down to (SPEC.md 7.4, 11). Never a condition."""
        if kind not in UPCOMING_KINDS:
            raise SessionError(f"upcoming kind {kind!r} is not one of {list(UPCOMING_KINDS)}")
        self._upcoming = (
            kind,
            label_key,
            None if block is None else block.index,
            None if block is None else block.type,
            float(due_t_session_s),
        )

    def clear_upcoming(self) -> None:
        self._upcoming = None

    def attach_interruptions(self, read: Callable[[], str | None],
                             resuming: Callable[[], bool]) -> None:
        """Let the experimenter view say whether a stop or a pause is in force, and whether
        its resume is under way."""
        self._read_interruption = read
        self._read_resuming = resuming

    # -- logging -----------------------------------------------------------------------

    def log(
        self,
        event: str,
        origin: str = "software",
        severity: str = "info",
        detail: str = "",
    ) -> str:
        """One row in the `log` table. Every event carries its origin (SPEC.md 13). Returns
        the row's `timestamp_iso`."""
        if origin not in ORIGINS:
            raise SessionError(f"origin {origin!r} is not one of {list(ORIGINS)}")
        if severity not in SEVERITIES:
            raise SessionError(f"severity {severity!r} is not one of {list(SEVERITIES)}")
        stamp = self.clock.wall_iso()
        self.files.write(
            "log",
            timestamp_iso=stamp,
            t_session_s=self.clock.t_session_s(),
            phase=self.phase,
            block_index=self.block_index,
            event=event,
            origin=origin,
            severity=severity,
            detail=detail,
        )
        return stamp

    def vas_training_due(self, scale: str) -> bool:
        """Whether `scale`'s proportionality training is still to be given (SPEC.md 10.6)."""
        return (
            self.vas_training_this_session
            and scale in self.trained_scales
            and scale not in self.vas_trained
        )

    def set_phase(self, phase: str) -> None:
        if phase not in PHASES:
            raise SessionError(f"phase {phase!r} is not one of {list(PHASES)}")
        previous, self.phase = self.phase, phase
        self.log("phase_changed", detail=f"{previous} -> {phase}")

    def start_sensitisation(self) -> None:
        """Session t=0 (SPEC.md 7.4). Everything scheduled is timed from here."""
        self.set_phase("sensitisation")
        self.clock.start_session()
        # The exact t=0 in the detail: the session file gets it only at close, and a resume
        # after a crash has to reconstruct the clock from it (SPEC.md 15, tatp/resume.py).
        self.log("sensitisation_started", detail=self.clock.sensitisation_start_iso)

    def resume_sensitisation(self, start_iso: str, recorded_speed: float) -> None:
        """Keep the original session t=0 after a crash (SPEC.md 15).

        Reconstructed from the recorded wall-clock start, not from process start. The elapsed
        wall time is scaled by the speed the crashed session ran at, which must be this one's:
        a session resumed at another speed would have two time axes in one file.
        """
        if recorded_speed != self.clock.speed:
            raise SessionError(
                f"the session being resumed ran at clock speed {recorded_speed}, this one at "
                f"{self.clock.speed}"
            )
        started = datetime.strptime(start_iso, ISO_FORMAT)
        elapsed_wall_s = (datetime.now() - started).total_seconds()
        self.clock.resume_session(elapsed_wall_s * recorded_speed)
        self.clock.sensitisation_start_iso = start_iso
        self.log("sensitisation_resumed", detail=start_iso)

    # -- blocks ------------------------------------------------------------------------

    def start_block(self, block: sched.Block) -> None:
        """The experimenter has launched a block (SPEC.md 7.4).

        Nothing here decides *when*: the software times and counts down, the experimenter
        launches, and no block is ever skipped automatically. What is recorded is the planned
        offset alongside the moment it actually began, so the drift is in the data rather than
        corrected away.
        """
        if self._block is not None:
            raise SessionError(
                f"block {self._block.index} is still open; end it before starting "
                f"block {block.index}"
            )
        if not self.clock.session_started:
            raise SessionError(
                f"block {block.index} was started before session t=0. Blocks are offsets from "
                f"the start of sensitisation, so there is no honest actual-start to record."
            )
        self._block = block
        self._block_start_s = self.clock.t_session_s()
        self._block_start_iso = self.clock.wall_iso()
        self.block_index = block.index
        started_min = self._block_start_s / S_PER_MIN
        self.log(
            "block_started",
            origin="experimenter",
            detail=f"{block.type}; planned {block.planned_offset_min:g} min, "
            f"started {started_min:.2f} min, "
            f"{started_min - block.planned_offset_min:+.2f} min against plan",
        )

    def end_block(self, aborted: bool = False) -> None:
        """Close the open block, recording how long it actually took."""
        if self._block is None:
            raise SessionError("no block is open")
        block, start_s = self._block, self._block_start_s
        end_s = self.clock.t_session_s()
        actual_min = (end_s - start_s) / S_PER_MIN
        planned = (
            "unset" if block.expected_duration_min is None
            else f"{block.expected_duration_min:g} min"
        )
        self.log(
            "block_ended",
            detail=f"{block.type}; took {actual_min:.2f} min, expected {planned}",
        )
        self.files.write(
            "blocks",
            timestamp_iso=self._block_start_iso,
            block_index=block.index,
            block_type=block.type,
            planned_offset_min=block.planned_offset_min,
            expected_duration_min=block.expected_duration_min,
            started_t_session_s=start_s,
            ended_t_session_s=end_s,
            actual_duration_min=actual_min,
            lateness_min=start_s / S_PER_MIN - block.planned_offset_min,
            aborted=aborted,
        )
        self._block = None
        self._block_start_s = None
        self.block_index = None

    def _record_garment(self, command: dict) -> None:
        """The garment reports what it did; the session adds the phase and the block."""
        self.files.write(
            "garment",
            timestamp_iso=self.clock.wall_iso(),
            t_session_s=self.clock.t_session_s(),
            phase=self.phase,
            block_index=self.block_index,
            clamped=bool(command.pop("clamped", False)),
            **command,
        )
        # A fault and a lost link are the device's, not a command, so no one else logs them.
        # The log table carries them too (SPEC.md 14.2), so a later `garment_connected` there
        # always has the disconnect before it (docs/LOG.md N7.U16).
        if command["event"] == "fault":
            self.log("garment_fault", severity="error", detail=command["detail"])
        elif command["event"] == "disconnect" and command.get("detail") == LINK_LOST:
            self.log("garment_disconnected", severity="error", detail=LINK_LOST)
            # Heard, not only seen: the outputs may still be on (review of N7.F16).
            self.audio.experimenter_alert(LINK_LOST)

    # -- lifecycle ---------------------------------------------------------------------

    def start(self, room_temperature_c: float | None = None,
              relative_humidity_pct: float | None = None,
              redcap_session_form_completed: bool = False) -> None:
        """Write the session provenance and connect the garment."""
        self.garment.connect()
        self.files.write_session(self._provenance(
            room_temperature_c, relative_humidity_pct, redcap_session_form_completed
        ))
        self.log("session_started", detail=f"software {provenance.base()['software_version']}")
        if self.cloud_sync_warning:
            self.log("cloud_sync_folder", severity="warning", detail=self.cloud_sync_warning)
        for item in self.config.unresolved:
            self.log("unresolved_open_item", severity="warning", detail=str(item))
        # SPEC.md 7.3: the schedule warns and never blocks, so the warnings have to be somewhere
        # a session can be audited from afterwards rather than only in the preview.
        for warning in self.schedule.warnings():
            self.log("schedule_warning", severity="warning", detail=str(warning))
        if self.config.has_placeholder_text():
            self.log(
                "placeholder_participant_text",
                severity="warning",
                detail="participant wording is not approved wording (open item L4)",
            )
        if not self.garment.per_channel_pressure:
            self.log(
                "reduced_capability_device",
                severity="warning",
                detail=f"{self.garment.driver_name} cannot set per-channel pressure "
                f"(SPEC.md 12.4)",
            )
        if self.fit_preview_enabled:
            self.log(
                "fit_preview_enabled",
                severity="warning",
                detail="the experimenter can see participant ratings; this session is not "
                "blind in the sense Bilaga 1 3.3 describes (SPEC.md 11.1)",
            )

    def close(self, abort_reason: str = "") -> None:
        """Stop the garment, write the closing provenance, and flush. Safe to call twice."""
        if self.closed:
            return
        # SPEC.md 7.4 wants an actual end for every block, which includes one the session was
        # aborted out of. Closed here rather than at each abort path so it cannot be forgotten.
        if self._block is not None:
            self.end_block(aborted=bool(abort_reason))
        self.aborted_reason = abort_reason
        if self.garment.connected:
            self.garment.stop()
            self.garment.disconnect()
        self.audio.close()
        self.set_phase("session_end")
        if abort_reason:
            self.log("session_aborted", severity="warning", detail=abort_reason)
        self.log("session_ended")
        # A session that ended before a setup procedure recorded its keys still writes them,
        # empty and ahead of the closing keys, so the file keeps DATA_SCHEMA.md's key order.
        if self.stop_rehearsal_ran is None:
            self.files.write_session(
                {"stop_rehearsal_ran": "", "stop_rehearsal_press_detected": ""}
            )
        if self.masking_confirmed is None:
            self.files.write_session(
                {
                    "white_noise_level_dbfs": "",
                    "masking_confirmed": "",
                    "masking_attempts": "",
                    "earplugs_used": "",
                }
            )
        self.files.write_session(
            {
                "sensitisation_start_iso": self.clock.sensitisation_start_iso or "",
                "session_end_iso": self.clock.wall_iso(),
                "abort_reason": abort_reason,
                # Known only at the end: a re-run can happen at any of the three time points.
                "fit_preview_reruns": self.fit_preview_reruns,
                "intervention_emergency_stops": self.intervention_emergency_stops,
                "intervention_recalibrations": self.intervention_recalibrations,
            }
        )
        self.files.close()
        self.closed = True

    # -- setup results -----------------------------------------------------------------

    def record_masking(
        self, level_dbfs: float, confirmed: bool, attempts: int, earplugs_used: bool
    ) -> None:
        """The masking check's outcome (SPEC.md 10.7), written once, when the check ends."""
        self.white_noise_level_dbfs = level_dbfs
        self.masking_confirmed = confirmed
        self.masking_attempts = attempts
        self.earplugs_used = earplugs_used
        self.files.write_session(
            {
                "white_noise_level_dbfs": level_dbfs,
                "masking_confirmed": confirmed,
                "masking_attempts": attempts,
                "earplugs_used": earplugs_used,
            }
        )

    def record_stop_rehearsal(self, press_detected: bool) -> None:
        """That the rehearsal ran and whether the press was detected (SPEC.md 10.9)."""
        self.stop_rehearsal_ran = True
        self.stop_rehearsal_press_detected = press_detected
        self.files.write_session(
            {"stop_rehearsal_ran": True, "stop_rehearsal_press_detected": press_detected}
        )

    # -- provenance --------------------------------------------------------------------

    def _earlier_experimenters(self) -> set[str]:
        return earlier_experimenters(
            self.data_folder, self.participant_code, self.files.path("session")
        )

    def _hardware_used(self) -> dict:
        hardware = self.config.hardware
        screens, audio = hardware["screens"], hardware["audio"]
        responder = hardware["responder"]

        def screen(index: int | None) -> object:
            return SHARED_SCREEN if index is None else index

        def device(name: str | None) -> str:
            return DEFAULT_DEVICE if name is None else name

        return {
            "participant_screen": screen(screens["participant_screen_index"]),
            "experimenter_screen": screen(screens["experimenter_screen_index"]),
            "participant_audio_device": device(audio["participant_device"]),
            "experimenter_audio_device": device(audio["experimenter_device"]),
            "garment_port": hardware["garment"]["prototype"]["port"] or "",
            "participant_input": responder["participant_input"],
            "key_source": responder["key_source"],
            # Absent for a session named on the command line, which runs as hardware.yaml says.
            "hardware_changed": hardware.get("changed_at_launch", ""),
        }

    def _provenance(
        self,
        room_temperature_c: float | None,
        relative_humidity_pct: float | None,
        redcap_session_form_completed: bool,
    ) -> dict:
        base = provenance.base()
        filaments = self.config.filaments["filaments"]
        capabilities = self.garment.capabilities()
        earlier = self._earlier_experimenters()
        return {
            **base,
            "participant_code": self.participant_code,
            "session_number": self.session_number,
            "condition": self._condition,
            "limb": self.limb,
            "experimenter_initials": self.experimenter_initials,
            "experimenter_changed": bool(earlier and self.experimenter_initials not in earlier),
            "participant_language": self.config.participant_language,
            "experimenter_language": self.config.experimenter_language,
            "rng_seed": self.rng_seed,
            "allocation_file": str(self.allocation_path),
            "allocation_sha256": hash_files([self.allocation_path]),
            "schedule_file": str(self.config.config_dir / "schedule.yaml"),
            "schedule_sha256": hash_files([self.config.config_dir / "schedule.yaml"]),
            "config_sha256": self.config.sha256,
            "pattern_folder": str(self.pattern_folder),
            "pattern_sha256": hash_files(
                sorted(p for p in self.pattern_folder.iterdir() if p.is_file())
            ),
            "pattern_names": ";".join(sorted(self.patterns)),
            "garment_driver": self.garment.driver_name,
            "garment_capabilities": ";".join(
                f"{k}={v}" for k, v in sorted(capabilities.items())
            ),
            "reduced_capability_device": not capabilities["per_channel_pressure"],
            # A session run with the preview on is not blind in the sense Bilaga 1 3.3
            # describes, so analysis must be able to tell it apart (SPEC.md 11.1).
            "fit_preview_enabled": self.fit_preview_enabled,
            "filament_calibration_date": self.config.filaments.get("weighing_date") or "",
            "filaments_measured": all(f["force_measured_mn"] is not None for f in filaments),
            "slope_prior_vas_per_log10": self.config.study1["pinprick"][
                "slope_prior_vas_per_log10"
            ],
            # What `rating_cue_iso` means in this file, so it is never read the old way
            # (CLAUDE.md engineering lesson 10): absent before 20 Oct 2026, when it was 9 s
            # after the stimulus.
            "rating_cue_at": RATING_CUE_AT_DELIVERY_PRESS,
            "room_temperature_c": room_temperature_c,
            "relative_humidity_pct": relative_humidity_pct,
            # SPEC.md 1.2: the questionnaires are in REDCap, and the software records only
            # that the per-visit session form was completed, as the experimenter says it was.
            "redcap_session_form_completed": redcap_session_form_completed,
            # The masking and stop-rehearsal keys are not here: they are measured in setup and
            # written when each procedure ends (`record_masking`, `record_stop_rehearsal`). A
            # session closed before then gets them empty from `DataFileCollection.close`.
            "data_folder": str(self.data_folder.resolve()),
            "cloud_sync_warning": self.cloud_sync_warning,
            "unresolved_open_items": ";".join(
                item.number for item in self.config.unresolved
            ),
            "resumed_from_session_file": self.resumed_from,
            # `run_session.py --clock-speed` promises this is recorded: an accelerated run's
            # files look like a session's, and this is what tells them apart.
            "clock_speed": self.clock.speed,
            "demo": self.demo,
            # What it ran on (docs/LOG.md N7.F12e3), so a session on hardware other than the
            # lab's -- a laptop's own screen and speakers, the keyboard for the remote -- is
            # identifiable.
            **self._hardware_used(),
            "session_start_iso": self.session_start_iso,
        }
