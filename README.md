# rpi_visual_stimuli

Headless Raspberry Pi visual-stimulus protocols for:

- retinotopic mapping
- orientation drifting gratings

The repository preserves the laboratory framebuffer workflow:

- direct `rpg` presentation without X11, pygame, PsychoPy, or OpenCV windows
- 1280 x 720 framebuffer at configured 60 Hz
- 16-bit RPG output
- white photodiode patch during stimuli and black patch during gray
- software request and return timestamps around `screen.display_raw()`
- photodiode as physical display-onset ground truth
- optional GPIO pulse output
- `/mnt/hd/<session_id>/` session directories
- planned-sequence CSV, event-log CSV, metadata JSON, and copied cache manifest
- optional remote face-camera recording and fetch
- safe cleanup on interruption or failure

`vstim_natural` remains a separate repository and is not imported at runtime here.

## Installation

Install Python dependencies:

```bash
# Raspberry Pi runtime environment
python3 -m pip install -r requirements.txt

# Development machine or when running pytest
python3 -m pip install -r requirements-dev.txt
```

System tools required on the Pi:

- `ffmpeg`
- `rsync`
- `ssh`

Install the SjulsonLab `rpg` package separately on the Raspberry Pi. It is intentionally not listed from PyPI in this repository because the laboratory install source may not be published there.

## Configuration

Shared hardware settings live in `config/system_config.json`.

The current physical calibration is for the Desview OL7 active area: 15.50 cm wide by 8.72 cm high. The approximate eye-to-screen-center distance is 16.0 cm. Viewer orientation is assumed centered and orthogonal, not independently measured.

The 1280 x 720 framebuffer preserves the OL7 16:9 aspect ratio at 60 Hz while keeping raw-file and RAM requirements substantially below 1920 x 1080. The approximate full-screen coverage under the assumed geometry is 51.7 degrees horizontally by 30.5 degrees vertically, or about -25.8 to +25.8 degrees azimuth and -15.3 to +15.3 degrees elevation. These are analysis estimates, not renderer limits.

You can override the configuration path with:

```bash
python3 run_drifting_gratings.py --system-config /path/to/config.json
python3 run_retinotopy.py --system-config /path/to/config.json
```

## Running

Normal interactive entrypoints:

```bash
python3 run_drifting_gratings.py
python3 run_retinotopy.py
```

Camera selection options:

- `--camera`: enable camera recording without asking
- `--no-camera`: disable camera recording without asking
- no flag: prompt with `Record face camera? [Y/n]:`

The camera-enabled path shows gray with a black photodiode patch before the synchronous camera start command is issued. `REC` is anchored to the controller-side camera-start confirmation monotonic timestamp, while request and confirmation timestamps are both retained. REC elapsed time freezes at the confirmed camera stop before settling, transfer, hashing, FFmpeg, FFprobe, or remote cleanup. The photodiode signal is the physical timing ground truth; software request/return timestamps are logged for reference only.

After a camera-backed run, `Stop camera recording and fetch files now? [Y/n]:` defaults to yes. Enter `n` only if you intentionally want to leave the camera running for manual cleanup.

Camera archival is intentionally conservative. Start verification requires the remote acquisition process, a session-owned H264 file, and measurable H264 growth. Stop reports success only after the acquisition process is confirmed gone. Fetch records an exact remote H264 manifest with byte sizes and SHA256 values, uses resumable non-destructive `rsync` (`--partial --append-verify`), and verifies every local raw file before any remote cleanup.

Conversion writes `*.mp4.part`, has a bounded FFmpeg timeout, and atomically publishes the final MP4 only after strict FFprobe validation (video stream, codec, dimensions, finite positive duration, and frame rate). Existing MP4 files are validated before reuse. Local H264 files are retained. Remote deletion is exact-manifest-path-only and is authorized by a fresh raw/hash/MP4 verification immediately before cleanup; `--keep-source-files` retains verified remote raws by explicit choice and does not skip verification.

Each session writes `video/video_manifest.json` with transfer, raw-integrity, conversion, FFprobe, cleanup, and `camera_data_secured` fields. `--keep-source-files` persists a retention request through the split `fetch --skip-conversion` then `convert` workflow; verified intentional retention is reported as `retained_by_choice`, not as a cleanup error. Standalone `convert --keep-source-files` is also supported, and a saved retention request cannot be silently cleared by omitting the flag later. Repeated `fetch` after successful cleanup is local-only and revalidates the saved manifest and MP4. Standalone `convert` also revalidates current H264 data and can finish pending cleanup safely. Unexpected EOF during `remote_camera_control.py preview` stops the preview and reports an abnormal-input error instead of treating EOF as confirmation.

## Default Protocol Durations

The setup summary now reports the exact planned duration for the selected sequence before you confirm the run. Camera-enabled values below assume the default 3 minute prestim baseline and exclude camera stop/fetch/convert work after the visual protocol ends.

### Drifting Gratings

| Default setting | Value |
| --- | --- |
| Orientations | 8 |
| Trials per orientation | 80 |
| Total trials | 640 |
| Stimulus duration per trial | 0.5 sec |
| ITI duration per trial | 0.7 to 1.2 sec |
| Initial gray | 3 sec |
| Final gray | 3 sec |

| Planned duration | Time |
| --- | --- |
| Minimum visual protocol duration | 12 min 54 sec |
| Expected visual protocol duration | 15 min 34 sec |
| Maximum visual protocol duration | 18 min 14 sec |
| Expected camera-start-to-protocol-end duration with 3 min baseline | 18 min 31 sec |

### Retinotopy

| Mode | Total sweeps | Visual protocol duration | Camera-start-to-protocol-end duration with 3 min baseline |
| --- | --- | --- | --- |
| 2 directions | 40 | 16 min 46 sec | 19 min 43 sec |
| 4 directions | 80 | 33 min 26 sec | 36 min 23 sec |

## Runtime And Progress Display

Before `Start this session`, the setup summary prints the exact planned sequence duration. Camera-enabled runs also print a nominal camera-start-to-protocol-end duration; that value excludes cleanup/transfer and can be extended if raw loading keeps the prestim gray on-screen longer than requested.

Immediately before playback starts, the runner prints:

- the planned stimulation or sweep-sequence duration
- the final gray duration
- the expected time until protocol completion
- the estimated local completion timestamp

During playback, the console uses a throttled operator status line:

```text
REC 00:12:35 | TASK 320/640 (50.0%) | orientation=90.0 | planned remaining 00:07:47 | finish ~14:52:10
```

The ETA uses the exact planned suffix duration, includes the final gray epoch, and excludes camera stop/fetch/convert work. Updates happen only after a full stimulus+ITI epoch for drifting gratings or a full sweep+gray epoch for retinotopy. TTY output is throttled to about 1 second; non-TTY output is a sparse 30-second heartbeat. RPG `display_raw()` calls are blocking, so status output is best-effort at safe software/RPG boundaries and never uses a background thread or shortened raw. No heartbeat is written to the event CSV. The photodiode/DAQ remains the physical display-timing ground truth.

During camera prestimulus baseline, the status line reports `REC`, baseline remaining, gray remaining/satisfied state, and any early-start override. After a camera stop is confirmed, REC is frozen and transfer/conversion status is reported separately.

## Cache And Sessions

Persistent caches are stored under `/mnt/hd/vstim_cache/`.

Session outputs are stored under `/mnt/hd/<session_id>/` and include:

- `<session_id>_planned_sequence.csv`
- `<session_id>_event_log.csv`
- `<session_id>_metadata.json`
- `<session_id>_stimulus_manifest.json`
- `session_manifest.json`
- `video/`

Large persistent raw movies stay in the cache and are not copied into every session.

`<session_id>_stimulus_manifest.json` remains the cache/stimulus manifest used by analysis. `session_manifest.json` is the separate general session manifest and records protocol, output schema versions, final `session_status`, and relative paths to metadata, planned sequence, event log, stimulus manifest, and video manifest. `session_completed` is retained for compatibility and means that the visual protocol reached its intended end; `session_status` is the full session/archive outcome. A visual success with a user-left-running camera is therefore recorded as `stimulus_complete_camera_left_running`, not `complete`.

The harmonized operator flow is: validate mouse ID and optional notes; resolve protocol and camera settings; review the exact planned summary; confirm before session-folder creation or camera start; run PRE baseline and TASK at safe boundaries; show final gray; stop/fetch/convert the camera or print the explicit manual recovery command; then write one shared final `session_status` to both metadata and `session_manifest.json`.

## Modes

Both protocols support:

- `--preview-only`
- `--build-cache-only`
- `--dry-run`
- `--test`

`--preview-only` validates configuration, builds previews and trial plans, and reports the exact planned protocol duration together with memory and disk estimates without touching RPG or camera hardware.

If the configured persistent cache root is not writable on a development machine, preview artifacts are written under `.preview_cache/` in the repository instead.

`--build-cache-only` builds and validates the persistent cache without opening the screen.

`--dry-run` validates prompts, sequence planning, and intended commands without hardware side effects.

Retinotopy visual-angle analysis should use flat-screen geometry, for example `atan(offset / eye_screen_distance)`, rather than assuming one constant degrees-per-pixel value across the entire screen. The geometry assumptions are stored in each session's resolved system configuration.

For Box hardware RPG investigation, both protocols support `--test-rpg-return`. Use `python3 run_retinotopy.py --test --no-camera --test-rpg-return` or `python3 run_drifting_gratings.py --test --no-camera --test-rpg-return` to display one cached raw and print the bounded `display_raw()` return type, representation, and recognized timing fields. The drifting-gratings diagnostic automatically uses test-mode parameters, avoids session creation, and rejects `--camera`. These are hardware diagnostics and are not part of normal CI.

The event log keeps software request/return timestamps separate from RPG-reported performance fields. An interrupted blocking `display_raw()` call may have been physically presented without a completed event row; the photodiode remains the physical display-timing ground truth.

## Box 151 Hardware Timing

Retinotopy targets an RPG source-frame interval of about `66.7 ms` (15-Hz movement rate with four display refreshes per movement frame). Drifting gratings target about `16.7 ms` at a 60-Hz movie-frame rate. On Box 151, RPG `start_time` is integer-second Unix time; nanosecond software request/return timestamps are logged separately, and the photodiode remains the physical display-timing ground truth.

Use `scripts/box151_smoke_test.sh` for repeatable post-deployment compile, import, and CLI-help checks.

## Manual Camera Cleanup

If a run leaves the camera recording, the manual cleanup command is:

```bash
cd ~/rpi_visual_stimuli
python3 remote_camera_control.py stop-fetch
```

## Validation Notes

Before animal use, follow the staged checklist in `docs/HARDWARE_VALIDATION.md`, especially:

- verify gray-with-black-patch retention after a one-frame raw
- verify retinotopy geometry and reverse-direction correctness
- verify drifting-grating orientation and drift sign
- verify RPG timing stability
- verify photodiode transitions
- verify synchronous camera start and baseline timing
