# Tuning CarCheck with LoopTrial

[简体中文](CARCHECK.md) · **English** · [Firmware and controls](https://github.com/yuheng-null/CarCheck) · [CLI and MCP](CLI.md)

Check the wheels and camera on the car first. Workbench, CLI and MCP can share a single connection. You can watch the signals, fetch a stop image, archive a completed drive or tune nine parameters while parked. **Start, jog, stop and Flash save require the physical controls.** Cancelling a transfer only stops the host from collecting data.

![A synthetic CC1 session with the edge and center markers selected by the firmware](media/carcheck.en.png)

The port, motion, pixels and timing in the screenshot are synthetic. Check physical buttons, camera timing, radio performance and driving on your own hardware.

## Review a run without a board

Follow the [installation guide](../README.en.md) for 0.3.0. In PowerShell with the virtual environment activated, run the following commands.

```powershell
$guide = (looptrial resources | ConvertFrom-Json).installed_guide
looptrial review (Join-Path $guide 'evidence\carcheck')
```

The [sample recording](../evidence/carcheck/README.md) used the production C protocol handler over a pipe. The drive used `parameters.speed` of 65. After stopping we set speed to 85, then retrieved the earlier recording. Its `device_state.values.speed` therefore reads 85. Offline review needs no serial port.

## Connect a board running CarCheck

Check that your board runs **F407VE CC1/1** firmware. The **F103 Blue Pill** binaries on the LoopTrial release page serve a separate LT1 demo. Never flash those files to the F407.

| Interface | Example URI | Access |
| --- | --- | --- |
| USART1, PA9 TX and PA10 RX, 115200 8N1 | `car://COM7` or `car:///dev/ttyUSB0` | Read. Temporary tuning while parked on `4 LINK` |
| USART3, PC10 TX and PC11 RX, 9600 8N1 | `car://COM7?baud=9600` | Read only |
| Compatible GATT UART bridge on USART3 | `car://ble/BD-BT26` or `car://ble/BD-BT26?write=ffe2` | Read only |

Check 3.3 V logic levels, cross TX/RX and connect common ground. Check for an existing bridge on the board before attaching a second output. An SWD link alone does not carry CC1. Remove trailing wires before putting the car on the ground. For an untethered drive, keep power on after stopping and attach the serial bridge before downloading. A reset, power loss or the next drive replaces the RAM recording.

```powershell
$env:LOOPTRIAL_HOME = Join-Path $PWD 'lab'
looptrial devices
looptrial describe car://COM7
looptrial read car://COM7
looptrial studio
```

Replace COM7 with the actual port. The discovery list contains candidates. Select the matching URI in the workbench. Use the same `LOOPTRIAL_HOME` for subsequent CLI and MCP calls. Inspect `diagnostics` for cumulative encoder counts, frames, capture errors, fps, vision processing time, threshold, contrast and measured near/far widths. The widths in `panel` are the calibration settings. The board state and interface determine whether `writable` is true.

## Change one parameter per experiment

1. Lift both wheels to verify their direction individually. Check image orientation and run `3 ALIGN` on a straight. Use `6 ROLL` on a level surface to measure one metre. The nominal straight setpoint in mm/s is `speed × 10000 / counts_per_m`. Each unit of `speed` represents 0.1 encoder count per 10 ms. Above 4000 counts/m, calibration rescales the factory wheel P, I and feed-forward settings together. A manual deviation in any of these three preserves the group. Read back after calibration.
2. Save a baseline. Use `capture` for a stationary signal check. Parked observations have no driving samples, so tracking and speed error targets cannot pass.
3. Park on `4 LINK` before applying a change through the wired port. Inspect `verified`. On timeout or a corrupt acknowledgement, check identity and read back first. The host never blindly repeats a CC1 write or restores an old value over a panel edit. Press the center button to exit LINK. Use `5 SAVE` on the board for persistence.
4. Keep the start position, direction and battery conditions comparable. Start, time and stop locally. Record conditions, tyre clearance, lap validity and external timing in the note. Retrieve the recording before the next start.

```powershell
looptrial run car://COM7 capture --condition samples=30 --condition period_ms=100
looptrial car-image car://COM7
# Choose a suitable value only after confirming the baseline and wheel scale
looptrial apply car://COM7 steer_p=9
looptrial writes car://COM7
# After a local drive, keep power on and wait until stationary
$r = looptrial run car://COM7 last_run --constraint fault:le:0 --note "A, clockwise" | ConvertFrom-Json
looptrial review $r.id
looptrial wave $r.id --start 0 --count 10
looptrial car-image car://COM7 --stopped | Set-Content -Encoding utf8 stop.json
```

You can also export the replay JSON from the workbench. The grayscale view retains every fourth row including all 25 analysis rows. The firmware sends left, right and center markers in red, green and yellow. Missing markers are hidden. Display rows are repeated. The right preview shows the threshold mask. JSON includes the incoming tracker state, output, 25 marker triples and all settings used for that image. Replay with CarCheck's `tools/replay.py`.

## Interpreting the results

- `last_run` holds a row every 100 ms plus the final stop sample, up to 180 seconds. `duration_s` measures the recorded interval. Time the finish separately. `fault=0` cannot certify a complete lap or tyre clearance.
- `error_p95` reports the 95th percentile of absolute tracking error in a 160-pixel reference image, across driving samples with guidance. Crossings are counted separately. `mae_l` and `mae_r` measure mean absolute wheel speed error during the drive. Sparse instantaneous deltas cannot provide reliable odometry.
- `imu=0` marks an unavailable gyro. Ignore its placeholder zero. `age` measures time since frame processing completed. It excludes upstream capture latency.
- `compare FIRST SECOND` checks device, action, conditions and panel setup, and rejects a duplicate download of the same recording. Check the actual course, direction, voltage and timing separately. A full wireless download can take minutes and can be cancelled.
- Agents may call `describe`, `read_parameters`, `car_image`, `run_experiment`, `review` and `compare`. Only `apply_parameters` modifies board parameters. An example `car_image` input is `{"uri":"car://COM7","stopped":true}`.
