<img src="./logo.png" alt="ONVIF Proxy Logo" width="300px">

# ONVIF Proxy for Cameras with Limited PTZ Support

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue)](https://www.python.org)
[![Docker Support](https://img.shields.io/badge/Docker-Supported-2496ED?logo=docker)](https://www.docker.com)
[![Frigate Integration](https://img.shields.io/badge/Frigate-Compatible-FF6B35)](https://frigate.video)
[![ONVIF PTZ](https://img.shields.io/badge/ONVIF-PTZ-00A0DF)](https://www.onvif.org)

## 🎯 Overview

ONVIF Proxy connects [Frigate](https://frigate.video) to pan/tilt cameras with limited
ONVIF implementations, including Tapo C210 and C211 and ONVIF-capable IMOU models.
Available operations depend on the camera model and firmware. The proxy uses
`ContinuousMove` and `Stop` to emulate relative pan/tilt in fractions of the
field of view (FOV). This supports click-to-center and supplies the FOV movement
Frigate uses for autotracking.
[IMOU Ranger 2 specifications](https://www.imou.com/my/product/specs/ranger2)

Cameras that handle a single axis at a time can run pan and tilt sequentially.
The proxy also normalizes the order of PTZ fields in ONVIF profile and
configuration responses so Frigate can read the advertised capabilities.

## Camera compatibility

The table lists models mentioned by this project and camera families supported by
its configuration. It describes proxy features, not a guarantee that every
hardware revision or firmware has been tested. [TP-Link lists ONVIF support for
the C210 and C211](https://www.tp-link.com/us/support/faq/2680/).

| Manufacturer | Model | Features added for Frigate | Features added for Home Assistant |
| --- | --- | --- | --- |
| TP-Link Tapo | C210 / C211 | Emulated relative FOV pan/tilt for click-to-center and autotracking; optional sequential axes, estimated movement status and PTZ limits. | No model-specific MQTT discovery or entities provided by the proxy. |
| IMOU | Ranger 2 and other ONVIF-capable PTZ models | Emulated relative FOV pan/tilt for click-to-center and autotracking; optional sequential axes, estimated movement status and PTZ limits. | With `camera_model: imou`, MQTT discovery can expose buttons and switches for white light, full-color light and speaker/alarm controls when advertised by the camera. |
| Dahua | ONVIF-capable PTZ models | Emulated relative FOV pan/tilt for click-to-center and autotracking; optional sequential axes, estimated movement status and PTZ limits. | With `camera_model: dahua`, MQTT discovery can expose buttons and switches for white light, full-color light and speaker/alarm controls when advertised by the camera. |
| Other manufacturers | ONVIF-capable PTZ models | The same generic FOV emulation, sequential axes, estimated movement status and optional PTZ limits may work. Model-specific compatibility is unverified. | No model-specific MQTT discovery or entities provided by the proxy. |

FOV emulation requires working ONVIF `ContinuousMove` and `Stop` commands and
camera-specific calibration. Autotracking also depends on Frigate's setup and a
usable `MoveStatus`; the proxy estimates missing or unknown status as described
[below](#movestatus-in-frigate). PTZ limits depend on suitable position data or
a configured reference preset. See [Home Assistant MQTT discovery](#home-assistant-mqtt-discovery)
for broker and camera credential requirements. MQTT controls require compatible
DVRIP capabilities; full-color light commands are experimental, and switch
states reflect the last accepted command rather than a verified physical state.
The project does not establish hardware or firmware test results for every row.

## 🏗️ Architecture

```mermaid
flowchart LR
    Frigate["Frigate<br/>Autotracking + video"] -->|"ONVIF SOAP / PTZ"| Proxy["ONVIF FOV Proxy<br/>FastAPI + Uvicorn<br/>one endpoint per camera"]
    Camera["PTZ camera<br/>ONVIF"] -->|"RTSP video"| Frigate
    Proxy -->|"forwarded and emulated ONVIF"| Camera
    Config[("cameras.yaml")] -->|"camera addresses and settings"| Proxy
    Proxy --- Math["fov_math.py<br/>FOV and movement"]
    Proxy --- Security["onvif_security.py<br/>WS-Security"]
    Browser["Browser"] -->|"calibration page and controls"| Proxy
    Proxy -->|"snapshot_url"| Snapshot["Snapshot source<br/>(e.g. Frigate)"]
    Proxy -->|"WebRTC signaling via go2rtc"| Go2RTC["go2rtc"]
```

The proxy serves each configured camera on its own port. Frigate sends PTZ/ONVIF
requests to that endpoint, and the proxy applies FOV handling before forwarding
requests to the camera. The browser-based calibration UI is served by the proxy.

## 🚀 Features

- Relative FOV movement and sequential pan/tilt
- WebRTC calibration view with ONVIF profile discovery, preset recall and a SOAP request and response viewer
- Position estimates relative to a preset for cameras with unreliable absolute coordinates
- Optional per-camera WS-Security token renewal and PTZ limits
- Separate ONVIF endpoints for multiple cameras

## 📋 Requirements

- Docker and Docker Compose, or Python 3.12 with the dependencies in `requirements.txt`
- An ONVIF camera with pan/tilt and working `ContinuousMove` and `Stop`
- **Network connectivity** between proxy host and camera
- **Frigate** (for autotracking feature)

### VS Code Dev Container

Open the repository in VS Code and select **Dev Containers: Reopen in Container**.
The development image includes Python 3.12, Git, and an SSH client. The container
creates `.venv` and installs `requirements.txt` automatically. If the repository
is already open in a container, select **Dev Containers: Rebuild Container** to
apply image changes.
Use the **ONVIFProxy: ejecutar onvif_fov_proxy.py** launch configuration to run
or debug the proxy. The container forwards ports 8210 and 8211.

## Project structure

Application code and the calibration page live in `app/`; automated tests live
in `test/`. Run the tests from the repository root with:

```bash
python -m unittest discover
```

## 🔗 Integration with Frigate

ONVIF Proxy acts as a transparent ONVIF PTZ endpoint for Frigate. See the [Frigate PTZ Documentation](https://docs.frigate.video/configuration/cameras/#ptz) for detailed integration instructions.

### Key Concepts from Frigate

- **Autotracking**: Automatic camera movement to follow detected objects
- **PTZ API**: RESTful interface for programmatic camera control
- **ONVIF Support**: Standard protocol for IP camera communication

## 📦 Installation & Setup

### Option 1: Docker Compose (Recommended)

1. Clone the repository:
```bash
git clone https://github.com/juacas/onvifproxy.git
cd onvifproxy
```

2. Edit `cameras.yaml` with the camera's ONVIF host, port and PTZ service path.
```yaml
cameras:
  c210:
    proxy_port: 8210
    ip: "192.168.1.100"      # Your C210 IP address
    onvif_port: 2020
    pan_seconds: 1.7          # Calibrate: seconds for full horizontal FOV
    tilt_seconds: 1.7         # Calibrate: seconds for full vertical FOV
    speed: 0.8                # Motor speed (0.1 to 1.0)
    sequential_axes: false    # Set to true if camera can't do diagonal moves
    snapshot_url: "http://frigate.local:5000/api/c210/latest.jpg"
    go2rtc_url: "http://frigate.local:1984"
    go2rtc_stream: "c210"
    go2rtc_webrtc_host: "frigate.local"  # Optional: Frigate's LAN host or IP
    go2rtc_webrtc_port: 8555
```

3. Create a local `secrets.yaml` before starting Docker Compose. Use
   `cameras: {}` if all cameras use Frigate's forwarded authentication.
```bash
docker compose up -d
```

The proxy will be available at:
- ONVIF PTZ endpoint: `http://localhost:8210/onvif/service` (for C210)
- Web calibration UI: `http://localhost:8210/calibration`

At startup the proxy checks the TCP connection to each configured camera's
ONVIF host and port in parallel, and reports the result in its logs. An
unreachable camera does not prevent the proxy from starting. A successful TCP
connection does not verify ONVIF authentication or camera capabilities.

The Docker healthcheck verifies that every configured proxy port responds to
`GET /health`. It checks the proxy process, not ongoing camera connectivity;
inspect the startup logs to diagnose camera connection failures:

```bash
docker compose logs onvifproxy
docker inspect --format '{{.State.Health.Status}}' onvifproxy
```

Docker reports an unhealthy container but does not automatically restart it.
Rebuild the image with `docker compose up -d --build` after changing the
Dockerfile. A Compose dependency on `service_healthy` can wait for the proxy,
but it does not guarantee that the cameras are reachable or ONVIF-ready.

### Option 2: Manual Python Installation

```bash
# Create and activate an isolated environment
python3 -m venv .venv
source .venv/bin/activate

# Install all declared dependencies into that environment
python -m pip install -r requirements.txt

# Configure your cameras
# Edit cameras.yaml with your camera details

# Run the proxy
python -m app.onvif_fov_proxy
```

If Python reports `ModuleNotFoundError` for a declared package such as `httpx`,
install requirements using the same interpreter that runs the proxy:
`python -m pip install -r requirements.txt`.

## 🎮 Using with Frigate

### Configure PTZ Camera in Frigate

Under the existing camera entry in `frigate/config.yml`, configure `onvif`
with the proxy address and the camera's ONVIF account.

```yaml
cameras:
  bedroom:
    onvif:
      host: onvif-fov-proxy
      port: 8210
      user: camera_user
      password: camera_password
      # profile: profile_1  # Optional token or name from GetProfiles
```

### Enable Autotracking

Once manual PTZ and click-to-center work, follow Frigate's autotracking setup for
the camera. Configure a required zone and a return preset under
`onvif.autotracking`. On cameras with unreliable absolute position, the same
preset can serve as the reference for the proxy's position estimate.
[Frigate autotracking configuration](https://docs.frigate.video/configuration/autotracking/)

### Quick Verification - Test Before Deep Calibration

**🚀 Good news**: The default values in `cameras.yaml` often work out-of-the-box! Try them first before spending time on detailed calibration.

#### Step 1: Test Basic PTZ Response

1. Start the proxy: `docker compose up -d`
2. Reconfigure Frigate with the ONVIF proxy endpoint
3. Check that Frigate lists `pt-r-fov` for the camera, then enable the crosshair in the single-camera live view
4. **Click anywhere in the video stream** on a specific object
5. Observe if the camera moves towards the clicked position

#### Step 2: Verify Centering

- If the clicked object appears roughly **in the center of the view** after the camera moves, calibration is **already good enough** for practical use!
- Minor off-center positioning is acceptable for autotracking

#### Step 3: Fine-Tune by Trial and Error (If Needed)

If the camera overshoots or undershoots:

1. **Edit `cameras.yaml`** - Adjust calibration values:
   ```yaml
   cameras:
     c210:
       pan_seconds: 1.7    # Decrease if pan overshoots, increase if it undershoots
       tilt_seconds: 1.7   # Decrease if tilt overshoots, increase if it undershoots
   ```

2. **Restart the proxy** - Apply changes immediately:
   ```bash
   docker compose restart onvif-fov-proxy
   ```

3. **Test again** - Click the same object in Frigate and observe the result

4. **Iterate** - Repeat steps 1-3 until satisfied (usually 1-3 attempts)

**💡 Pro tip**: Change values in **0.1 second increments** for fine adjustments. The current calibration is visible in the proxy logs if needed.

## ONVIF PTZ commands

| Command | How the proxy handles it |
| --- | --- |
| `ContinuousMove` | Frigate's directional buttons send a pan/tilt velocity and then `Stop`. Without `ptz_limits`, the proxy forwards the request to the camera. With limits, it reads `GetStatus` and uses the signed FOV scales to cap the velocity and the time available before reaching an edge. It sends a pulse of up to 250 ms, shortened by the requested timeout and the available travel, and sends `Stop` at the end. An incoming `Stop` can interrupt the pulse or cancel a move while its position is still being checked. |
| `RelativeMove` | The proxy accepts normalized PanTilt translations from -1 to 1: a value of 1 moves half the horizontal or vertical field of view. It converts these to FOV fractions and emulates the movement with timed `ContinuousMove` and `Stop` commands. The response time to `ContinuousMove` counts toward the pulse; if the response arrives after the deadline, `Stop` is sent immediately. Camera startup and stop latency still affect the actual displacement. With limits, it checks the current position and reduces each requested displacement before moving. This also affects Frigate autotracking and other ONVIF clients. |
| `AbsoluteMove` | With a reference preset configured, the proxy treats the PanTilt target as FOV coordinates and emulates the displacement from the current estimate. If the estimate has no origin, the proxy recalls the preset and waits for `IDLE` first. Cameras using native coordinates receive the request directly, with clamping when PTZ limits are configured. |
| `GotoPreset` | With limits, the proxy requests `GetPresets` for the supplied profile using the incoming authentication. It forwards the recall if the camera supplies valid coordinates inside the configured range for that preset. The check covers the reported destination. |

After upgrading from a version that waited the full pulse duration after the camera's response, recheck `pan_seconds` and `tilt_seconds`: an earlier calibration may have absorbed that response delay.

When a camera reports native absolute positions and has `fov_absolute`, the
proxy checks the position before and after each emulated FOV movement. It waits
for stable readings, sends another `Stop` if the camera still reports moving,
and applies at most two corrections of at most 0.1 FOV per axis. It stops and
returns an error if position does not stabilize, `Stop` is not confirmed, the
error does not improve, or the remaining error exceeds the tolerance. The
check requires fresh ONVIF authentication: for forwarded WS-Security requests,
configure the camera's `onvif_password` in `secrets.yaml`. Estimated positions
are not used to verify themselves. Set `position_feedback: false` per camera
to disable the check.

`position_feedback_scale` contains signed native position units per FOV for
predicting the destination. The quick FOV measurement saves it separately from
`fov_absolute`, whose additional 1.5 safety factor is used for limits. With a
measured feedback scale the correction tolerance is 0.05 FOV. If it is absent,
the proxy uses the potentially conservative `fov_absolute` as an approximation
and a wider 0.20 FOV tolerance; recalibrate both axes to improve the target.
Motor speed, position reliability, backlash, latency and the FOV calibration
affect the result. A repeated `Stop` is not a guarantee against a physical
overrun if the camera or network does not respond.

With limits active, the proxy rejects `GotoHomePosition` and `GeoMove`.
It also rejects signed `RelativeMove` and `ContinuousMove` requests that
require emulation, and signed `AbsoluteMove` requests that require rewriting.

### Optional ONVIF credentials

For a camera that rejects reused ONVIF username tokens, add its exact camera
name and the password of the ONVIF account Frigate uses to `secrets.yaml`.

```yaml
cameras:
  nomi:
    onvif_password: "your-camera-password"
```

The included Docker Compose service mounts the file read-only. For a manual
installation, place it next to `cameras.yaml` or set `SECRETS_PATH`. The proxy
reads the file at startup. Cameras omitted from the file use Frigate's incoming
token. For listed cameras, the proxy validates that token with the camera before
generating fresh tokens for emulated moves and stops. Git and the Docker build
context exclude `secrets.yaml`.

### Estimated PTZ position

Set `position_reference_preset: pos1` under a camera in `cameras.yaml` to
track pan and tilt relative to the named preset. At startup the proxy uses the
ONVIF credentials in `secrets.yaml` to discover a PTZ profile, recall the named
preset and establish `(0, 0)` once the camera reports `IDLE`. If initialization
fails, the proxy logs the reason and the reference can also be recalled through
Frigate or **ONVIF → GotoPreset** in the calibration page. The proxy matches the
configured name against `GetPresets` for the selected ONVIF profile.
The calibration panel and ONVIF `GetStatus` report the estimate in fractions of
the full FOV. The proxy integrates the commanded speed and duration using
`pan_seconds`, `tilt_seconds` and `speed`. Each confirmed recall to the
reference resets both coordinates and corrects accumulated error.

The estimate lives in memory. Movements sent directly to the camera are outside
the proxy's history. A move whose displacement cannot be estimated, such as a
recall to another preset, clears the position until the reference is recalled.
The estimated coordinates use the preset as their origin. Capturing absolute
PTZ limits still requires native position coordinates.

An emulated `AbsoluteMove` accepts pan and tilt targets from −1 to 1 in FOV units.
With no current estimate, the proxy sends `GetPresets`, recalls the reference
with `GotoPreset` and waits for `GetStatus` to report `IDLE` before moving to the
requested coordinates.

## ⚙️ Calibrating Pan/Tilt Speed

### Spherical click-to-center model

Each camera can use `ptz_model: basic` (the default, preserving the existing
linear calculation) or `ptz_model: spherical`. The spherical model unprojects
the selected image point, corrects radial distortion and uses the camera's
current calibrated tilt to compute angular pan and tilt. It applies the same
calculation to the calibration video and ONVIF `RelativeMove`, executes pan
first and tilt second, and waits between axes. The calibration video displays
the resulting pan and elevation curves; it refreshes the current position
approximately every second while the grid and credentials are available,
including during movement. The result depends on the camera's position updates.
The canvas overlay shows the world horizon in green, the optical-center pan
trajectory in blue, the vertical tilt axis, and elevation marks every five
degrees. Hover over the video to preview the sequential pan and tilt paths;
the estimate is geometric and may differ from actual movement. The overlay
also works with `ptz_model: basic` when a `spherical_ptz` block is configured,
allowing the geometry to be inspected before enabling spherical movement. The
pan reading is relative to the configured or estimated position reference,
not a compass bearing.

The grid uses the same absolute position the proxy publishes: the camera's
native ONVIF position when available, or its estimate when
`position_reference_preset` is configured for unreliable native coordinates.
For an estimated position, first recall the configured reference preset. Move
the camera until the real horizon crosses the optical center and, once it is
stationary, press **Marcar horizonte actual** under the video. The saved horizon
uses the same coordinate space as the proxy's position. Native coordinates use
the configured `tilt_degrees_per_unit`; estimated coordinates use the current
vertical FOV and enable `grid_tilt_scale_mode: fov`. This does not change the
calibration or source used by the spherical movement model. If the estimate
becomes unknown, recall its reference preset. Estimates can drift with motor
timing, incorrect FOV or moves made outside the proxy.

Example structure (replace every calibration value with measurements for the
camera; these values are not defaults or recommendations):

```yaml
cameras:
  example:
    ip: "192.168.1.100"
    proxy_port: 8210
    ptz_model: spherical
    pan_seconds: 2.0
    tilt_seconds: 2.0
    speed: 0.8
    ptz_limits: {pan_min: -0.5, pan_max: 0.5, tilt_min: -0.5, tilt_max: 0.5}
    fov_absolute: {pan_units_per_fov: 0.3, tilt_units_per_fov: -0.2}
    spherical_ptz:
      hfov_degrees: 90
      vfov_degrees: 60
      tilt_zero_position: 0.1
      tilt_degrees_per_unit: -90
      cx: 0.5                 # optical center as fractions of image width/height
      cy: 0.5
      k1: 0.0
      k2: 0.0
      k3: 0.0
      tilt_invert: false      # invert the tilt motor command if required
      settle_seconds: 0.3     # pause after stopping pan, before starting tilt
      grid_step_degrees: 10
```

`tilt_zero_position` is the camera's native ONVIF tilt coordinate when its
optical axis is level. `tilt_degrees_per_unit` is the signed number of degrees
per native ONVIF coordinate unit. Measure both using a level reference and a
second known elevation; generic ONVIF coordinates are not automatically degrees.
The grid uses the same coordinates displayed by the calibration panel and
published by the proxy. The status under the video displays their source,
the tilt coordinate and the configured horizon coordinate. Pan meridians use
`fov_absolute.pan_units_per_fov` to track changes in native pan; without that
scale they remain relative to the center of the image.

If native positions are unreliable and `position_reference_preset` is set,
`spherical_ptz.position_source: estimated` explicitly switches the spherical
movement calculation to the proxy's estimated FOV coordinates. In that mode
`tilt_zero_position` is measured in estimated FOV units from the reference preset,
and `tilt_degrees_per_unit` is degrees per full vertical FOV; native values must
be recalibrated for those different units. The grid independently follows the
proxy position and disappears if an estimated reference is unknown. A stored
grid horizon from a different coordinate space is not reused as a native value.

The model requires current native `GetStatus` pan/tilt coordinates, calibrated
`ptz_limits` and signed `fov_absolute` scales. To validate a forwarded ONVIF
request and issue fresh authenticated queries and moves, configure that camera's
`onvif_password` in `secrets.yaml` as described below. Invalid or unavailable
calibration rejects the spherical move instead of silently falling back.

Alternatively provide pixel intrinsics `image_width`, `image_height`, `fx`,
`fy` and optionally `cx_pixels`, `cy_pixels` instead of FOV and fractional
`cx`, `cy`. The optics describe the current stream at a **fixed zoom**; update
the calibration when the optical zoom changes. This implementation does not
track zoom-dependent intrinsics automatically.

Motor durations still depend on calibrated `pan_seconds`, `tilt_seconds` and
`speed`, assuming motor angle is approximately linear in time and that these
times represent one angular FOV at that speed. The configured ONVIF position
scales convert the resulting angular FOV fractions for limit clamping. Motor
lag, nonlinear optics, unreliable coordinates or inaccurate calibration can
produce errors or overshoot: these software limits are not physical stops.
Use `ptz_model: basic` to select the original calculation explicitly.

### Calibrating motor speeds

1. Open `http://localhost:8210/calibration` on the camera's proxy port.
   Enter the ONVIF credentials, select **Detectar perfiles**, then select a
   profile with PTZ support. The video uses the configured go2rtc stream.
2. Move one axis at a time at the configured speed. Compare the change in
   framing to the requested fraction of the full FOV. A click at the edge
   requests half a FOV on that axis, and the midpoint between center and edge
   requests a quarter FOV. The calibration controls use ONVIF FOV coordinates:
   the center is 0 and the image edges are -1 and 1. The **Paso ONVIF FOV**
   field sets the step for the arrows; 0.4 is one fifth of the full view.
3. Use `seconds_per_fov = movement_seconds / observed_fov_fraction` to adjust
   `pan_seconds` or `tilt_seconds` in the YAML editor.
```yaml
cameras:
  c210:
    pan_seconds: 1.7   # Adjust based on calibration
    tilt_seconds: 1.7  # Adjust based on calibration
    speed: 0.8
```

The **ONVIF** tab displays the SOAP request, HTTP status and camera response.
Use `GetNodes` to inspect native PTZ spaces, `GetStatus` to inspect the camera's
own position, and `GetPresets` and `GotoPreset` to list and recall camera presets.

### PTZ movement limits

1. Rebuild and recreate the proxy after updating: `docker compose up -d --build --force-recreate`.
   The compose configuration mounts `cameras.yaml` writable so the web UI can save limits.
2. Disable autotracking, enter the ONVIF credentials and profile in the calibration UI,
   and wait for the camera to stop. Move to the bottom-left corner and press
   **BottomLeft**; move to the top-right corner and press **TopRight**.
3. Check both captured positions and press **Guardar límites**. Equal values fix
   an axis at that position; cameras with reversed axes are supported. The limits
   are saved together and applied immediately. To redefine a wider area, first
   use **Desactivar límites**.
4. In **Limits**, use **Probar BottomLeft** and **Probar TopRight** to move to
   the corresponding corners. Each negative saved FOV scale reverses the
   ends of its axis. When scales are absent, the presets use the standard
   axis directions. The tests require ONVIF `AbsoluteMove` support.

Enable **Modo Frigate** in **Controles PTZ** to test a `ContinuousMove` pulse
followed by `Stop`. The arrows request the same directional velocities as
Frigate. The video click continues to use the FOV movement.

The resulting camera entry contains:

```yaml
ptz_limits:
  pan_min: -0.5
  pan_max: 0.5
  tilt_min: -0.3
  tilt_max: 0.4
```

These optional limits are absolute ONVIF coordinates from the camera's generic
pan/tilt position space. Use the same camera and profile for capture and
playback. Both the bounded relative moves and the bounded manual pulses require
calibrated scales and reliable `GetStatus` positions.

When limits are configured, the proxy includes them as `PanTiltLimits` in PTZ
configurations returned by `GetProfile`, `GetProfiles`, `GetConfiguration`,
`GetConfigurations`, and `GetCompatibleConfigurations`. They replace any
camera-reported `PanTiltLimits` in those responses; the camera may impose its
own narrower physical or firmware limits. `GetConfigurationOptions` still
describes the camera's available coordinate spaces. Configure proxy limits in
the calibration UI or `cameras.yaml`; ONVIF configuration changes forwarded to
the camera do not change the proxy's limits.

### Measuring signed FOV scales

1. Disable autotracking and center the camera. Under **Medición rápida de
   escalas FOV**, choose a safe direction and measure each axis. Each confirmed
   pulse is 0.1 FOV at the configured speed and duration; the UI displays the
   ONVIF positions and measured displacement. **These pulses bypass PTZ limits**,
   and a delayed `Stop` can cause a much larger movement. Do not use them where
   an unexpected movement could cause harm or compromise privacy. The position
   panel shows the camera's own `MoveStatus`, which some devices report
   incorrectly. If you have visually verified the camera is stopped and its
   reported state is wrong, you can explicitly ignore it for measurement. Three
   position readings must still be stable before and after each pulse. After
   `Stop`, the proxy waits up to eight seconds for a changed, stable position;
   transient `GetStatus` connection errors are retried. Stable readings do not
   guarantee that the motor has stopped or that the camera has reported its
   final position. A failed measurement may still have moved the camera.
2. Optionally repeat in both directions. The UI retains the largest successful
   measurement per axis, multiplies it by an approximate safety factor of 1.5,
   and offers **Guardar escalas medidas**. Saving persists `fov_absolute` in
   `cameras.yaml` and applies it immediately. Bounded FOV and manual pan/tilt
   requests require both scales.
3. The measured scales include the sign of the position change, so a negative
   scale means positive movement decreases the reported coordinate. Recalibrate
   after changing camera, profile, zoom, timing, or speed, and test small
   movements cautiously.

The UI saves the following optional values, in reported ONVIF position units per
full FOV. The quick method estimates each as the observed position change
divided by 0.1:

```yaml
fov_absolute:
  pan_units_per_fov: -0.3  # Example only; sign follows the measured direction
  tilt_units_per_fov: 0.2
```

### How the proxy applies the limits

For each axis, the estimated destination is
`current position + requested FOV fraction × signed units_per_fov`. For
example, a pan of `+0.2` FOV with a scale of `-0.3` changes the estimated
ONVIF pan position by `-0.06`. The available travel toward the relevant
edge bounds the FOV fraction, then `pan_seconds` or `tilt_seconds` converts
that fraction to a motor pulse at the calibrated `speed`. Use
`sequential_axes: true` to execute pan and then tilt for FOV moves.

For manual pulses, the direction and signed scale determine which edge
applies. The proxy estimates the time to that edge at the calibrated motor
speed, even when the requested velocity is lower. It uses the shorter
available time when both axes can move. A blocked axis stays still. If an
axis starts outside the range, it can move toward the permitted area and
movement farther out is blocked. If the required position or scales are
unavailable, the proxy rejects the move.

**These are software limits, not physical stops:** saturation estimates the
destination from the calibration. Inaccurate scales, motor speed, delayed
`ContinuousMove`/`Stop` responses, motor inertia, or unreliable positions can
make the camera overshoot. The proxy cannot guarantee containment, including
when the camera starts outside the configured area.
They do not constrain other clients connecting directly to the camera. Do not
rely on them for safety or privacy; use native camera limits or physical measures.
Only one process should write the configuration at a time; stop external edits
while saving through the UI.

### MoveStatus in Frigate

Set `suppress_onvif_runtime_errors: true` on a camera to acknowledge failed
runtime PTZ commands to ONVIF clients with an operation-specific success response.
The proxy logs the underlying error; the response does not confirm that a move,
stop, or preset recall succeeded. It never bypasses PTZ limits or sends a move
when its position check fails. Status falls back to `MOVING` while the camera is
unreachable. This mode does not synthesize discovery/configuration data or mask
malformed XML; those can still return errors. It applies to RelativeMove,
AbsoluteMove, ContinuousMove, Stop, GotoPreset, GotoHomePosition, GeoMove, and GetStatus. Existing fallback
behavior for RelativeMove and GetStatus also applies when the flag is omitted.
Restart the proxy after changing the flag. On startup it resolves each camera
host and checks TCP connectivity, with one retry; a failed check is logged and
does not prevent startup.

For Frigate compatibility, an emulated `RelativeMove` that encounters an upstream
communication or execution error is acknowledged with `RelativeMoveResponse`
after a stop is attempted. This response does **not** confirm that the camera
moved or stopped: consult the proxy warnings for the actual failure. A relative
move fully blocked by PTZ limits, or too small after limiting, is acknowledged
without sending any movement. Invalid requests, authentication failures and
other rejected movements can still return SOAP faults.

If the camera's `GetStatus` is unavailable or invalid, the proxy temporarily
reports both axes as `MOVING` and omits the position until it can query the camera
again. When a reference-based position estimate is unknown, the proxy omits
PanTilt coordinates from a valid status response; recall the configured reference
preset to restore the estimate. Position-dependent controls remain unavailable
until the reference is restored.

Frigate autotracking checks that `GetServiceCapabilities` advertises
`MoveStatus` and polls `GetStatus` for valid `MOVING` and `IDLE` states.
It treats pan/tilt as stopped when pan/tilt reports `IDLE` and the zoom
state is either absent or `IDLE`. A status stuck at `MOVING` can stall
autotracking or Frigate's startup calibration. Basic directional control
uses `ContinuousMove` and `Stop` independently of that autotracking
check. [Frigate autotracking documentation](https://docs.frigate.video/configuration/autotracking/),
[Frigate PTZ implementation](https://github.com/blakeblackshear/frigate/blob/dev/frigate/ptz/onvif.py).

The ONVIF standard makes `MoveStatus` optional and defines `UNKNOWN` as
a possible state. A published test of one Tapo C220 (hardware 2.0, firmware
1.3.1 Build 260515) observed `UNKNOWN` both while moving and at rest, even
as its reported coordinates changed. The native values for the C210 and
C211 are unverified here. [ONVIF PTZ specification](https://www.onvif.org/onvif/specs/srv/ptz/ONVIF-PTZ-Service-Spec.pdf#page=17),
[Tapo C220 hardware test](https://zenn.dev/skrtk98/articles/tapo-c220-rtsp-onvif-survey).

The proxy advertises `MoveStatus=true` when it can rewrite the camera's
`GetServiceCapabilities` response. On a successful proxied `GetStatus`:

| Proxy state | MoveStatus returned to Frigate |
| --- | --- |
| The PTZ lock is held | Synthetic `PanTilt=MOVING`. |
| The PTZ lock is free and the camera reports `MOVING` or `IDLE` | The camera's pan/tilt state. |
| The camera reports `UNKNOWN` or omits pan/tilt status while the lock is free | The proxy estimates the state. It reports `MOVING` for 0.5 seconds after an acknowledged native move or a change in sampled positions greater than 0.002 ONVIF units on either axis. Otherwise it reports `IDLE`. |

This behavior applies with or without `ptz_limits`. A confirmed pan/tilt
`Stop` clears the estimate. The proxy preserves valid zoom states and
fills in `IDLE` when the camera omits zoom status or reports it as
`UNKNOWN`. The estimate uses the commands and positions the proxy sees.
Movement between position samples may go undetected. The calibration UI's
**Consultar posición** shows the effective status and shows the camera's
original status when it differs. **Ignorar MoveStatus** only affects the
local FOV measurement.

To inspect your camera's native response, run `status` against the
camera's own ONVIF endpoint using the same profile as Frigate. Run it at
rest, during a short controlled move, and after the camera stops. The command
prompts for the camera account password.

```bash
python3 -m app.calibrate_ptz \
  --url http://c210.local:2020/onvif/service \
  --user camera_user --profile profile_1 status
```

## 🧪 Testing & Diagnostics

### Probe Camera Capabilities

```bash
python3 -m app.calibrate_ptz \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  probe
```

### Test Pan/Tilt Movements

```bash
# Pan only
python3 -m app.calibrate_ptz \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  move --x -0.8 --y 0 --seconds 0.5

# Tilt only
python3 -m app.calibrate_ptz \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  move --x 0 --y -0.8 --seconds 0.5

# Diagonal movement
python3 -m app.calibrate_ptz \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  move --x -0.8 --y -0.8 --seconds 0.88
```

### FOV Verification

```bash
python3 -m app.calibrate_ptz \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  fov --camera c210 --x -0.03 --y -0.97
```

### Inside Docker

```bash
docker compose exec -it onvif-fov-proxy python -m app.calibrate_ptz \
  --url http://c210.local:2020/onvif/service \
  --user camera_user \
  probe
```

## 📊 System Architecture

```mermaid
graph TB
    Frigate["🎬 Frigate<br/>Video Analytics"]
    FrigateAPI["Frigate PTZ API"]
    Proxy["📡 ONVIF Proxy<br/>PTZ Emulator"]
    Camera["📹 ONVIF PTZ Camera"]

    Frigate -->|Autotrack Event| FrigateAPI
    FrigateAPI -->|ONVIF Commands<br/>ContinuousMove, RelativeMove| Proxy

    Proxy -->|Calibrated Commands| Camera
    Camera -->|GetStatus, Capabilities| Proxy
    Proxy -->|Status Response| FrigateAPI

    WebUI["🌐 Web Calibration UI<br/>Live Video & Control"]
    WebUI -->|Configure Motor Speeds| Proxy
    WebUI -->|GetStatus Queries| Camera
    Go2RTC -->|WebRTC| WebUI

    Config["⚙️ cameras.yaml<br/>Pan/Tilt Calibration"]
    Config -->|Motor Parameters| Proxy

    style Frigate fill:#FF6B35
    style Proxy fill:#0066CC
    style Camera fill:#FF9900
    style WebUI fill:#00CC99
    style FrigateAPI fill:#FF8855
    style Config fill:#666
```

## 📝 Configuration Reference

### cameras.yaml Structure

The calibration page includes an editor for the shared `cameras.yaml`. It
validates edits as you type and refreshes from disk when there are no unsaved
changes. **Guardar** writes the file and applies settings such as the active
PTZ limits and FOV scales. Restart the proxy after changing camera addresses,
ports or the position reference preset.

```yaml
cameras:
  c210:
    # Network Configuration
    proxy_port: 8210              # Port for this camera's ONVIF endpoint
    ip: "192.168.1.100"          # Camera IP address
    onvif_port: 2020             # Use the ONVIF port for this camera

    # Calibration Parameters (critical for autotracking accuracy)
    pan_seconds: 1.7             # Seconds to pan full field of view
    tilt_seconds: 1.7            # Seconds to tilt full field of view
    speed: 0.8                   # Motor speed multiplier (0.1-1.0)

    # Movement Behavior
    sequential_axes: false       # true = pan then tilt
    suppress_onvif_runtime_errors: false  # true = acknowledge unconfirmed runtime PTZ commands
    # position_reference_preset: pos1  # Optional for unreliable native positions

    # Optional: Web Calibration Interface
    snapshot_url: "http://frigate.local:5000/api/c210/latest.jpg"
    go2rtc_url: "http://frigate.local:1984"  # go2rtc API reachable from the proxy
    go2rtc_stream: "c210"                     # Existing go2rtc stream name
    go2rtc_webrtc_host: "frigate.local"      # Optional extra UDP candidate, reachable by browser
    go2rtc_webrtc_port: 8555
    ptz_path: "/onvif/service"   # ONVIF service path on camera
```

Configure the stream in Frigate's go2rtc first. The proxy uses `go2rtc_url`
for WebRTC signaling; the browser connects to the WebRTC candidates advertised
by go2rtc. Set Frigate's `go2rtc.webrtc.candidates` and expose port 8555 TCP/UDP
as needed for the browser's network. Alternatively, set `go2rtc_webrtc_host`
to a LAN IP or a hostname that resolves from the proxy container. The proxy
resolves names before sending the browser the numeric ICE candidate, preferring
IPv4 when both address families are available. The resolved IP must be reachable
from the browser on `go2rtc_webrtc_port` (UDP 8555 by default).
Alternatively, set `go2rtc_mse_url` per camera to the Frigate MSE WebSocket
URL, for example `wss://frigate.example/live/mse/api/ws?src=nomi`. The
calibration page then connects directly from the browser using MSE instead of
WebRTC. The browser must be able to reach Frigate and meet its authentication
requirements; an HTTPS calibration page requires `wss://`. MSE does not
transcode video: H.265 must be supported by the browser and operating system,
or the go2rtc stream must provide a compatible codec such as H.264. See the
[Frigate live view documentation](https://docs.frigate.video/configuration/live/).

The browser must support the stream's
video codec. No camera credentials are required in these settings. The
calibration interface has no authentication and belongs on a trusted network.

## 🛠️ Troubleshooting

### Camera Not Responding

1. **Verify network connectivity**:
   ```bash
   ping 192.168.1.100
   ```

2. **Check ONVIF port is open**:
   ```bash
   curl -i http://192.168.1.100:2020/onvif/service
   ```

3. **Test proxy connection**:
   ```bash
   curl -i http://localhost:8210/onvif/service
   ```

### Autotracking Not Working

- Verify camera responds to `probe` command
- Check `GET /api/<camera>/ptz/info` in Frigate. The `pt-r-fov` feature enables aiming by clicking the video.
- Check calibration values are close to actual motor speeds
- Ensure Frigate can reach the proxy host and port
- Review proxy logs: `docker compose logs onvif-fov-proxy`

### Diagonal Movement Not Smooth

- Increase `pan_seconds` and `tilt_seconds` until diagonal motion looks natural
- Enable `sequential_axes: true` if simultaneous movement causes issues

### Snapshot API Not Responding

- Verify `snapshot_url` is accessible from inside the Docker container
- Check Frigate snapshots endpoint is working: curl the `snapshot_url`
- Ensure camera credentials are correct

### Web UI Live View Not Working

- Check `go2rtc_url` is reachable from the proxy and `go2rtc_stream` exists.
- Check the advertised WebRTC candidates and port 8555 are reachable by the browser.
- Confirm the stream's video codec is supported by the browser, then reconnect.

## 📚 Detailed Documentation

- **[Calibration Guide](./README.md)** - Comprehensive calibration procedures
- **[Frigate Documentation](https://docs.frigate.video)** - Frigate autotracking setup
- **[ONVIF Standard](https://www.onvif.org)** - Official ONVIF protocol specification

## 🔒 Security Considerations

### ⚠️ Important Security Notes

1. **Authentication** uses Frigate's WS-Security token by default. Cameras with
   an entry in `secrets.yaml` use fresh tokens for emulated `RelativeMove` commands.

2. **Web Interface**: The calibration UI is **unauthenticated**
   - Restrict access to trusted networks only
   - Use a reverse proxy with authentication for remote access
   - Never expose directly to the internet

3. **Credentials Best Practices**:
   - Store credentials in Frigate's configuration and the private `secrets.yaml` for cameras that require token renewal
   - Never hardcode credentials in environment or docker-compose files
   - Use unique usernames/passwords for each camera
   - Enable firewall rules to restrict access to proxy and camera ports

4. **Network Isolation**:
   - Keep proxy and cameras on the same network segment
   - Use VPN for remote access
   - Implement rate limiting for ONVIF endpoints
   - Don't expose ONVIF ports to the internet

## 🤝 Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## ⭐ Acknowledgments

- **Frigate Project** - For the excellent open-source NVR system
- **ONVIF** - For the standardized IP camera protocol
- **Community Contributors** - For feedback and improvements

## 📞 Support

- **Issues**: [GitHub Issues](https://github.com/juacas/onvifproxy/issues)
- **Discussions**: [GitHub Discussions](https://github.com/juacas/onvifproxy/discussions)
- **Frigate Community**: [Frigate Discussions](https://discussions.frigate.video)

## 📈 Project Status

![Status](https://img.shields.io/badge/Status-Active-brightgreen)
![Last Updated](https://img.shields.io/badge/Last%20Updated-2026-blue)

---

**Made with ❤️ for the Frigate and Home Automation communities**

[⬆ Back to Top](#onvif-proxy-for-cameras-with-limited-ptz-support)
## Home Assistant MQTT discovery

For cameras with `camera_model: imou` or `dahua`, configure the broker in
`secrets.yaml` alongside the camera passwords:

```yaml
mqtt:
  host: mosquitto.local
  port: 1883
  user: mqtt-user
  password: mqtt-password
```

The proxy uses the `onvif_password` for the camera's native login and defaults
to the `admin` username. An `onvif_user` entry under that camera in
`secrets.yaml` selects another account. When the broker is configured, the proxy
publishes Home Assistant MQTT discovery buttons and switches for the supported
white-light and speaker controls. Switch state records the last command accepted
by the camera. It starts unknown and may differ from the physical output, since
some cameras do not report output status or switch outputs off automatically. It republishes discovery, availability and the last known command states every minute and after reconnecting. The buttons send local DVRIP commands. A successful response
confirms that the camera accepted the command, and the physical output may need
separate verification. FullcolorLight uses experimental `Type=3` commands whose
physical effect depends on the camera.
