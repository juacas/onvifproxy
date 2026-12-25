"""Perspective/radial projection for a sequential pan-then-tilt head."""

import math


def validate_spherical_config(cfg):
    if not isinstance(cfg, dict):
        raise ValueError("spherical_ptz debe ser un mapa con la calibración óptica y de tilt.")
    def number(key, default=None):
        value = cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"spherical_ptz.{key} debe ser un número finito.")
        return float(value)

    pixel_intrinsics = any(key in cfg for key in ("image_width", "image_height", "fx", "fy"))
    if pixel_intrinsics:
        width, height, fx, fy = (number(key) for key in ("image_width", "image_height", "fx", "fy"))
        if min(width, height, fx, fy) <= 0:
            raise ValueError("La resolución y las distancias focales deben ser positivas.")
        cx, cy = number("cx_pixels", width / 2) / width, number("cy_pixels", height / 2) / height
        hfov, vfov = (math.degrees(2 * math.atan(d / (2 * f))) for d, f in ((width, fx), (height, fy)))
    else:
        hfov, vfov = number("hfov_degrees"), number("vfov_degrees")
        cx, cy = number("cx", 0.5), number("cy", 0.5)
        fx = fy = width = height = None
    result = {"hfov_degrees": hfov, "vfov_degrees": vfov, "cx": cx, "cy": cy,
              "tilt_zero_position": number("tilt_zero_position"),
              "tilt_degrees_per_unit": number("tilt_degrees_per_unit")}
    for key in ("hfov_degrees", "vfov_degrees"):
        if not 0 < result[key] < 180:
            raise ValueError(f"spherical_ptz.{key} debe estar entre 0 y 180 grados.")
    if result["tilt_degrees_per_unit"] == 0:
        raise ValueError("spherical_ptz.tilt_degrees_per_unit no puede ser cero.")
    for key, default in (("k1", 0), ("k2", 0),
                         ("k3", 0), ("settle_seconds", 0.3), ("grid_step_degrees", 10)):
        result[key] = number(key, default)
    if pixel_intrinsics:
        result["fx_normalized"], result["fy_normalized"] = fx / width, fy / height
    result["tilt_invert"] = cfg.get("tilt_invert", False)
    if not isinstance(result["tilt_invert"], bool):
        raise ValueError("spherical_ptz.tilt_invert debe ser booleano.")
    result["position_source"] = cfg.get("position_source", "native")
    if result["position_source"] not in ("native", "estimated"):
        raise ValueError("spherical_ptz.position_source debe ser native o estimated.")
    result["grid_tilt_zero_position"] = number(
        "grid_tilt_zero_position", result["tilt_zero_position"])
    result["grid_tilt_degrees_per_unit"] = number(
        "grid_tilt_degrees_per_unit", result["tilt_degrees_per_unit"])
    result["grid_tilt_scale_mode"] = cfg.get("grid_tilt_scale_mode", "fixed")
    if result["grid_tilt_scale_mode"] not in ("fixed", "fov"):
        raise ValueError("spherical_ptz.grid_tilt_scale_mode debe ser fixed o fov.")
    if result["grid_tilt_scale_mode"] == "fov":
        result["grid_tilt_degrees_per_unit"] = result["vfov_degrees"] * (-1 if result["tilt_invert"] else 1)
    if result["grid_tilt_degrees_per_unit"] == 0:
        raise ValueError("spherical_ptz.grid_tilt_degrees_per_unit no puede ser cero.")
    if not 0 <= result["cx"] <= 1 or not 0 <= result["cy"] <= 1:
        raise ValueError("spherical_ptz.cx y cy deben estar entre 0 y 1.")
    if not 0 <= result["settle_seconds"] <= 10 or not 1 <= result["grid_step_degrees"] <= 90:
        raise ValueError("spherical_ptz requiere settle_seconds entre 0 y 10 y grid_step_degrees entre 1 y 90.")
    return result


def tilt_radians(cfg, position):
    angle = math.radians((position - cfg["tilt_zero_position"]) * cfg["tilt_degrees_per_unit"])
    if not math.isfinite(angle) or not -math.pi / 2 < angle < math.pi / 2:
        raise ValueError("La inclinación calculada debe estar entre -90 y 90 grados; revisa el horizonte y la escala de tilt.")
    return angle


def focal_lengths(cfg):
    return (cfg.get("fx_normalized", 0.5 / math.tan(math.radians(cfg["hfov_degrees"]) / 2)),
            cfg.get("fy_normalized", 0.5 / math.tan(math.radians(cfg["vfov_degrees"]) / 2)))


def radial_factor(cfg, radius2):
    return 1 + radius2 * (cfg["k1"] + radius2 * (cfg["k2"] + radius2 * cfg["k3"]))


def unproject(cfg, u, v, tilt):
    fx, fy = focal_lengths(cfg)
    xd, yd = (u - cfg["cx"]) / fx, (cfg["cy"] - v) / fy
    x, y = xd, yd
    for _ in range(6):
        factor = radial_factor(cfg, x * x + y * y)
        if not math.isfinite(factor) or factor <= 1e-8:
            raise ValueError("Distorsión radial inválida para el punto solicitado.")
        x, y = xd / factor, yd / factor
    factor = radial_factor(cfg, x*x + y*y)
    if not all(math.isfinite(z) for z in (x, y, factor)) or math.hypot((x * factor - xd) * fx, (y * factor - yd) * fy) > 1e-5:
        raise ValueError("La corrección de distorsión radial no converge.")
    dx, dy, dz = x, y * math.cos(tilt) + math.sin(tilt), math.cos(tilt) - y * math.sin(tilt)
    pan = math.atan2(dx, dz)
    target_tilt = math.atan2(dy, math.hypot(dx, dz))
    return pan, target_tilt - tilt


def project(cfg, pan, elevation, tilt):
    vx = math.cos(elevation) * math.sin(pan)
    vy = math.sin(elevation)
    vz = math.cos(elevation) * math.cos(pan)
    cy = vy * math.cos(tilt) - vz * math.sin(tilt)
    cz = vy * math.sin(tilt) + vz * math.cos(tilt)
    if cz <= 0.05:
        return None
    x, y = vx / cz, cy / cz
    factor = radial_factor(cfg, x*x + y*y)
    fx, fy = focal_lengths(cfg)
    u, v = cfg["cx"] + fx * x * factor, cfg["cy"] - fy * y * factor
    if not all(math.isfinite(z) for z in (u, v)) or factor <= 0:
        return None
    return u, v


def grid(cfg, tilt, pan=0.0):
    step = math.radians(cfg["grid_step_degrees"])
    hfov, vfov = (math.radians(cfg[key]) for key in ("hfov_degrees", "vfov_degrees"))
    # Sampling near the visible area avoids drawing across the rear hemisphere.
    lower, upper = max(-math.pi/2, tilt-vfov), min(math.pi/2, tilt+vfov)
    elevations = {tilt, 0.0}
    elevations.update(i * step for i in range(math.ceil(lower / step), math.floor(upper / step) + 1))
    pans = {0.0}
    pans.update(i * step - pan for i in range(math.ceil((pan - hfov) / step),
                                               math.floor((pan + hfov) / step) + 1))
    lines = []
    for kind, values in (("elevation", sorted(elevations)), ("pan", sorted(pans))):
        for value in values:
            points = []
            for i in range(121):
                pan = -hfov + 2 * hfov * i / 120 if kind == "elevation" else value
                elevation = value if kind == "elevation" else lower + (upper - lower) * i / 120
                point = project(cfg, pan, elevation, tilt)
                # Break paths across invisible or far-offscreen samples.
                if point is None or any(abs(z) > 8 for z in point):
                    if len(points) > 1:
                        lines.append({"kind": kind, "angle": value, "points": points})
                    points = []
                else:
                    points.append(point)
            if len(points) > 1:
                lines.append({"kind": kind, "angle": value, "points": points})
    return lines
