/* HUD coordinates and intrinsics are expressed as fractions of the video frame. */
class PTZOverlayRenderer {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.intrinsics = null;
    this.tilt = 0;
    this.pan = null;
    this.target = null;
  }

  setGeometry(intrinsics, tilt, pan) {
    this.intrinsics = intrinsics;
    this.tilt = tilt;
    this.pan = pan;
  }

  setTarget(x, y) {
    this.target = x == null || y == null ? null : {x, y};
  }

  pixelToPTZDelta(u, v) {
    const {fx, fy, cx, cy, k1, k2, k3} = this.intrinsics;
    const xd = (u - cx) / fx, yd = (cy - v) / fy;
    let x = xd, y = yd;
    for (let i = 0; i < 6; i++) {
      const r2 = x * x + y * y;
      const factor = 1 + r2 * (k1 + r2 * (k2 + r2 * k3));
      if (!Number.isFinite(factor) || factor <= 1e-8) return null;
      x = xd / factor; y = yd / factor;
    }
    const r2 = x * x + y * y;
    const factor = 1 + r2 * (k1 + r2 * (k2 + r2 * k3));
    if (![x, y, factor].every(Number.isFinite) || Math.hypot((x * factor - xd) * fx, (y * factor - yd) * fy) > 1e-5) return null;
    const dy = y * Math.cos(this.tilt) + Math.sin(this.tilt);
    const dz = Math.cos(this.tilt) - y * Math.sin(this.tilt);
    const pan = Math.atan2(x, dz);
    const elevation = Math.atan2(dy, Math.hypot(x, dz));
    return {pan, tilt: elevation - this.tilt, elevation};
  }

  sphericalToPixel(pan, elevation) {
    const {fx, fy, cx, cy, k1, k2, k3} = this.intrinsics;
    const vx = Math.cos(elevation) * Math.sin(pan);
    const vy = Math.sin(elevation);
    const vz = Math.cos(elevation) * Math.cos(pan);
    const y = vy * Math.cos(this.tilt) - vz * Math.sin(this.tilt);
    const z = vy * Math.sin(this.tilt) + vz * Math.cos(this.tilt);
    if (z <= 0.05) return null;
    const xn = vx / z, yn = y / z, r2 = xn * xn + yn * yn;
    const factor = 1 + r2 * (k1 + r2 * (k2 + r2 * k3));
    const u = cx + fx * xn * factor, v = cy - fy * yn * factor;
    return factor > 0 && Number.isFinite(u) && Number.isFinite(v) ? {u, v} : null;
  }

  curve(samples, at, color, width = 1.5, dash = []) {
    const ctx = this.ctx;
    ctx.save(); ctx.strokeStyle = color; ctx.lineWidth = width; ctx.setLineDash(dash); ctx.beginPath();
    let drawing = false;
    for (let i = 0; i <= samples; i++) {
      const [pan, elevation] = at(i / samples);
      const p = this.sphericalToPixel(pan, elevation);
      if (!p || p.u < -0.25 || p.u > 1.25 || p.v < -0.25 || p.v > 1.25) { drawing = false; continue; }
      const x = p.u * this.width, y = p.v * this.height;
      if (drawing) ctx.lineTo(x, y); else { ctx.moveTo(x, y); drawing = true; }
    }
    ctx.stroke(); ctx.restore();
  }

  render() {
    const canvas = this.canvas, ctx = this.ctx;
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height || !this.intrinsics) return;
    const scale = window.devicePixelRatio || 1;
    const w = Math.round(rect.width * scale), h = Math.round(rect.height * scale);
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    this.width = rect.width; this.height = rect.height;
    ctx.setTransform(scale, 0, 0, scale, 0, 0); ctx.clearRect(0, 0, rect.width, rect.height);
    ctx.font = "12px monospace"; ctx.textBaseline = "middle";
    const deg = Math.PI / 180, {hfov_degrees: hfov, vfov_degrees: vfov, cx, cy} = this.intrinsics;
    const tiltDeg = this.tilt / deg, halfPan = hfov * 0.65 * deg;
    const horizon = "rgba(0,230,118,0.95)", panColor = "rgba(0,176,255,0.95)", ladder = "rgba(255,255,255,0.8)";

    this.curve(80, t => [0, this.tilt + (t - 0.5) * vfov * 1.4 * deg], "rgba(255,255,255,0.55)", 1, [4, 4]);
    const minElev = Math.floor((tiltDeg - vfov * 0.75) / 5) * 5;
    const maxElev = Math.ceil((tiltDeg + vfov * 0.75) / 5) * 5;
    for (let elevation = minElev; elevation <= maxElev; elevation += 5) {
      if (elevation < -90 || elevation > 90) continue;
      const angle = elevation * deg, major = elevation % 10 === 0;
      if (elevation === 0) {
        this.curve(100, t => [(t * 2 - 1) * halfPan, 0], horizon, 2);
        const p = this.sphericalToPixel(0, 0);
        if (p && p.v >= 0 && p.v <= 1) { ctx.fillStyle = horizon; ctx.fillText("HORIZONTE 0°", p.u * rect.width + 10, p.v * rect.height - 10); }
      } else {
        const offset = 6 * deg, tick = (major ? 4.5 : 2.2) * deg;
        for (const side of [-1, 1]) this.curve(16, t => [side * (offset + t * tick), angle], ladder, major ? 1.5 : 1);
        const p = this.sphericalToPixel(offset + tick + 0.015, angle);
        if (major && p && p.u >= 0 && p.u <= 1 && p.v >= 0 && p.v <= 1) {
          ctx.fillStyle = ladder; ctx.fillText(`${elevation > 0 ? "+" : ""}${elevation}°`, p.u * rect.width, p.v * rect.height);
        }
      }
    }
    this.curve(100, t => [(t * 2 - 1) * halfPan, this.tilt], panColor, 2,
               Math.abs(this.tilt) < 1e-8 ? [7, 7] : []);
    const maxPan = Math.floor(hfov * 0.55 / 10) * 10;
    for (let angle = -maxPan; angle <= maxPan; angle += 10) {
      if (!angle) continue;
      const p = this.sphericalToPixel(angle * deg, this.tilt);
      if (!p || p.u < 0 || p.u > 1 || p.v < 0 || p.v > 1) continue;
      ctx.fillStyle = panColor; ctx.beginPath(); ctx.arc(p.u * rect.width, p.v * rect.height, 2.5, 0, 2 * Math.PI); ctx.fill();
      ctx.fillText(`${angle > 0 ? "+" : ""}${angle}°`, p.u * rect.width - 12, p.v * rect.height + 14);
    }

    if (this.target) {
      const delta = this.pixelToPTZDelta(this.target.x, this.target.y);
      if (delta) {
        this.curve(50, t => [delta.pan * (1 - t), delta.elevation], "rgba(255,193,7,0.95)", 2.5);
        this.curve(40, t => [0, delta.elevation - delta.tilt * t], "rgba(255,82,82,0.95)", 2.5);
        const mid = this.sphericalToPixel(0, delta.elevation);
        ctx.fillStyle = "#ffc107"; ctx.beginPath(); ctx.arc(this.target.x * rect.width, this.target.y * rect.height, 5, 0, 2 * Math.PI); ctx.fill();
        if (mid) { ctx.fillStyle = "#ff5252"; ctx.beginPath(); ctx.arc(mid.u * rect.width, mid.v * rect.height, 4, 0, 2 * Math.PI); ctx.fill(); }
        ctx.fillStyle = "white";
        ctx.fillText(`ΔPan ${ (delta.pan / deg).toFixed(1) }° · ΔTilt ${ (delta.tilt / deg).toFixed(1) }°`,
                     Math.max(4, Math.min(rect.width - 190, this.target.x * rect.width + 10)),
                     Math.max(12, this.target.y * rect.height - 10));
      }
    }
    ctx.strokeStyle = "white"; ctx.lineWidth = 1.5; ctx.beginPath();
    ctx.moveTo(cx * rect.width - 14, cy * rect.height); ctx.lineTo(cx * rect.width + 14, cy * rect.height);
    ctx.moveTo(cx * rect.width, cy * rect.height - 14); ctx.lineTo(cx * rect.width, cy * rect.height + 14); ctx.stroke();
    ctx.fillStyle = "white";
    ctx.fillText(`PAN ref. ${this.pan === null ? "—" : (this.pan / deg).toFixed(1) + "°"} · TILT ${tiltDeg.toFixed(1)}°`, 16, 24);
  }
}
