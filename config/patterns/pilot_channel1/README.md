# Pilot patterns: channel 1 only

**PILOTING ONLY** (`docs/LOG.md` N7.F19h). For piloting on the prototype sleeve while its
channels 2–5 leak. Never for a study session: the study's patterns and settings are unchanged.

Use this folder together with `garment.pilot_only_channel: 1` in `config/hardware.yaml`.
With the setting on, a session refuses any pattern folder that drives another channel, and
with it off (`null`) these patterns are ordinary one-channel patterns.

Each pattern is channel 1's column of the same-named pattern in `../examples/`, with the same
row interval and looping, so the session finds every pattern `study1.yaml` names. One channel
cannot move along the arm, so the three sweeps are channel 1 pulsing at three rhythms, and
`static_sham` is channel 1 held on.

| Pattern | Channel 1 on | then off | Cycle |
|---|---|---|---|
| `sweep_01cms` | 3.0 s | 6.0 s | 9.0 s |
| `sweep_03cms` | 1.0 s | 2.0 s | 3.0 s |
| `sweep_20cms` | 0.15 s | 0.3 s | 0.45 s |
| `static_sham` | always | — | — |
