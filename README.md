![ONVIF Proxy Logo](./logo.png)

# ONVIF Proxy - PTZ Enabler for TAPO Cameras

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-blue)](https://www.python.org)
[![Docker Support](https://img.shields.io/badge/Docker-Supported-2496ED?logo=docker)](https://www.docker.com)
[![Frigate Integration](https://img.shields.io/badge/Frigate-Compatible-FF6B35)](https://frigate.video)
[![ONVIF Standard](https://img.shields.io/badge/ONVIF-Compliant-00A0DF)](https://www.onvif.org)

## 🎯 Overview

**ONVIF Proxy** is a solution that empowers TAPO C210 and C211 cameras with complete **PTZ (Pan-Tilt-Zoom)** support for seamless integration with [Frigate's](https://frigate.video) autotracking feature.

### 🔴 The Problem

TAPO C210/C211 cameras expose limited ONVIF PTZ capabilities through their native implementation:
- **Incomplete ONVIF Support**: The cameras don't fully implement ONVIF PTZ standards
- **No Diagonal Movement**: Pan and tilt often execute sequentially, not simultaneously
- **FOV Inconsistency**: Limited field-of-view (FOV) calculations for proper autotracking
- **Frigate Incompatibility**: Frigate's autotracking expects full ONVIF PTZ compliance, which TAPO cameras can't provide natively

### ✅ The Solution

ONVIF Proxy acts as an **intelligent middleware** that:
1. **Emulates complete ONVIF PTZ support** with proper diagonal movement capability
2. **Calibrates FOV calculations** based on actual camera motion characteristics
3. **Translates Frigate's PTZ commands** into TAPO-compatible ONVIF requests
4. **Provides web-based calibration tools** for precise motor speed and rotation measurements
5. **Enables true autotracking** by making TAPO cameras appear as standard ONVIF PTZ devices

## 🏗️ Architecture

```mermaid
flowchart LR
    Frigate["Frigate<br/>Autotracking + video"] -->|"ONVIF SOAP / PTZ"| Proxy["ONVIF FOV Proxy<br/>FastAPI + Uvicorn<br/>one endpoint per camera"]
    Camera["TAPO camera<br/>ONVIF / PTZ"] -->|"RTSP video"| Frigate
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

- ✨ **Full ONVIF PTZ Emulation** - Complete PTZ protocol support for Frigate autotracking
- 📊 **Automatic FOV Calibration** - Web interface to calibrate pan/tilt speeds and field of view
- 🔒 **Secure Authentication** - WS-Security SOAP authentication with credential protection
- 🐳 **Docker Ready** - Pre-configured Docker & Docker Compose setup
- 🔧 **Sequential Axis Support** - Handles cameras that can't move pan and tilt simultaneously
- 📡 **Real-time PTZ Status** - Mirrors camera position from GetStatus commands
- 🌐 **Multi-Camera Support** - Configure and manage multiple TAPO cameras

## 📋 Requirements

- **Docker** & **Docker Compose** (recommended)
  - OR Python 3.8+ with required packages
- **TAPO C210/C211** camera with ONVIF support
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

2. Edit `cameras.yaml` with your camera details:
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
    go2rtc_webrtc_host: "192.168.1.10"  # Optional: Frigate's LAN IP
    go2rtc_webrtc_port: 8555
```

3. Start the proxy:
```bash
docker compose up -d
```

The proxy will be available at:
- ONVIF PTZ endpoint: `http://localhost:8210/onvif/service` (for C210)
- Web calibration UI: `http://localhost:8210/calibration`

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
python onvif_fov_proxy.py
```

If Python reports `ModuleNotFoundError` for a declared package such as `httpx`,
install requirements using the same interpreter that runs the proxy:
`python -m pip install -r requirements.txt`.

## ⚙️ Configuration

### Optical Calibration (Advanced)

For more precise results using a fixed reference point:

1. Move the camera to 8+ different positions
2. Mark the same fixed distant point in each frame
3. The system calculates exact FOV and rotation angles
4. Results are displayed but don't auto-update the config

## 🎮 Using with Frigate

### Configure PTZ Camera in Frigate

Edit your `frigate/config.yml`:

```yaml
cameras:
  bedroom:
    ffmpeg:
      inputs:
        - path: rtsp://camera-user:password@192.168.1.100/stream/profile/0
          roles:
            - detect
            - record
    
    # PTZ Configuration pointing to the ONVIF Proxy
    ptz:
      autotrack:
        enabled: true
        track_threshold: 0.5
      
      # Point to the ONVIF Proxy instead of the camera directly
      onvif:
        host: onvif-proxy  # or your proxy IP/hostname
        port: 8210         # Port configured in docker-compose
        user: camera_user  # Your TAPO camera credentials
        password: camera_password
```

### Enable Autotracking

Once configured, Frigate will:
1. Detect moving objects
2. Calculate where in the image the object appears
3. Send ONVIF PTZ commands to the proxy
4. The proxy translates and sends calibrated commands to your TAPO camera
5. The camera moves to keep the object centered

### Quick Verification - Test Before Deep Calibration

**🚀 Good news**: The default values in `cameras.yaml` often work out-of-the-box! Try them first before spending time on detailed calibration.

#### Step 1: Test Basic PTZ Response

1. Start the proxy: `docker compose up -d`
2. Reconfigure Frigate with the ONVIF proxy endpoint
3. In Frigate's web interface, you should see a **PTZ crosshair icon** next to the camera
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
       pan_seconds: 1.7    # Increase if panning too fast, decrease if too slow
       tilt_seconds: 1.7   # Increase if tilting too fast, decrease if too slow
   ```

2. **Restart the proxy** - Apply changes immediately:
   ```bash
   docker compose restart onvif-fov-proxy
   ```

3. **Test again** - Click the same object in Frigate and observe the result

4. **Iterate** - Repeat steps 1-3 until satisfied (usually 1-3 attempts)

**💡 Pro tip**: Change values in **0.1 second increments** for fine adjustments. The current calibration is visible in the proxy logs if needed.

## ⚙️ Calibrating Pan/Tilt Speed

Each camera needs precise calibration to provide accurate autotracking:

1. **Open the web calibration interface**: `http://localhost:8210/calibration`
   The live view uses the configured go2rtc stream over WebRTC; click the video
   to move that point toward the center. Before/after movement comparisons use
   `snapshot_url`.
2. **Manual Calibration**:
   - Send a single-axis movement for 0.5 seconds
   - Measure what fraction of the video width/height the camera panned/tilted
   - Use the formula: `seconds_per_fov = movement_seconds / fov_fraction`

3. **Update `cameras.yaml`**:
```yaml
cameras:
  c210:
    pan_seconds: 1.7   # Adjust based on calibration
    tilt_seconds: 1.7  # Adjust based on calibration
    speed: 0.8
```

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

The resulting camera entry contains:

```yaml
ptz_limits:
  pan_min: -0.5
  pan_max: 0.5
  tilt_min: -0.3
  tilt_max: 0.4
```

These are optional, absolute ONVIF coordinates from the camera's generic
pan/tilt position space; omit `ptz_limits` to retain the previous behavior.
Keep the camera and profile fixed when capturing and using them. With limits
enabled, FOV movements require calibrated scales and reliable generic ONVIF
`GetStatus` positions:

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
   `cameras.yaml` and applies it immediately. FOV requests are rejected until
   both scales are available.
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

`pan_seconds`, `tilt_seconds`, and `speed` remain the settings for the
continuous-move duration and velocity. ONVIF generic speed is normalized, not
position units per second, so those three values alone do not determine the
position units per FOV needed to calculate the saturation.

For each FOV request the proxy reads the current position and uses these scales
to saturate each requested axis before sending the normal timed
`ContinuousMove` and `Stop` commands. `sequential_axes` applies as before.
If the position or scales cannot be read, the movement is rejected. If an axis
starts outside its limits, movement further out is blocked, but movement toward
the permitted area is allowed even if it is too short to reach that area. Direct
`ContinuousMove`, `GotoPreset`, `GotoHomePosition` and
`GeoMove` commands are rejected because the proxy cannot bound them.
Signed ONVIF absolute moves that would require rewriting are also rejected.

**These are software limits, not physical stops:** saturation estimates the
destination from the calibration. Inaccurate scales, motor speed, delayed
`ContinuousMove`/`Stop` responses, motor inertia, or unreliable positions can
make the camera overshoot. The proxy cannot guarantee containment, including
when the camera starts outside the configured area.
They do not constrain other clients connecting directly to the camera. Do not
rely on them for safety or privacy; use native camera limits or physical measures.
Only one process should write the configuration at a time; stop external edits
while saving through the UI.

## 🧪 Testing & Diagnostics

### Probe Camera Capabilities

```bash
python3 calibrate_ptz.py \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  probe
```

### Test Pan/Tilt Movements

```bash
# Pan only
python3 calibrate_ptz.py \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  move --x -0.8 --y 0 --seconds 0.5

# Tilt only
python3 calibrate_ptz.py \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  move --x 0 --y -0.8 --seconds 0.5

# Diagonal movement
python3 calibrate_ptz.py \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  move --x -0.8 --y -0.8 --seconds 0.88
```

### FOV Verification

```bash
python3 calibrate_ptz.py \
  --url http://192.168.1.100:2020/onvif/service \
  --user camera_user \
  fov --camera c210 --x -0.03 --y -0.97
```

### Inside Docker

```bash
docker compose exec -it onvif-fov-proxy python /app/calibrate_ptz.py \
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
    Camera["📹 TAPO C210/C211<br/>Camera"]
    
    Frigate -->|Autotrack Event| FrigateAPI
    FrigateAPI -->|ONVIF Commands<br/>ContinuousMove, RelativeMove| Proxy
    
    Proxy -->|Calibrated Commands| Camera
    Camera -->|GetStatus, Capabilities| Proxy
    Proxy -->|Status Response| FrigateAPI
    
    WebUI["🌐 Web Calibration UI<br/>Snapshot & Control"]
    WebUI -->|Configure Motor Speeds| Proxy
    WebUI -->|GetStatus Queries| Camera
    Camera -->|JPEG Snapshots| WebUI
    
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

```yaml
cameras:
  c210:
    # Network Configuration
    proxy_port: 8210              # Port for this camera's ONVIF endpoint
    ip: "192.168.1.100"          # Camera IP address
    onvif_port: 2020             # TAPO ONVIF port (usually 2020)
    
    # Calibration Parameters (critical for autotracking accuracy)
    pan_seconds: 1.7             # Seconds to pan full field of view
    tilt_seconds: 1.7            # Seconds to tilt full field of view
    speed: 0.8                   # Motor speed multiplier (0.1-1.0)
    
    # Movement Behavior
    sequential_axes: false       # true = pan then tilt; false = simultaneous
    
    # Optional: Web Calibration Interface
    snapshot_url: "http://frigate.local:5000/api/c210/latest.jpg"
    go2rtc_url: "http://frigate.local:1984"  # go2rtc API reachable from the proxy
    go2rtc_stream: "c210"                     # Existing go2rtc stream name
    go2rtc_webrtc_host: "192.168.1.10"       # Optional extra UDP candidate, reachable by browser
    go2rtc_webrtc_port: 8555
    ptz_path: "/onvif/service"   # ONVIF service path on camera
```

Configure the stream in Frigate's go2rtc first. The proxy uses `go2rtc_url`
for WebRTC signaling; the browser connects to the WebRTC candidates advertised
by go2rtc. Set Frigate's `go2rtc.webrtc.candidates` and expose port 8555 TCP/UDP
as needed for the browser's network. Alternatively, `go2rtc_webrtc_host` may
specify the actual IP (not hostname) reachable by the browser and
`go2rtc_webrtc_port` its UDP port (default 8555); this adds a candidate without
changing Frigate. The browser must support the stream's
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
- Check calibration values are close to actual motor speeds
- Ensure Frigate can reach the proxy host and port
- Review proxy logs: `docker compose logs onvif-fov-proxy`

### Diagonal Movement Not Smooth

- Increase `pan_seconds` and `tilt_seconds` until diagonal motion looks natural
- Enable `sequential_axes: true` if simultaneous movement causes issues

### Web UI Snapshot Not Updating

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
- **[TAPO C210/C211 Specifications](https://www.tp-link.com)** - Camera hardware specs

## 🔒 Security Considerations

### ⚠️ Important Security Notes

1. **Authentication**: The proxy uses the same security token negotiated from Frigate
   - No need to configure TAPO camera credentials separately in the proxy
   - Frigate handles the WS-Security authentication with the camera
   - The proxy transparently forwards the authenticated requests
   - Credentials are only stored in Frigate's configuration

2. **Web Interface**: The calibration UI is **unauthenticated**
   - Restrict access to trusted networks only
   - Use a reverse proxy with authentication for remote access
   - Never expose directly to the internet

3. **Credentials Best Practices**:
   - Store credentials securely in Frigate's configuration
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
- **TAPO** - For accessible smart cameras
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

[⬆ Back to Top](#onvif-proxy---ptz-enabler-for-tapo-cameras)
