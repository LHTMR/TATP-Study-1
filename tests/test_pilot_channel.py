"""PILOTING ONLY: a pilot limited to sleeve channel 1 (`garment.pilot_only_channel`,
docs/LOG.md N7.F19h), for the prototype sleeve while its channels 2-5 leak.

With the setting at its default, null, nothing changes. Set to 1, no other channel can be
switched on, by a command or by a pattern; the touch calibration runs on channel 1 and skips
channel matching; the hardware page offers channel 1 alone; and a session is refused a pattern
folder that drives another channel. `config/patterns/pilot_channel1/` is the folder to use.
"""

from __future__ import annotations

import csv
import shutil
from types import SimpleNamespace

import pytest
import yaml
from PySide6.QtWidgets import QApplication
from virtual_participant import CLOCK_SPEED, EXAMPLES, Virtual, make_config

from tatp import config as cfg
from tatp import touchcal
from tatp.clock import Clock
from tatp.garment import patterns as pat
from tatp.garment.arduino_mosfet import ArduinoMosfetGarment
from tatp.garment.base import GarmentError, Limits
from tatp.garment.mock import MockGarment
from tatp.hardware_check import Detectors, HardwareCheckDialog
from tatp.procedure import Rig
from tatp.responder import Responder
from tatp.screenshots import sample_probe
from tatp.session import Session, SessionError
from tatp.ui.experimenter import ExperimenterWindow
from tatp.ui.participant import ParticipantWindow

PILOT = cfg.CONFIG_DIR / "patterns" / "pilot_channel1"
HANDSHAKE_REPLY = b"hello\r\n"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def loaded():
    return cfg.load("sv", "en")


def _pilot_hardware(hardware: dict, channel: int | None = 1) -> dict:
    return {**hardware, "garment": {**hardware["garment"], "pilot_only_channel": channel}}


def _pilot_config(config: cfg.Config, channel: int | None = 1) -> cfg.Config:
    return cfg.Config(**{**config.__dict__,
                         "hardware": _pilot_hardware(config.hardware, channel)})


def _mock(loaded, channel: int | None) -> MockGarment:
    hardware = _pilot_hardware(loaded.hardware, channel)
    garment = MockGarment(Limits.from_config(hardware), Clock(), hardware=hardware)
    garment.connect()
    return garment


def _rows(session, table):
    path = session.files.path(table)
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# -- the setting --------------------------------------------------------------------------


def test_the_setting_is_off_by_default(loaded):
    """The study's setting: every channel, and nothing here changes anything."""
    assert loaded.hardware["garment"]["pilot_only_channel"] is None
    assert _mock(loaded, None).channels() == (1, 2, 3, 4, 5)


def _load_with(tmp_path, edit):
    shutil.copytree(cfg.CONFIG_DIR, tmp_path / "config")
    path = tmp_path / "config" / "hardware.yaml"
    hardware = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(hardware["garment"])
    path.write_text(yaml.safe_dump(hardware, allow_unicode=True), encoding="utf-8")
    return cfg.load("en", "en", config_dir=tmp_path / "config")


@pytest.mark.parametrize("value", ("1", True, 0, -1, 1.0))
def test_a_setting_that_is_not_a_channel_number_is_refused(tmp_path, value):
    with pytest.raises(cfg.ConfigError, match="pilot_only_channel"):
        _load_with(tmp_path, lambda garment: garment.update(pilot_only_channel=value))


def test_a_missing_setting_is_refused(tmp_path):
    with pytest.raises(cfg.ConfigError, match="pilot_only_channel"):
        _load_with(tmp_path, lambda garment: garment.pop("pilot_only_channel"))


def test_a_setting_of_1_loads(tmp_path):
    loaded = _load_with(tmp_path, lambda garment: garment.update(pilot_only_channel=1))
    assert loaded.hardware["garment"]["pilot_only_channel"] == 1


def test_the_setting_is_refused_on_the_study_garment(loaded, monkeypatch):
    """Only the mock and the prototype are pilot rigs; the study garment never is."""
    monkeypatch.setattr(MockGarment, "pilot_rig", False)
    hardware = _pilot_hardware(loaded.hardware, 1)
    with pytest.raises(AssertionError, match="for piloting on the mock or the prototype"):
        MockGarment(Limits.from_config(hardware), Clock(), hardware=hardware)


def test_a_channel_the_garment_does_not_have_is_refused(loaded):
    hardware = _pilot_hardware(loaded.hardware, 6)
    with pytest.raises(AssertionError, match="is not one of"):
        MockGarment(Limits.from_config(hardware), Clock(), hardware=hardware)


# -- channels 2-5 refused -----------------------------------------------------------------


@pytest.mark.parametrize("channel", (2, 3, 4, 5))
def test_with_the_setting_at_1_channels_2_to_5_are_refused(loaded, channel):
    garment = _mock(loaded, 1)
    assert garment.channels() == (1,)
    with pytest.raises(GarmentError, match=f"channel {channel} is not one of"):
        garment.set_channel(channel, True)
    with pytest.raises(GarmentError, match=f"channel {channel} is not one of"):
        garment.set_pressure(channel, 10.0)
    garment.set_channel(1, True)
    assert garment.status()["channels_on"] == [1]


def test_with_the_setting_off_every_channel_still_works(loaded):
    garment = _mock(loaded, None)
    for channel in (1, 2, 3, 4, 5):
        garment.set_channel(channel, True)
    assert garment.status()["channels_on"] == [1, 2, 3, 4, 5]


def test_with_the_setting_at_1_a_pattern_driving_other_channels_is_refused(loaded):
    garment = _mock(loaded, 1)
    with pytest.raises(GarmentError, match="addresses channels"):
        garment.play_pattern(pat.load_folder(EXAMPLES)["sweep_03cms"])
    garment.play_pattern(pat.load_folder(PILOT)["sweep_03cms"])


class _Port:
    """The prototype's serial port: records what is written, answers the handshake."""

    def __init__(self, *args, **kwargs):
        self.lines: list[str] = []

    def reset_input_buffer(self):
        pass

    def write(self, data: bytes):
        self.lines.append(data.decode("ascii"))

    def flush(self):
        pass

    def readline(self) -> bytes:
        return HANDSHAKE_REPLY

    def close(self):
        pass


def test_the_prototype_at_1_only_ever_sends_channel_1s_bit(loaded, monkeypatch):
    """What the sleeve receives, which is the whole of what the driver does."""
    ports: list[_Port] = []

    def factory(*args, **kwargs):
        ports.append(_Port(*args, **kwargs))
        return ports[-1]

    monkeypatch.setattr(ArduinoMosfetGarment, "serial_factory", staticmethod(factory))
    monkeypatch.setattr("tatp.garment.arduino_mosfet.time.sleep", lambda s: None)
    hardware = _pilot_hardware(loaded.hardware, 1)
    garment = ArduinoMosfetGarment(Limits.from_config(hardware), Clock(), hardware=hardware)
    garment.connect()
    garment.set_channel(1, True)
    for channel in (2, 3, 4, 5):
        with pytest.raises(GarmentError):
            garment.set_channel(channel, True)
    with pytest.raises(GarmentError):
        garment.play_pattern(pat.load_folder(EXAMPLES)["static_sham"])
    garment.stop()
    garment.disconnect()
    bit = 1 << loaded.hardware["garment"]["prototype"]["channel_bits"][0]
    masks = {int(line.strip().removeprefix("setstate:"), 16)
             for line in ports[0].lines if line.startswith("setstate")}
    assert masks == {0, bit}


# -- the pilot pattern folder -------------------------------------------------------------


def test_the_pilot_folder_is_channel_1s_column_of_every_example_pattern(loaded):
    """Every pattern study1.yaml names, so a session finds them, each on channel 1 alone."""
    pilot, examples = pat.load_folder(PILOT), pat.load_folder(EXAMPLES)
    named = loaded.study1["patterns"]
    wanted = {*named["condition_pattern"].values(), *named["preference_candidates"],
              named["fixed_ct_pattern"]}
    assert wanted <= set(pilot)
    assert set(pilot) == set(examples)
    for name, pattern in pilot.items():
        example = examples[name]
        column = example.channel_ids.index(1)
        assert pattern.channel_ids == (1,), name
        assert pattern.rows == tuple((row[column],) for row in example.rows), name
        assert pattern.row_interval_ms == example.row_interval_ms, name
        assert pattern.loop == example.loop, name


def test_a_pilot_session_is_refused_a_folder_that_drives_other_channels(app, loaded, tmp_path):
    """Refused before it starts, rather than at the folder's first touch."""
    config = _pilot_config(make_config(loaded, tmp_path))
    with pytest.raises(SessionError, match="pilot_only_channel"):
        Session(config, "01", 1, "SM", EXAMPLES, clock=Clock(speed=CLOCK_SPEED), rng_seed=7)


# -- the touch calibration ----------------------------------------------------------------


def test_the_reference_channel_is_1_on_a_pilot_and_the_studys_otherwise(loaded):
    configured = loaded.study1["touch_calibration"]["reference_channel"]
    assert touchcal.reference_channel(loaded) == configured
    pilot = _pilot_config(loaded)
    assert touchcal.reference_channel(pilot) == 1
    assert {plan.channel for plan in touchcal.anchor_plans(pilot)} == {1}


def _pilot_rig(config: cfg.Config) -> Rig:
    session = Session(config, "01", 1, "SM", PILOT, clock=Clock(speed=CLOCK_SPEED),
                      rng_seed=7)
    session.start()
    participant = ParticipantWindow(config, Responder(config.hardware), session.clock)
    participant.resize(1280, 800)
    experimenter = ExperimenterWindow(config.experimenter_text, session.experimenter_view)
    return Rig(session, participant, experimenter)


def test_a_pilot_calibration_runs_on_channel_1_and_skips_channel_matching(app, loaded,
                                                                         tmp_path):
    config = _pilot_config(make_config(loaded, tmp_path))
    rig = _pilot_rig(config)
    try:
        session = rig.session
        virtual = Virtual(rig, touchcal.TouchCalibration(rig))
        trials, shown = [], []

        def seen(trial) -> None:
            trials.append(trial)
            shown.append(rig.participant.message.text)

        virtual.before_step = seen
        result = virtual.run()

        assert result.reference_channel == 1
        assert result.gains == {1: 1.0}
        screens = config.participant_text["screens"]
        assert screens["intro_match"] not in shown and screens["intro_compare"] not in shown
        assert screens["intro_pleasant"] in shown, "the steps after matching still run"
        assert not any(isinstance(t, (touchcal.MatchAdjustment, touchcal.Comparison))
                       for t in trials)

        adjust = _rows(session, "touchcal_adjust")
        assert adjust and {row["channel"] for row in adjust} == {"1"}
        assert "channel_match" not in {row["stage"] for row in adjust}
        assert not _rows(session, "touchcal_compare")
        (channel,) = _rows(session, "touchcal_channels")
        assert channel["channel"] == "1" and channel["reference_channel"] == "1"
        commanded = {row["channel"] for row in _rows(session, "garment") if row["channel"]}
        assert commanded == {"1"}, "no command to any channel but 1"
    finally:
        rig.session.close()


# -- the hardware page --------------------------------------------------------------------


def _detectors() -> Detectors:
    outputs = ["Speakers (Realtek(R) Audio), MME"]

    def probe(request, on_done):
        on_done(sample_probe(request, list(outputs), outputs[0], {}), "")

    connected = SimpleNamespace(screens=[(1280, 800), (1280, 800)], ports=["COM3"])
    return Detectors(lambda: list(connected.screens), lambda: list(connected.ports),
                     lambda: True, probe)


@pytest.mark.parametrize(("channel", "buttons"), ((None, [1, 2, 3, 4, 5]), (1, [1])))
def test_the_hardware_page_offers_channel_1_alone_on_a_pilot(app, loaded, channel, buttons):
    hardware = _pilot_hardware(loaded.hardware, channel)
    hardware["garment"]["driver"] = "mock"
    page = HardwareCheckDialog(loaded.experimenter_text, hardware, None, _detectors())
    page.show()
    try:
        assert sorted(page.channel_buttons) == buttons
        page.toggle_garment()
        assert page.garment.connected and page.garment.channels() == tuple(buttons)
        page.channel_buttons[1].setChecked(True)
        assert page.garment.status()["channels_on"] == [1]
    finally:
        page.reject()
