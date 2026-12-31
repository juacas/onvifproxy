import asyncio
import base64
import hashlib
import io
import ipaddress
import logging
import math
import os
import re
import socket
import xml.etree.ElementTree as ET
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from xml.sax.saxutils import escape
from xml.dom import minidom
from xml.parsers.expat import ExpatError

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request, Response
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError as RoundTripYAMLError
from starlette.concurrency import run_in_threadpool

from app.fov_math import EstimatedPosition, calculate_fov_move, calculate_sequential_fov_moves
from app.spherical_ptz import validate_spherical_config, tilt_radians, unproject, focal_lengths, grid as spherical_grid
from app.onvif_security import WSSE, username_security
from app.dahua_camera import register_dahua_routes
from app.dahua_mqtt import DahuaMQTT, load_mqtt_config

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("onvif-fov-proxy")

CONFIG_PATH = os.getenv("CONFIG_PATH", "/opt/onvifproxy/config/cameras.yaml")
if CONFIG_PATH == "/opt/onvifproxy/config/cameras.yaml" and not Path(CONFIG_PATH).exists():
    CONFIG_PATH = str(Path(__file__).resolve().parent.parent / "cameras.yaml")
SOAP_NS = "http://www.w3.org/2003/05/soap-envelope"
SOAP11_NS = "http://schemas.xmlsoap.org/soap/envelope/"
DEVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
MEDIA_NS = "http://www.onvif.org/ver10/media/wsdl"
PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA_NS = "http://www.onvif.org/ver10/schema"
DEVICE_PATHS = ("/onvif/device_service", "/onvif/service")
ONVIF_MOVE_ELEMENTS = {"AbsoluteMove": "Position", "RelativeMove": "Translation"}
ONVIF_DIAGNOSTIC_OPERATIONS = {
    "GetDeviceInformation": DEVICE_NS,
    "GetServices": DEVICE_NS,
    "GetCapabilities": DEVICE_NS,
    "GetProfiles": MEDIA_NS,
    "GetServiceCapabilities": PTZ_NS,
    "GetNodes": PTZ_NS,
    "GetStatus": PTZ_NS,
    "GetPresets": PTZ_NS,
    "GotoPreset": PTZ_NS,
    **dict.fromkeys(ONVIF_MOVE_ELEMENTS, PTZ_NS),
}
PAN_TILT_POSITION_SPACE = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"
PAN_TILT_VELOCITY_SPACE = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"
FOV_TRANSLATION_SPACE = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationSpaceFov"
ESTIMATED_POSITION_SPACE = "urn:onvif-fov-proxy:reference-fov"
PTZ_CONFIGURATION_ORDER = (
    "Name", "UseCount", "NodeToken", "DefaultAbsolutePantTiltPositionSpace",
    "DefaultAbsoluteZoomPositionSpace", "DefaultRelativePanTiltTranslationSpace",
    "DefaultRelativeZoomTranslationSpace", "DefaultContinuousPanTiltVelocitySpace",
    "DefaultContinuousZoomVelocitySpace", "DefaultPTZSpeed", "DefaultPTZTimeout",
    "PanTiltLimits", "ZoomLimits", "Extension",
)
PTZ_SPACES_ORDER = (
    "AbsolutePanTiltPositionSpace", "AbsoluteZoomPositionSpace", "RelativePanTiltTranslationSpace",
    "RelativeZoomTranslationSpace", "ContinuousPanTiltVelocitySpace", "ContinuousZoomVelocitySpace",
    "PanTiltSpeedSpace", "ZoomSpeedSpace", "Extension",
)
MAX_MANUAL_PULSE_SECONDS = 0.25
FRIGATE_ARROW_SPEED = 0.5
RETRYABLE_INITIALIZATION_OPERATIONS = {
    "GetCapabilities", "GetServices", "GetDeviceInformation", "GetProfiles", "GetVideoSources",
    "GetServiceCapabilities", "GetConfigurations", "GetConfigurationOptions",
    "GetNodes", "GetPresets", "GetStatus",
}

CONTINUOUS_MOVE_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="{soap_namespace}"
            xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"
            xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Header>{security_header}</s:Header>
  <s:Body>
    <tptz:ContinuousMove>
      <tptz:ProfileToken>{profile_token}</tptz:ProfileToken>
      <tptz:Velocity>
        <tt:PanTilt x="{vx}" y="{vy}"/>
      </tptz:Velocity>
    </tptz:ContinuousMove>
  </s:Body>
</s:Envelope>"""

STOP_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="{soap_namespace}"
            xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">
  <s:Header>{security_header}</s:Header>
  <s:Body>
    <tptz:Stop>
      <tptz:ProfileToken>{profile_token}</tptz:ProfileToken>
      <tptz:PanTilt>true</tptz:PanTilt>
      <tptz:Zoom>false</tptz:Zoom>
    </tptz:Stop>
  </s:Body>
</s:Envelope>"""

RELATIVE_MOVE_RESPONSE = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">
  <s:Body>
    <tptz:RelativeMoveResponse/>
  </s:Body>
</s:Envelope>"""

GET_STATUS_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="{soap_namespace}"
            xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">
  <s:Header>{security_header}</s:Header>
  <s:Body><tptz:GetStatus><tptz:ProfileToken>{profile_token}</tptz:ProfileToken>
  </tptz:GetStatus></s:Body>
</s:Envelope>"""

class LimitError(Exception):
    pass


class MovementTooSmall(LimitError):
    pass


class MovementAtLimit(LimitError):
    pass


def validate_limits(limits):
    keys = ("pan_min", "pan_max", "tilt_min", "tilt_max")
    if not isinstance(limits, dict) or set(limits) != set(keys):
        raise ValueError("Se requieren los cuatro límites de pan y tilt.")
    if any(isinstance(limits[k], bool) or not isinstance(limits[k], (int, float))
           or not math.isfinite(limits[k]) or abs(limits[k]) > 1 for k in keys):
        raise ValueError("Los límites deben ser números finitos entre -1 y 1.")
    if limits["pan_min"] > limits["pan_max"] or limits["tilt_min"] > limits["tilt_max"]:
        raise ValueError("El mínimo no puede superar el máximo de cada eje.")
    return {key: float(limits[key]) for key in keys}


def configured_limits(cfg):
    if "ptz_limits" not in cfg:
        return None
    try:
        return validate_limits(cfg["ptz_limits"])
    except ValueError as exc:
        raise LimitError(f"Límites PTZ inválidos: {exc}") from exc


def validate_fov_absolute(value):
    keys = ("pan_units_per_fov", "tilt_units_per_fov")
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("Configura pan_units_per_fov y tilt_units_per_fov.")
    if any(isinstance(value[k], bool) or not isinstance(value[k], (int, float))
           or not math.isfinite(value[k]) or value[k] == 0 for k in keys):
        raise ValueError("Las escalas FOV deben ser números finitos distintos de cero.")
    return {key: float(value[key]) for key in keys}


@contextmanager
def locked_config_file(mode):
    with open(CONFIG_PATH, mode, encoding="utf-8") as file:
        if os.name == "nt":
            import msvcrt

            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_LOCK if "+" in mode else msvcrt.LK_RLCK, 1)
        else:
            import fcntl

            fcntl.flock(file.fileno(), fcntl.LOCK_EX if "+" in mode else fcntl.LOCK_SH)
        yield file


def write_config(file, original, content):
    try:
        file.seek(0)
        file.write(content)
        file.truncate()
        file.flush()
        os.fsync(file.fileno())
    except OSError:
        file.seek(0)
        file.write(original)
        file.truncate()
        file.flush()
        os.fsync(file.fileno())
        raise


def config_document(content):
    return {"yaml": content, "revision": hashlib.sha256(content.encode("utf-8")).hexdigest()}


def read_config_document():
    with locked_config_file("r") as file:
        return config_document(file.read())


def save_config_document(content, revision):
    with locked_config_file("r+") as file:
        original = file.read()
        if config_document(original)["revision"] != revision:
            return False
        write_config(file, original, content)
        return True


def validate_config_document(content):
    parser = YAML(typ="safe")
    parser.version = (1, 1)
    try:
        data = parser.load(content)
    except RoundTripYAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" en la línea {mark.line + 1}, columna {mark.column + 1}" if mark else ""
        raise ValueError(f"YAML inválido{location}.") from exc
    cameras = data.get("cameras") if isinstance(data, dict) else None
    if not isinstance(cameras, dict) or not cameras:
        raise ValueError("Incluye al menos una cámara en cameras.")
    ports = set()
    for name, cfg in cameras.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(cfg, dict):
            raise ValueError("Cada cámara necesita un nombre y un bloque de configuración.")
        if not isinstance(cfg.get("ip"), str) or not cfg["ip"].strip():
            raise ValueError(f"{name}: indica ip.")
        for key, port in (("proxy_port", cfg.get("proxy_port")), ("onvif_port", cfg.get("onvif_port", 2020))):
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError(f"{name}: {key} debe ser un puerto entre 1 y 65535.")
        if cfg["proxy_port"] in ports:
            raise ValueError(f"{name}: proxy_port está en uso por otra cámara.")
        ports.add(cfg["proxy_port"])
        try:
            if "ptz_limits" in cfg:
                validate_limits(cfg["ptz_limits"])
            if "fov_absolute" in cfg:
                validate_fov_absolute(cfg["fov_absolute"])
            if "position_feedback_scale" in cfg:
                validate_fov_absolute(cfg["position_feedback_scale"])
            if cfg.get("ptz_model", "basic") not in ("basic", "spherical"):
                raise ValueError("ptz_model debe ser basic o spherical.")
            if "spherical_ptz" in cfg:
                projection = validate_spherical_config(cfg["spherical_ptz"])
                if projection["position_source"] == "estimated" and not cfg.get("position_reference_preset"):
                    raise ValueError("La posición esférica estimada requiere position_reference_preset.")
            if cfg.get("ptz_model", "basic") == "spherical":
                if "spherical_ptz" not in cfg:
                    raise ValueError("El modelo esférico requiere spherical_ptz.")
                if "ptz_limits" not in cfg or "fov_absolute" not in cfg:
                    raise ValueError("El modelo esférico requiere ptz_limits y fov_absolute calibrados.")
            for key, default in (("pan_seconds", 1.6), ("tilt_seconds", 0.9), ("speed", 0.8)):
                value = cfg.get(key, default)
                if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"{key} debe ser un número positivo y finito.")
            if cfg.get("speed", 0.8) > 1:
                raise ValueError("speed debe ser menor o igual a 1.")
            if "sequential_axes" in cfg and not isinstance(cfg["sequential_axes"], bool):
                raise ValueError("sequential_axes debe ser booleano.")
            if "position_feedback" in cfg and not isinstance(cfg["position_feedback"], bool):
                raise ValueError("position_feedback debe ser booleano.")
            if "suppress_onvif_runtime_errors" in cfg and type(cfg["suppress_onvif_runtime_errors"]) is not bool:
                raise ValueError("suppress_onvif_runtime_errors debe ser booleano.")
            if "position_reference_preset" in cfg:
                reference = cfg["position_reference_preset"]
                if not isinstance(reference, str) or not reference.strip():
                    raise ValueError("position_reference_preset debe indicar el nombre del preset de referencia.")
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
    return cameras


def save_camera_setting(cam_name, key, value):
    yaml_editor = YAML()
    yaml_editor.preserve_quotes = True
    with locked_config_file("r+") as file:
        original = file.read()
        data = yaml_editor.load(original)
        if (not isinstance(data, dict) or not isinstance(data.get("cameras"), dict)
                or not isinstance(data["cameras"].get(cam_name), dict)):
            raise ValueError("No se encontró la cámara en cameras.yaml.")
        if value is None:
            data["cameras"][cam_name].pop(key, None)
        else:
            data["cameras"][cam_name][key] = value
        output = io.StringIO()
        yaml_editor.dump(data, output)
        write_config(file, original, output.getvalue())


def save_camera_limits(cam_name, limits):
    save_camera_setting(cam_name, "ptz_limits", limits)


def save_camera_fov_scales(cam_name, limit_scale, feedback_scale):
    yaml_editor = YAML()
    yaml_editor.preserve_quotes = True
    with locked_config_file("r+") as file:
        original = file.read()
        data = yaml_editor.load(original)
        try:
            camera = data["cameras"][cam_name]
        except (KeyError, TypeError) as exc:
            raise ValueError("No se encontró la cámara en cameras.yaml.") from exc
        camera["fov_absolute"] = limit_scale
        if feedback_scale is None:
            camera.pop("position_feedback_scale", None)
        else:
            camera["position_feedback_scale"] = feedback_scale
        output = io.StringIO()
        yaml_editor.dump(data, output)
        write_config(file, original, output.getvalue())


def save_camera_grid_calibration(cam_name, values):
    yaml_editor = YAML()
    yaml_editor.preserve_quotes = True
    with locked_config_file("r+") as file:
        original = file.read()
        data = yaml_editor.load(original)
        try:
            spherical = data["cameras"][cam_name]["spherical_ptz"]
        except (KeyError, TypeError) as exc:
            raise ValueError("No se encontró la configuración esférica de la cámara.") from exc
        if not isinstance(spherical, dict):
            raise ValueError("La configuración esférica no es válida.")
        spherical.pop("grid_position_source", None)
        for key, value in values.items():
            if value is None:
                spherical.pop(key, None)
            else:
                spherical[key] = value
        output = io.StringIO()
        yaml_editor.dump(data, output)
        write_config(file, original, output.getvalue())


def parse_position(root, *, require_generic_space=False):
    pan_tilt = root.find(
        f".//{{{PTZ_NS}}}GetStatusResponse/{{{PTZ_NS}}}PTZStatus/"
        f"{{{SCHEMA_NS}}}Position/{{{SCHEMA_NS}}}PanTilt"
    )
    try:
        if pan_tilt is None:
            raise ValueError("PanTilt ausente")
        if require_generic_space and pan_tilt.get("space") not in (None, "", PAN_TILT_POSITION_SPACE):
            raise LimitError("El espacio de posición no coincide con los límites PTZ.")
        pan, tilt = float(pan_tilt.attrib["x"]), float(pan_tilt.attrib["y"])
        if not math.isfinite(pan) or not math.isfinite(tilt):
            raise ValueError("coordenadas no finitas")
        return pan, tilt
    except (KeyError, ValueError) as exc:
        raise LimitError("La cámara no devolvió una posición PanTilt válida.") from exc


def update_estimated_position(root, position):
    status = root.find(f".//{{{PTZ_NS}}}GetStatusResponse/{{{PTZ_NS}}}PTZStatus")
    if status is None:
        return
    vector = status.find(f"{{{SCHEMA_NS}}}Position")
    if vector is None:
        vector = ET.Element(f"{{{SCHEMA_NS}}}Position")
        status.insert(0, vector)
    pan_tilt = vector.find(f"{{{SCHEMA_NS}}}PanTilt")
    if pan_tilt is None:
        pan_tilt = ET.Element(f"{{{SCHEMA_NS}}}PanTilt")
        vector.insert(0, pan_tilt)
    pan_tilt.attrib.update(x=str(position[0]), y=str(position[1]), space=ESTIMATED_POSITION_SPACE)


def ptz_timeout(text):
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", text.strip())
    if match is None or not any(match.groups()):
        raise ValueError("Timeout de ContinuousMove inválido.")
    days, hours, minutes, seconds = (float(value or 0) for value in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def parse_camera_move_status(root):
    status = root.find(
        f".//{{{PTZ_NS}}}GetStatusResponse/{{{PTZ_NS}}}PTZStatus/"
        f"{{{SCHEMA_NS}}}MoveStatus"
    )

    def value(name):
        element = status.find(f"{{{SCHEMA_NS}}}{name}") if status is not None else None
        return (element.text or "").strip() if element is not None else None

    return {"pan_tilt": value("PanTilt"), "zoom": value("Zoom")}


def clamp_position(pan, tilt, limits):
    return (
        max(limits["pan_min"], min(limits["pan_max"], pan)),
        max(limits["tilt_min"], min(limits["tilt_max"], tilt)),
    )


def calibration_coordinates(data):
    coordinates = data.get("pan"), data.get("tilt")
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not -1 <= value <= 1 for value in coordinates):
        raise HTTPException(400, "Pan y tilt deben ser números entre -1 y 1.")
    return coordinates


def limit_corner_presets(limits, cfg):
    if limits is None:
        return {}
    try:
        scale = validate_fov_absolute(cfg.get("fov_absolute"))
    except ValueError:
        scale = {}
    presets = {}
    for corner, positive in (("bottom_left", False), ("top_right", True)):
        coordinates = {}
        for axis in ("pan", "tilt"):
            reversed_axis = scale.get(f"{axis}_units_per_fov", 1) < 0
            edge = "max" if positive != reversed_axis else "min"
            coordinates[axis] = limits[f"{axis}_{edge}"]
        presets[corner] = coordinates
    return presets


def clamp_fov_displacement(dx, dy, position, limits, scale):
    def clamp_axis(delta, current, low, high, units_per_fov):
        position_delta = delta * units_per_fov
        if position_delta > 0:
            maximum = max(0.0, (high - current) / abs(units_per_fov))
        elif position_delta < 0:
            maximum = max(0.0, (current - low) / abs(units_per_fov))
        else:
            return 0.0
        return math.copysign(min(abs(delta), maximum), delta)

    return (
        clamp_axis(dx, position[0], limits["pan_min"], limits["pan_max"], scale["pan_units_per_fov"]),
        clamp_axis(dy, position[1], limits["tilt_min"], limits["tilt_max"], scale["tilt_units_per_fov"]),
    )


def manual_pulse(velocity, duration, position, limits, scale, cfg):
    speed = cfg.get("speed", 0.8)
    times = (cfg.get("pan_seconds", 1.6), cfg.get("tilt_seconds", 0.9))
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) or value <= 0 for value in (speed, *times)) or speed > 1:
        raise LimitError("Configura tiempos FOV positivos y una velocidad entre 0 y 1.")

    velocities = [0.0, 0.0]
    allowed_times = [duration]
    for index, axis in enumerate(("pan", "tilt")):
        requested = velocity[index]
        if requested == 0:
            continue
        units_per_fov = scale[f"{axis}_units_per_fov"]
        increasing = (requested > 0) == (units_per_fov > 0)
        edge = limits[f"{axis}_max" if increasing else f"{axis}_min"]
        distance = edge - position[index] if increasing else position[index] - edge
        # Estimate using the calibrated speed even when the requested velocity is lower.
        allowed = distance / abs(units_per_fov) * times[index]
        if allowed >= 0.03:
            velocities[index] = math.copysign(min(abs(requested), speed), requested)
            allowed_times.append(allowed)
    return (*velocities, min(allowed_times))


def onvif_action_headers(soap_namespace, operation, incoming=None):
    headers = {}
    if incoming and "authorization" in incoming:
        headers["authorization"] = incoming["authorization"]
    action = f'"{PTZ_NS}/{operation}"'
    if soap_namespace == SOAP11_NS:
        headers.update({"content-type": "text/xml; charset=utf-8", "soapaction": action})
    else:
        headers["content-type"] = f"application/soap+xml; charset=utf-8; action={action}"
    return headers


def redact_soap_body(body: bytes | str) -> str:
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    return re.sub(
        r"(<(?P<tag>(?:[\w.-]+:)?(?:Username|Password|PasswordDigest|Nonce))\b[^>]*>).*?(</(?P=tag)\s*>)",
        r"\1[REDACTED]\3",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )


def log_body(level: int, label: str, body: bytes | str):
    logger.log(level, "%s: %s", label, redact_soap_body(body) or "<vacío>")


def onvif_trace_text(body: bytes | str) -> str:
    text = redact_soap_body(body)
    text = re.sub(r"(://)[^/\s<>\"']+@", r"\1[REDACTED]@", text)
    limit = 128 * 1024
    return text if len(text) <= limit else text[:limit] + "\n[Contenido truncado]"


def get_soap_operation(body: bytes | str) -> str | None:
    if not body:
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None

    soap_body = next(
        (element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "Body"),
        None,
    )
    if soap_body is None or not len(soap_body):
        return None
    return soap_body[0].tag.rsplit("}", 1)[-1]


def get_soap_action(headers) -> str | None:
    action = headers.get("soapaction") or headers.get("action")
    if not action:
        return None
    action = action.strip().strip('"').strip("'")
    return re.split(r"[/#]", action)[-1] or action


async def request_upstream(
    client: httpx.AsyncClient, cam_name: str, url: str, method: str,
    content: bytes, headers: dict
) -> httpx.Response:
    operation = get_soap_operation(content)
    operation_label = f" operación={operation}" if operation else ""
    logger.info("[%s] -> Cámara: %s %s%s", cam_name, method, url, operation_label)
    log_body(logging.DEBUG, f"[{cam_name}] Petición a cámara", content)
    try:
        response = await client.request(method=method, url=url, content=content, headers=headers)
    except httpx.RequestError as exc:
        logger.exception("[%s] Error en petición a cámara: %s %s%s (%s): %s",
                         cam_name, method, url, operation_label, type(exc).__name__, exc)
        raise

    response_operation = get_soap_operation(response.content)
    response_operation_label = f" operación={response_operation}" if response_operation else ""
    logger.info(
        "[%s] <- Cámara: %s %s status=%s%s",
        cam_name,
        method,
        url,
        response.status_code,
        response_operation_label,
    )
    log_body(logging.DEBUG, f"[{cam_name}] Respuesta de cámara", response.content)
    if not response.is_success:
        logger.warning("[%s] Cámara devolvió HTTP %s para %s%s",
                       cam_name, response.status_code, url, operation_label)
    elif response_operation == "Fault":
        logger.warning("[%s] Cámara devolvió un SOAP Fault para %s%s",
                       cam_name, url, operation_label)
    return response


async def request_upstream_with_retry(client, cam_name, url, method, content, headers):
    operation = get_soap_operation(content)
    try:
        return await request_upstream(client, cam_name, url, method, content, headers)
    except httpx.ConnectError:
        if operation not in RETRYABLE_INITIALIZATION_OPERATIONS:
            raise
        logger.warning("[%s] Error de conexión en %s; reintentando una vez", cam_name, operation)
        await asyncio.sleep(0.2)
        return await request_upstream(client, cam_name, url, method, content, headers)


def remaining_move_time(started, duration, now):
    return max(0.0, started + duration - now)


def log_proxy_response(cam_name: str, status_code: int, body: bytes | str):
    operation = get_soap_operation(body)
    operation_label = f" operación={operation}" if operation else ""
    logger.info("[%s] <- Cliente: status=%s%s", cam_name, status_code, operation_label)
    log_body(logging.DEBUG, f"[{cam_name}] Respuesta al cliente", body)


def is_soap_envelope(body: bytes | str) -> bool:
    if not body:
        return False
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return False

    envelope_namespaces = {SOAP_NS, SOAP11_NS}
    for namespace in envelope_namespaces:
        if root.tag == f"{{{namespace}}}Envelope":
            return root.find(f"{{{namespace}}}Body") is not None
    return False


def soap_fault_response(cam_name: str, reason: str) -> Response:
    fault = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="{SOAP_NS}">
  <s:Body>
    <s:Fault>
      <s:Code><s:Value>s:Receiver</s:Value></s:Code>
      <s:Reason><s:Text xml:lang="en">{escape(reason)}</s:Text></s:Reason>
    </s:Fault>
  </s:Body>
</s:Envelope>"""
    log_proxy_response(cam_name, 502, fault)
    return Response(
        content=fault.encode("utf-8"),
        status_code=502,
        media_type="application/soap+xml",
    )


def load_config() -> dict:
    path = Path(CONFIG_PATH)
    if not path.exists():
        raise FileNotFoundError(f"No se encontró el archivo de configuración: {CONFIG_PATH}")
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    cameras = data.get("cameras", {})
    if not cameras:
        raise ValueError("No hay cámaras definidas bajo la clave 'cameras' en cameras.yaml")
    for name, cfg in cameras.items():
        if "suppress_onvif_runtime_errors" in cfg and type(cfg["suppress_onvif_runtime_errors"]) is not bool:
            raise ValueError(f"{name}: suppress_onvif_runtime_errors debe ser booleano.")
    return cameras


def load_onvif_passwords(path: Path) -> dict[str, str]:
    try:
        contents = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ValueError(f"No se pudo leer el fichero de secretos ONVIF: {path}.") from None
    try:
        data = yaml.safe_load(contents)
    except yaml.YAMLError:
        raise ValueError(f"El fichero de secretos ONVIF contiene YAML inválido: {path}.") from None
    if data is None:
        return {}
    cameras = data.get("cameras") if isinstance(data, dict) else None
    if not isinstance(cameras, dict):
        raise ValueError("El fichero de secretos ONVIF necesita un mapa cameras.")
    passwords = {}
    for name, cfg in cameras.items():
        password = cfg.get("onvif_password") if isinstance(cfg, dict) else None
        if not isinstance(name, str) or not name.strip() or not isinstance(password, str) or not password:
            raise ValueError("Cada cámara en secrets.yaml debe tener una contraseña onvif_password de texto.")
        passwords[name] = password
    return passwords


def extract_soap_parts(xml_bytes: bytes):
    root = ET.fromstring(xml_bytes)
    ns = {
        "s": "http://www.w3.org/2003/05/soap-envelope",
        "tptz": "http://www.onvif.org/ver20/ptz/wsdl",
        "tt": "http://www.onvif.org/ver10/schema",
    }
    header = root.find("s:Header", ns)
    security_xml = "".join(ET.tostring(c, encoding="unicode") for c in header) if header is not None else ""

    token_el = root.find(".//tptz:ProfileToken", ns)
    profile_token = token_el.text if token_el is not None else "profile_1"

    pantilt_el = root.find(".//tptz:Translation/tt:PanTilt", ns)
    dx = float(pantilt_el.attrib.get("x", 0.0)) if pantilt_el is not None else 0.0
    dy = float(pantilt_el.attrib.get("y", 0.0)) if pantilt_el is not None else 0.0

    return security_xml, profile_token, dx, dy


def normalized_translation_to_fov(x, y):
    """Convert ONVIF's center-to-edge coordinates to full-frame fractions."""
    if any(isinstance(v, bool) or not isinstance(v, (int, float))
           or not math.isfinite(v) or abs(v) > 1 for v in (x, y)):
        raise ValueError("La traslación relativa PanTilt debe estar entre -1 y 1.")
    return x / 2, y / 2


def order_schema_children(parent, order):
    children = [node for node in parent.childNodes if node.namespaceURI == SCHEMA_NS and node.localName in order]
    ordered = sorted(children, key=lambda node: order.index(node.localName))
    for original, replacement in zip(children, ordered, strict=True):
        if original is not replacement:
            parent.replaceChild(replacement.cloneNode(deep=True), original)
    return children != ordered


def normalize_ptz_response(xml_text: str, operation: str) -> str:
    try:
        doc = minidom.parseString(xml_text)
    except ExpatError:
        return xml_text
    with doc:
        changed = False
        if operation == "GetProfiles":
            for config in doc.getElementsByTagNameNS(SCHEMA_NS, "PTZConfiguration"):
                changed |= order_schema_children(config, PTZ_CONFIGURATION_ORDER)
        else:
            for spaces in doc.getElementsByTagNameNS(SCHEMA_NS, "Spaces"):
                if spaces.parentNode.namespaceURI != PTZ_NS or spaces.parentNode.localName != "PTZConfigurationOptions":
                    continue
                relative_spaces = spaces.getElementsByTagNameNS(SCHEMA_NS, "RelativePanTiltTranslationSpace")
                if not any(FOV_TRANSLATION_SPACE == "".join(
                    node.data for node in uri.childNodes if node.nodeType == node.TEXT_NODE
                ).strip() for space in relative_spaces for uri in space.getElementsByTagNameNS(SCHEMA_NS, "URI")):
                    prefix = f"{spaces.prefix}:" if spaces.prefix else ""
                    fov = doc.createElementNS(SCHEMA_NS, f"{prefix}RelativePanTiltTranslationSpace")
                    uri = doc.createElementNS(SCHEMA_NS, f"{prefix}URI")
                    uri.appendChild(doc.createTextNode(FOV_TRANSLATION_SPACE))
                    fov.appendChild(uri)
                    for axis in ("XRange", "YRange"):
                        bounds = doc.createElementNS(SCHEMA_NS, f"{prefix}{axis}")
                        for label, value in (("Min", "-1.0"), ("Max", "1.0")):
                            bound = doc.createElementNS(SCHEMA_NS, f"{prefix}{label}")
                            bound.appendChild(doc.createTextNode(value))
                            bounds.appendChild(bound)
                        fov.appendChild(bounds)
                    spaces.appendChild(fov)
                    changed = True
                changed |= order_schema_children(spaces, PTZ_SPACES_ORDER)
        return doc.toxml() if changed else xml_text


def advertise_ptz_limits(xml_text: str, operation: str, limits: dict) -> str:
    """Publish the proxy's generic absolute-position limits on PTZ configurations."""
    try:
        doc = minidom.parseString(xml_text)
    except ExpatError:
        return xml_text
    with doc:
        response_ns = MEDIA_NS if operation in ("GetProfile", "GetProfiles") else PTZ_NS
        responses = doc.getElementsByTagNameNS(response_ns, f"{operation}Response")
        changed = False
        for response in responses:
            if operation in ("GetProfile", "GetProfiles"):
                profile_name = "Profile" if operation == "GetProfile" else "Profiles"
                profiles = [node for node in response.childNodes
                            if node.namespaceURI == MEDIA_NS and node.localName == profile_name]
                configs = [node for profile in profiles for node in profile.childNodes
                           if node.namespaceURI == SCHEMA_NS and node.localName == "PTZConfiguration"]
            else:
                configs = [node for node in response.childNodes
                           if node.namespaceURI == PTZ_NS and node.localName == "PTZConfiguration"]
            for config in configs:
                for child in list(config.childNodes):
                    if child.namespaceURI == SCHEMA_NS and child.localName == "PanTiltLimits":
                        config.removeChild(child)
                element = doc.createElementNS(SCHEMA_NS, "tt:PanTiltLimits")
                element.setAttribute("xmlns:tt", SCHEMA_NS)
                range_element = doc.createElementNS(SCHEMA_NS, "tt:Range")
                element.appendChild(range_element)
                uri = doc.createElementNS(SCHEMA_NS, "tt:URI")
                uri.appendChild(doc.createTextNode(PAN_TILT_POSITION_SPACE))
                range_element.appendChild(uri)
                for axis, low, high in (("XRange", "pan_min", "pan_max"),
                                         ("YRange", "tilt_min", "tilt_max")):
                    bounds = doc.createElementNS(SCHEMA_NS, f"tt:{axis}")
                    for label, value in (("Min", limits[low]), ("Max", limits[high])):
                        bound = doc.createElementNS(SCHEMA_NS, f"tt:{label}")
                        bound.appendChild(doc.createTextNode(str(value)))
                        bounds.appendChild(bound)
                    range_element.appendChild(bounds)
                following = next((node for node in config.childNodes
                                  if node.namespaceURI == SCHEMA_NS
                                  and node.localName in ("ZoomLimits", "Extension")), None)
                config.insertBefore(element, following)
                changed = True
        return doc.toxml() if changed else xml_text


def rewrite_service_xaddrs(xml_text: str, proxy_host: str) -> str:
    pattern = r"(<(?:[\w.-]+:)?XAddr\b[^>]*>)(.*?)(</(?:[\w.-]+:)?XAddr\s*>)"

    def rewrite(match: re.Match) -> str:
        value = match.group(2)
        address = value.strip()
        try:
            parsed = urlsplit(address)
        except ValueError:
            return match.group(0)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return match.group(0)

        rewritten = urlunsplit(parsed._replace(netloc=proxy_host))
        whitespace_before = value[: len(value) - len(value.lstrip())]
        whitespace_after = value[len(value.rstrip()):]
        return f"{match.group(1)}{whitespace_before}{rewritten}{whitespace_after}{match.group(3)}"

    return re.sub(pattern, rewrite, xml_text, flags=re.IGNORECASE | re.DOTALL)


def advertise_move_status(xml_text: str) -> str | None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    response = next(
        (element for element in root.iter()
         if element.tag.rsplit("}", 1)[-1] == "GetServiceCapabilitiesResponse"),
        None,
    )
    if response is None:
        return None

    capabilities = next(
        (element for element in response
         if element.tag.rsplit("}", 1)[-1] == "Capabilities"),
        None,
    )
    if capabilities is None:
        return None

    capabilities.set("MoveStatus", "true")
    return ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=xml_text.lstrip().startswith("<?xml"),
    )


def update_move_status(root, status: dict) -> str | None:
    ptz_status = next(
        (element for element in root.iter()
         if element.tag.rsplit("}", 1)[-1] == "PTZStatus"),
        None,
    )
    if ptz_status is None:
        return None

    position = next(
        (element for element in ptz_status
         if element.tag.rsplit("}", 1)[-1] == "Position"),
        None,
    )
    namespace = f"{{{SCHEMA_NS}}}"
    if position is not None and position.tag.startswith("{"):
        namespace = position.tag.split("}", 1)[0] + "}"

    move_status = next(
        (element for element in ptz_status
         if element.tag.rsplit("}", 1)[-1] == "MoveStatus"),
        None,
    )
    if move_status is None:
        move_status = ET.SubElement(ptz_status, f"{namespace}MoveStatus")

    pan_tilt = next(
        (element for element in move_status
         if element.tag.rsplit("}", 1)[-1] == "PanTilt"),
        None,
    )
    if pan_tilt is None:
        pan_tilt = ET.SubElement(move_status, f"{namespace}PanTilt")
    pan_tilt.text = status["pan_tilt"]

    zoom = next(
        (element for element in move_status
         if element.tag.rsplit("}", 1)[-1] == "Zoom"),
        None,
    )
    if zoom is None:
        zoom = ET.SubElement(move_status, f"{namespace}Zoom")
    zoom.text = status["zoom"]

    return ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=True,
    )


def create_camera_app(cam_name: str, cfg: dict, *, running_cameras=None, camera_locks=None,
                      onvif_password: str | None = None) -> FastAPI:
    app = FastAPI(title=f"ONVIF FOV Proxy - {cam_name}")

    @app.get("/health")
    async def health():
        return {"status": "ok", "camera": cam_name}

    if running_cameras is None:
        running_cameras = {cam_name: cfg}
    if camera_locks is None:
        camera_locks = {cam_name: asyncio.Lock()}
    move_lock = camera_locks[cam_name]
    movement_interrupted = asyncio.Event()
    position_samples = {}
    reference_preset = cfg.get("position_reference_preset")
    estimate = EstimatedPosition() if reference_preset else None
    preset_names = {}
    profile_timeouts = {}
    grid_cache = {"key": None, "value": None}
    onvif_port = cfg.get("onvif_port", 2020)
    tapo_base_url = f"http://{cfg['ip']}:{onvif_port}"
    suppress_runtime_errors = cfg.get("suppress_onvif_runtime_errors", False) is True

    def runtime_acknowledgement(operation, body, reason):
        # Only acknowledge ONVIF PTZ commands with known response schemas. A
        # response means the request was processed, not that motion succeeded.
        allowed = {"RelativeMove", "AbsoluteMove", "ContinuousMove", "Stop", "GotoPreset",
                   "GotoHomePosition", "GeoMove"}
        if not suppress_runtime_errors or operation not in allowed:
            return None
        try:
            root = ET.fromstring(body)
            namespace = root.tag.removeprefix("{").removesuffix("}Envelope")
            if namespace not in (SOAP_NS, SOAP11_NS) or root.find(f"./{{{namespace}}}Body/{{{PTZ_NS}}}{operation}") is None:
                return None
        except ET.ParseError:
            return None
        logger.warning("[%s] %s no confirmado (%s); respuesta de compatibilidad sin garantizar movimiento", cam_name, operation, reason)
        xml = (f'<s:Envelope xmlns:s="{namespace}" xmlns:t="{PTZ_NS}"><s:Body>'
               f'<t:{operation}Response/></s:Body></s:Envelope>')
        log_proxy_response(cam_name, 200, xml)
        return Response(content=xml, media_type="text/xml" if namespace == SOAP11_NS else "application/soap+xml")

    def unavailable_status(body):
        # An unknown motor state must not be presented as stopped. Frigate can
        # poll until the camera responds, without losing its ONVIF queue.
        try:
            namespace = ET.fromstring(body).tag.split("}", 1)[0].lstrip("{")
        except ET.ParseError:
            namespace = SOAP_NS
        if namespace not in (SOAP_NS, SOAP11_NS):
            namespace = SOAP_NS
        xml = (f'<s:Envelope xmlns:s="{namespace}" xmlns:t="{PTZ_NS}" xmlns:tt="{SCHEMA_NS}">'
               '<s:Body><t:GetStatusResponse><t:PTZStatus><tt:MoveStatus>'
               '<tt:PanTilt>MOVING</tt:PanTilt><tt:Zoom>MOVING</tt:Zoom>'
               '</tt:MoveStatus></t:PTZStatus></t:GetStatusResponse></s:Body></s:Envelope>')
        logger.warning("[%s] GetStatus no disponible; se informa estado de movimiento desconocido como MOVING", cam_name)
        log_proxy_response(cam_name, 200, xml)
        return Response(content=xml, media_type="text/xml" if namespace == SOAP11_NS else "application/soap+xml")

    def spherical_position(model, native_position):
        if model["position_source"] == "native":
            return native_position
        position = estimate.at(asyncio.get_running_loop().time()) if estimate is not None else None
        if position is None:
            raise LimitError("La rejilla necesita una posición estimada válida; vuelve al preset de referencia.")
        return position

    def effective_move_status(state, position, profile_token):
        zoom = state["zoom"] if state["zoom"] in ("MOVING", "IDLE") else "IDLE"
        if move_lock.locked():
            return {"pan_tilt": "MOVING", "zoom": zoom}
        if state["pan_tilt"] in ("MOVING", "IDLE"):
            if state["pan_tilt"] == "IDLE":
                position_samples.pop(profile_token, None)
            return {"pan_tilt": state["pan_tilt"], "zoom": zoom}

        now = asyncio.get_running_loop().time()
        previous, changed_at = position_samples.get(profile_token, (None, float("-inf")))
        if position is not None:
            if previous is None:
                position_samples[profile_token] = (position, changed_at)
            elif any(abs(current - before) > 0.002 for current, before in zip(position, previous)):
                changed_at = now
                position_samples[profile_token] = (position, changed_at)
        return {"pan_tilt": "MOVING" if now - changed_at < 0.5 else "IDLE", "zoom": zoom}

    def mark_native_move(profile_token):
        previous, _ = position_samples.get(profile_token, (None, None))
        position_samples[profile_token] = (previous, asyncio.get_running_loop().time())

    def remember_presets(profile, result):
        preset_names[profile] = {
            preset.get("token"): preset.findtext(f"{{{SCHEMA_NS}}}Name", "").strip()
            for preset in result.findall(f"{{{PTZ_NS}}}Preset") if preset.get("token")
        }

    def track_preset_recall(profile, token):
        if estimate is None:
            return
        names = preset_names.get(profile, {})
        if names.get(token) == reference_preset and list(names.values()).count(reference_preset) == 1:
            estimate.reset()
        else:
            estimate.invalidate()

    async def motion_status(client, path, security_header, profile_token, *,
                            soap_namespace=SOAP_NS, incoming_headers=None):
        payload = GET_STATUS_TEMPLATE.format(
            soap_namespace=soap_namespace, security_header=security_header, profile_token=profile_token,
        )
        try:
            response = await asyncio.wait_for(request_upstream_with_retry(
                client, cam_name, f"{tapo_base_url}{path}", "POST", payload.encode(),
                onvif_action_headers(soap_namespace, "GetStatus", incoming_headers),
            ), timeout=3.0)
            response.raise_for_status()
            return ET.fromstring(response.content)
        except (asyncio.TimeoutError, httpx.HTTPError, ET.ParseError) as exc:
            logger.warning("[%s] GetStatus falló al comprobar el movimiento (%s): %s",
                           cam_name, type(exc).__name__, str(exc) or "tiempo agotado")
            raise LimitError("No se pudo comprobar la posición ONVIF; no se envió ninguna orden nueva.") from exc

    async def limited_position(client, path, security_header, profile_token, *,
                               soap_namespace=SOAP_NS, incoming_headers=None, require_generic_space=False):
        status = await motion_status(
            client, path, security_header, profile_token,
            soap_namespace=soap_namespace, incoming_headers=incoming_headers,
        )
        return parse_position(status, require_generic_space=require_generic_space)

    async def settled_native_position(client, path, headers, security_factory, profile_token, soap_namespace):
        previous = None
        stable_samples = 0
        repeated_stop = False
        for _ in range(12):
            if movement_interrupted.is_set():
                raise LimitError("Se interrumpió la comprobación de la posición final.")
            await asyncio.sleep(0.25)
            status = await motion_status(
                client, path, security_factory() if security_factory else "", profile_token,
                soap_namespace=soap_namespace, incoming_headers=headers,
            )
            position = parse_position(status, require_generic_space=True)
            state = (parse_camera_move_status(status)["pan_tilt"] or "").upper()
            if state == "MOVING":
                stable_samples = 0
                if not repeated_stop:
                    payload = STOP_TEMPLATE.format(
                        soap_namespace=soap_namespace,
                        security_header=security_factory() if security_factory else "",
                        profile_token=profile_token,
                    )
                    try:
                        response = await asyncio.wait_for(send_traced_soap(
                            client, path, "Stop", payload.encode(),
                            onvif_action_headers(soap_namespace, "Stop", headers), None,
                        ), timeout=1.5)
                    except asyncio.TimeoutError as exc:
                        raise LimitError("La cámara no confirmó el Stop adicional a tiempo.") from exc
                    response.raise_for_status()
                    if get_soap_operation(response.content) != "StopResponse":
                        raise LimitError("La cámara no confirmó el Stop adicional.")
                    logger.warning("[%s] La cámara seguía moviéndose tras Stop; se envió otro Stop", cam_name)
                    repeated_stop = True
            elif previous is not None and all(abs(a - b) <= 0.0005 for a, b in zip(position, previous, strict=True)):
                stable_samples += 1
                if stable_samples >= 2:
                    return position
            else:
                stable_samples = 0
            previous = position
        raise LimitError("La posición no se estabilizó después de Stop; no se enviará una corrección.")

    async def check_preset_limits(client, url, body, forward_headers, limits):
        root = ET.fromstring(body)
        if root.tag not in (f"{{{SOAP_NS}}}Envelope", f"{{{SOAP11_NS}}}Envelope"):
            raise LimitError("La petición GotoPreset no contiene un sobre SOAP válido.")
        soap = root.tag.removesuffix("Envelope")
        command = root.find(f"{soap}Body/{{{PTZ_NS}}}GotoPreset")
        if command is None:
            raise LimitError("No se encontró la orden GotoPreset.")
        tokens = [command.findall(f"{{{PTZ_NS}}}{name}") for name in ("ProfileToken", "PresetToken")]
        if any(len(elements) != 1 or not elements[0].text for elements in tokens):
            raise LimitError("GotoPreset requiere un perfil y un token de preset.")
        profile_token, preset_token = (elements[0].text for elements in tokens)

        lookup = ET.Element(root.tag)
        security = root.find(f"{soap}Header/{{{WSSE}}}Security")
        if security is not None:
            ET.SubElement(lookup, f"{soap}Header").append(security)
        lookup_body = ET.SubElement(lookup, f"{soap}Body")
        query = ET.SubElement(lookup_body, f"{{{PTZ_NS}}}GetPresets")
        ET.SubElement(query, f"{{{PTZ_NS}}}ProfileToken").text = profile_token
        headers = onvif_action_headers(soap[1:-1], "GetPresets", forward_headers)
        try:
            response = await request_upstream(
                client, cam_name, url, "POST", ET.tostring(lookup, encoding="utf-8"), headers,
            )
            response.raise_for_status()
            result = ET.fromstring(response.content)
        except (httpx.HTTPError, ET.ParseError) as exc:
            raise LimitError("No se pudo consultar GetPresets en la cámara.") from exc

        result_body = result.find(f"{soap}Body/{{{PTZ_NS}}}GetPresetsResponse")
        if result_body is None:
            raise LimitError("La cámara no devolvió una respuesta válida a GetPresets.")
        if estimate is not None:
            remember_presets(profile_token, result_body)
        validate_preset_position(result_body, preset_token, limits)

    def validate_preset_position(result_body, preset_token, limits):
        matches = [
            preset for preset in result_body.findall(f"{{{PTZ_NS}}}Preset")
            if preset.get("token") == preset_token
        ]
        if len(matches) != 1:
            raise LimitError("GetPresets no devolvió un preset identificable con ese token.")
        target = matches[0].find(f"{{{SCHEMA_NS}}}PTZPosition/{{{SCHEMA_NS}}}PanTilt")
        if target is None:
            raise LimitError("GetPresets no devolvió coordenadas PanTilt para el preset.")
        if target.get("space") not in (None, "", PAN_TILT_POSITION_SPACE):
            raise LimitError("El espacio de coordenadas del preset no coincide con los límites PTZ.")
        try:
            pan, tilt = float(target.attrib["x"]), float(target.attrib["y"])
        except (KeyError, ValueError) as exc:
            raise LimitError("Las coordenadas PanTilt del preset no son válidas.") from exc
        if not math.isfinite(pan) or not math.isfinite(tilt):
            raise LimitError("Las coordenadas PanTilt del preset no son válidas.")
        if clamp_position(pan, tilt, limits) != (pan, tilt):
            raise LimitError("El preset está fuera de los límites PTZ.")

    async def perform_timed_fov_moves(client, path, headers, security_header, profile_token, dx, dy, moves,
                                      security_factory=None, *, interruption=None, soap_namespace=SOAP_NS,
                                      exchanges=None, rewrite_actions=False, settle_seconds=0):
        def action_headers(operation):
            if interruption is not None or security_factory is not None or rewrite_actions:
                return onvif_action_headers(soap_namespace, operation, headers)
            return headers

        executed = False
        for index, (vx, vy, duration) in enumerate(moves):
            if (interruption is None or estimate is not None or settle_seconds) and movement_interrupted.is_set():
                break
            if duration <= 0 or not (vx or vy):
                continue
            if interruption is None:
                label = f"FOV ({dx:+.2f}, {dy:+.2f})"
            else:
                label = "Control manual"
            logger.info("[%s] %s -> ContinuousMove (vx=%+.2f, vy=%+.2f) durante %.2fs",
                        cam_name, label, vx, vy, duration)
            move_payload = CONTINUOUS_MOVE_TEMPLATE.format(
                soap_namespace=soap_namespace,
                security_header=security_factory() if security_factory else security_header,
                profile_token=profile_token, vx=vx, vy=vy,
            )
            try:
                loop = asyncio.get_running_loop()
                started = loop.time()
                deadline = started + duration
                completed = False
                send_move = send_traced_soap(
                    client, path, "ContinuousMove", move_payload.encode("utf-8"),
                    action_headers("ContinuousMove"), exchanges,
                )
                if interruption is None:
                    response = await asyncio.wait_for(send_move, timeout=1.0)
                else:
                    response = await asyncio.wait_for(send_move, timeout=duration)
                response.raise_for_status()
                if get_soap_operation(response.content) != "ContinuousMoveResponse":
                    raise RuntimeError(f"[{cam_name}] La cámara no confirmó ContinuousMove")
                executed = True
                if estimate is not None:
                    estimate.start(vx, vy, started, duration, cfg)
                if interruption is None:
                    await asyncio.sleep(remaining_move_time(started, duration, loop.time()))
                    completed = True
                else:
                    try:
                        await asyncio.wait_for(interruption.wait(), timeout=max(0, deadline - loop.time()))
                    except asyncio.TimeoutError:
                        completed = True
            except asyncio.TimeoutError as exc:
                if estimate is not None:
                    estimate.invalidate()
                raise RuntimeError(f"[{cam_name}] La cámara no confirmó ContinuousMove a tiempo") from exc
            except (httpx.RequestError, RuntimeError, asyncio.CancelledError):
                if estimate is not None:
                    estimate.invalidate()
                raise
            finally:
                stopped = loop.time()
                try:
                    for attempt in range(2):
                        stop_payload = STOP_TEMPLATE.format(
                            soap_namespace=soap_namespace,
                            security_header=security_factory() if security_factory else security_header,
                            profile_token=profile_token,
                        )
                        try:
                            stop_response = await asyncio.wait_for(send_traced_soap(
                                client, path, "Stop", stop_payload.encode("utf-8"), action_headers("Stop"), exchanges,
                            ), timeout=1.5)
                            stop_response.raise_for_status()
                            if get_soap_operation(stop_response.content) != "StopResponse":
                                raise RuntimeError(f"[{cam_name}] La cámara no confirmó Stop")
                            break
                        except (httpx.HTTPError, asyncio.TimeoutError, RuntimeError) as exc:
                            can_retry = security_factory is not None or not security_header or isinstance(exc, httpx.ConnectError)
                            if attempt or not can_retry:
                                raise RuntimeError(f"[{cam_name}] No se pudo confirmar Stop: {type(exc).__name__}") from exc
                            logger.warning("[%s] Stop falló (%s); se reintenta una vez", cam_name, type(exc).__name__)
                except (httpx.HTTPError, RuntimeError, asyncio.CancelledError):
                    if estimate is not None:
                        estimate.invalidate()
                    raise
                if estimate is not None:
                    estimate.stop(deadline if completed else stopped)
                position_samples.pop(profile_token, None)
            if settle_seconds and index < len(moves) - 1:
                try:
                    await asyncio.wait_for(movement_interrupted.wait(), timeout=settle_seconds)
                    raise LimitError("Se solicitó Stop durante la espera entre ejes.")
                except asyncio.TimeoutError:
                    pass
        if not executed:
            raise LimitError("No se envió ningún movimiento PTZ.")
        if interruption is None and movement_interrupted.is_set():
            raise LimitError("El movimiento fue interrumpido mediante Stop.")

    async def run_manual_pulse(client, path, headers, security_header, profile_token, pulse, limits, *,
                               soap_namespace=SOAP_NS, security_factory=None):
        vx, vy, duration = pulse
        if duration < 0.03 or not (vx or vy):
            return False
        if limits is not None:
            try:
                scale = validate_fov_absolute(cfg.get("fov_absolute"))
            except ValueError as exc:
                raise LimitError("El control manual con límites requiere escalas FOV guardadas.") from exc
            position = await limited_position(
                client, path, security_factory() if security_factory else security_header, profile_token,
                soap_namespace=soap_namespace, incoming_headers=headers, require_generic_space=True,
            )
            pulse = manual_pulse((vx, vy), duration, position, limits, scale, cfg)
        if movement_interrupted.is_set():
            return False
        if not (pulse[0] or pulse[1]):
            logger.info("[%s] Control manual sin desplazamiento disponible dentro de los límites PTZ", cam_name)
            return False
        await perform_timed_fov_moves(
            client, path, headers, security_header, profile_token, 0, 0, [pulse],
            security_factory=security_factory, interruption=movement_interrupted, soap_namespace=soap_namespace,
        )
        return True

    async def execute_limited_continuous_move(client, path, body, headers, limits):
        root = ET.fromstring(body)
        soap = root.tag.removesuffix("Envelope")
        if soap not in (f"{{{SOAP_NS}}}", f"{{{SOAP11_NS}}}"):
            raise LimitError("Se requiere un sobre SOAP válido para ContinuousMove.")
        if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None:
            raise LimitError("No se puede modificar un movimiento firmado.")
        soap_namespace = soap[1:-1]
        command = root.find(f"{soap}Body/{{{PTZ_NS}}}ContinuousMove")
        token = command.findtext(f"{{{PTZ_NS}}}ProfileToken") if command is not None else None
        if not token:
            raise LimitError("ContinuousMove requiere un perfil ONVIF.")
        velocity = command.find(f"{{{PTZ_NS}}}Velocity")
        pan_tilt = velocity.find(f"{{{SCHEMA_NS}}}PanTilt") if velocity is not None else None
        if pan_tilt is None or pan_tilt.get("space") not in (None, "", PAN_TILT_VELOCITY_SPACE):
            raise LimitError("ContinuousMove requiere velocidades en el espacio PanTilt genérico.")
        zoom = velocity.find(f"{{{SCHEMA_NS}}}Zoom")
        if zoom is not None and float(zoom.attrib["x"]) != 0:
            raise LimitError("La orden manual con límites solo admite movimiento PanTilt.")
        vx, vy = (float(pan_tilt.attrib[axis]) for axis in ("x", "y"))
        if any(not math.isfinite(value) or abs(value) > 1 for value in (vx, vy)):
            raise LimitError("Las velocidades PanTilt deben estar entre -1 y 1.")

        duration = MAX_MANUAL_PULSE_SECONDS
        timeout = command.findtext(f"{{{PTZ_NS}}}Timeout")
        if timeout is not None:
            try:
                duration = min(duration, ptz_timeout(timeout))
            except ValueError as exc:
                raise LimitError(str(exc)) from exc

        security = root.find(f"{soap}Header/{{{WSSE}}}Security")
        security_header = ET.tostring(security, encoding="unicode") if security is not None else ""
        await run_manual_pulse(
            client, path, headers, security_header, escape(token), (vx, vy, duration), limits,
            soap_namespace=soap_namespace,
        )
        body = (f'<s:Envelope xmlns:s="{soap_namespace}" xmlns:tptz="{PTZ_NS}">'
                '<s:Body><tptz:ContinuousMoveResponse/></s:Body></s:Envelope>')
        log_proxy_response(cam_name, 200, body)
        return Response(content=body, media_type="text/xml" if soap_namespace == SOAP11_NS else "application/soap+xml")

    async def execute_emulated_fov_move(
        client: httpx.AsyncClient, path: str, headers: dict,
        security_header: str, profile_token: str, dx: float, dy: float, *, security_factory=None,
        authenticate_forwarded=False, absolute=False, soap_namespace=SOAP_NS, exchanges=None,
    ):
        if move_lock.locked():
            logger.debug(f"[{cam_name}] Movimiento descartado: motor ocupado")
            return None

        async with move_lock:
            if cfg.get("ptz_model", "basic") not in ("basic", "spherical"):
                raise LimitError("ptz_model debe ser basic o spherical.")
            spherical = cfg.get("ptz_model", "basic") == "spherical" and not absolute
            movement_interrupted.clear()
            upstream_status = None
            if authenticate_forwarded:
                movement_interrupted.clear()
                upstream_status = await motion_status(
                    client, path, security_header, profile_token,
                    soap_namespace=soap_namespace, incoming_headers=headers,
                )
                if upstream_status.find(f"./{{{soap_namespace}}}Body/{{{PTZ_NS}}}GetStatusResponse") is None:
                    logger.warning("[%s] GetStatus devolvió %s al validar el movimiento", cam_name,
                                   get_soap_operation(ET.tostring(upstream_status)) or "SOAP inválido")
                    raise LimitError("La cámara no validó la autenticación del movimiento ONVIF.")
                if movement_interrupted.is_set():
                    raise LimitError("Se solicitó Stop mientras se comprobaba el movimiento.")
            model = None
            if spherical:
                try:
                    model = validate_spherical_config(cfg.get("spherical_ptz"))
                    if configured_limits(cfg) is None or "fov_absolute" not in cfg:
                        raise LimitError("El modelo esférico requiere límites PTZ y escalas FOV calibrados.")
                    if security_factory is None:
                        raise LimitError("El modelo esférico requiere credenciales ONVIF configuradas para consultar la inclinación.")
                    if upstream_status is None:
                        upstream_status = await motion_status(
                            client, path, security_factory(), profile_token, soap_namespace=soap_namespace,
                            incoming_headers=headers,
                        )
                    native_position = parse_position(upstream_status, require_generic_space=True)
                    _, source_tilt = spherical_position(model, native_position)
                    tilt = tilt_radians(model, source_tilt)
                    pan_angle, tilt_angle = unproject(model, 0.5 + dx, 0.5 - dy, tilt)
                    dx = pan_angle / math.radians(model["hfov_degrees"])
                    dy = tilt_angle / math.radians(model["vfov_degrees"]) * (-1 if model["tilt_invert"] else 1)
                    logger.info("[%s] Modelo esférico: tilt=%.2f° Δpan=%+.2f° Δtilt=%+.2f°",
                                cam_name, math.degrees(tilt), math.degrees(pan_angle), math.degrees(tilt_angle))
                except ValueError as exc:
                    raise LimitError(f"Calibración esférica inválida: {exc}") from exc
                if movement_interrupted.is_set():
                    raise LimitError("Se solicitó Stop mientras se comprobaba el movimiento.")
            limits = configured_limits(cfg)
            if absolute:
                if limits is not None:
                    raise LimitError("AbsoluteMove estimado es incompatible con los límites absolutos de la cámara.")
                position = estimate.at(asyncio.get_running_loop().time())
                if position is None:
                    await establish_position_reference(
                        client, path, headers, security_header, profile_token, soap_namespace,
                        security_factory, exchanges,
                    )
                    position = (0.0, 0.0)
                dx, dy = dx - position[0], dy - position[1]
            limited_axes = set()
            position = None
            if limits is not None:
                if any(not math.isfinite(value) or (not spherical and abs(value) > 1) for value in (dx, dy)):
                    raise LimitError("El desplazamiento FOV debe estar entre -1 y 1.")
                try:
                    scale = validate_fov_absolute(cfg.get("fov_absolute"))
                except ValueError as exc:
                    raise LimitError(
                        "El movimiento FOV con límites requiere escalas FOV: "
                        "usa la medición rápida y guarda las escalas; "
                        "pan_seconds, tilt_seconds y speed no definen la escala de posición."
                    ) from exc
                if abs(dx) <= 0.01 and abs(dy) <= 0.01:
                    return set()
                if upstream_status is not None:
                    position = parse_position(upstream_status, require_generic_space=True)
                else:
                    position = await limited_position(
                        client, path, security_factory() if security_factory else security_header, profile_token,
                        require_generic_space=True,
                    )
                bounded_dx, bounded_dy = clamp_fov_displacement(dx, dy, position, limits, scale)
                if bounded_dx != dx:
                    limited_axes.add("pan")
                if bounded_dy != dy:
                    limited_axes.add("tilt")
                dx, dy = bounded_dx, bounded_dy
                if not dx and not dy:
                    raise MovementAtLimit("Se alcanzó un límite PTZ; no se envió ninguna orden nueva.")
            if spherical or cfg.get("sequential_axes", False):
                moves = calculate_sequential_fov_moves(dx, dy, cfg)
            else:
                vx, vy, duration = calculate_fov_move(dx, dy, cfg)
                if limits is not None and duration:
                    speed = cfg.get("speed", 0.8)
                    max_vx = abs(speed * dx * cfg.get("pan_seconds", 1.6) / duration)
                    max_vy = abs(speed * dy * cfg.get("tilt_seconds", 0.9) / duration)
                    vx = math.copysign(min(abs(vx), max_vx), vx) if vx else 0.0
                    vy = math.copysign(min(abs(vy), max_vy), vy) if vy else 0.0
                moves = [(vx, vy, duration)] if duration else []
            if not moves:
                if limited_axes:
                    raise MovementTooSmall("El desplazamiento permitido es demasiado pequeño para el motor.")
                return set()

            feedback = (estimate is None and not absolute and cfg.get("position_feedback", True)
                        and "fov_absolute" in cfg)
            if feedback and security_factory is None and security_header:
                logger.warning("[%s] No se comprueba la posición final: configura onvif_password para renovar la autenticación.", cam_name)
                feedback = False
            feedback_target = None
            feedback_axes = ()
            if feedback:
                try:
                    feedback_scale = validate_fov_absolute(cfg.get("position_feedback_scale", cfg.get("fov_absolute")))
                except ValueError as exc:
                    raise LimitError(f"Escala FOV inválida para comprobar la posición final: {exc}") from exc
                if "position_feedback_scale" not in cfg:
                    logger.warning("[%s] La comprobación usa fov_absolute como aproximación; mide position_feedback_scale para mayor precisión.", cam_name)
                if position is None:
                    if upstream_status is None:
                        upstream_status = await motion_status(
                            client, path, security_factory() if security_factory else "", profile_token,
                            soap_namespace=soap_namespace, incoming_headers=headers,
                        )
                    position = parse_position(upstream_status, require_generic_space=True)
                feedback_target = (position[0] + dx * feedback_scale["pan_units_per_fov"],
                                   position[1] + dy * feedback_scale["tilt_units_per_fov"])
                feedback_axes = tuple(
                    axis for axis, target, units_per_fov in zip(
                        ("pan", "tilt"), feedback_target,
                        (feedback_scale["pan_units_per_fov"], feedback_scale["tilt_units_per_fov"]),
                        strict=True,
                    )
                    if abs(abs(target) - 1) <= 0.05 * abs(units_per_fov)
                )
                if not feedback_axes:
                    feedback_target = None

            await perform_timed_fov_moves(
                client, path, headers, security_header, profile_token, dx, dy, moves,
                security_factory=security_factory, soap_namespace=soap_namespace, exchanges=exchanges,
                rewrite_actions=absolute, settle_seconds=model["settle_seconds"] if model else 0,
            )
            if feedback_target is not None:
                previous_error = None
                for attempt in range(3):
                    actual = await settled_native_position(
                        client, path, headers, security_factory, profile_token, soap_namespace,
                    )
                    errors = tuple(
                        (target - measured) / units_per_fov if axis in feedback_axes else 0.0
                        for axis, target, measured, units_per_fov in zip(
                            ("pan", "tilt"), feedback_target, actual,
                            (feedback_scale["pan_units_per_fov"], feedback_scale["tilt_units_per_fov"]),
                            strict=True,
                        )
                    )
                    distance = max(abs(value) for value in errors)
                    tolerance = 0.05 if "position_feedback_scale" in cfg else 0.20
                    logger.info("[%s] Posición final objetivo=%s medida=%s error FOV=(%+.3f, %+.3f)",
                                cam_name, feedback_target, actual, *errors)
                    if distance <= tolerance:
                        break
                    if previous_error is not None and distance >= previous_error - 0.005:
                        raise LimitError("La corrección no redujo el error de posición; se detuvieron los intentos.")
                    if attempt == 2:
                        raise LimitError("La posición final sigue fuera de tolerancia tras dos correcciones.")
                    previous_error = distance
                    correction = tuple(math.copysign(min(abs(value), 0.10), value) if abs(value) > tolerance else 0
                                       for value in errors)
                    if limits is not None:
                        correction = clamp_fov_displacement(*correction, actual, limits, validate_fov_absolute(cfg["fov_absolute"]))
                    corrective_moves = calculate_sequential_fov_moves(*correction, cfg)
                    if not corrective_moves:
                        raise LimitError("La corrección necesaria no puede ejecutarse dentro de los límites.")
                    logger.warning("[%s] Corrigiendo posición FOV (%+.3f, %+.3f), intento %s/2",
                                   cam_name, *correction, attempt + 1)
                    await perform_timed_fov_moves(
                        client, path, headers, security_header, profile_token, *correction, corrective_moves,
                        security_factory=security_factory, soap_namespace=soap_namespace,
                        exchanges=exchanges, settle_seconds=model["settle_seconds"] if model else 0,
                    )
            if absolute and movement_interrupted.is_set():
                raise LimitError("Se interrumpió AbsoluteMove antes de llegar al destino.")
            return limited_axes

    async def establish_position_reference(client, path, headers, security_header, profile_token, soap_namespace,
                                           security_factory, exchanges):
        async def request(operation, parameters=""):
            if movement_interrupted.is_set():
                raise LimitError("Se interrumpió el retorno al preset de referencia.")
            security = security_factory() if security_factory is not None else security_header
            payload = (
                f'<s:Envelope xmlns:s="{soap_namespace}" xmlns:t="{PTZ_NS}"><s:Header>{security}</s:Header>'
                f'<s:Body><t:{operation}><t:ProfileToken>{profile_token}</t:ProfileToken>'
                f'{parameters}</t:{operation}></s:Body></s:Envelope>'
            )
            reply = await send_traced_soap(
                client, path, operation, payload.encode(), onvif_action_headers(soap_namespace, operation, headers),
                exchanges,
            )
            reply.raise_for_status()
            if get_soap_operation(reply.content) != f"{operation}Response":
                raise LimitError(f"La cámara no confirmó {operation} durante el retorno al preset.")
            return ET.fromstring(reply.content)

        result = await request("GetPresets")
        tokens = [preset.get("token") for preset in result.findall(f".//{{{PTZ_NS}}}GetPresetsResponse/{{{PTZ_NS}}}Preset")
                  if preset.get("token") and preset.findtext(f"{{{SCHEMA_NS}}}Name", "").strip() == reference_preset]
        if len(tokens) != 1:
            raise LimitError(f"No se encontró un único preset de referencia con el nombre {reference_preset}.")
        await request("GotoPreset", f"<t:PresetToken>{escape(tokens[0])}</t:PresetToken>")
        try:
            async with asyncio.timeout(10):
                while True:
                    await asyncio.sleep(0.25)
                    status = parse_camera_move_status(await request("GetStatus"))
                    if movement_interrupted.is_set():
                        raise LimitError("Se interrumpió el retorno al preset de referencia.")
                    if (status["pan_tilt"] or "").upper() == "IDLE":
                        estimate.reset()
                        return
        except TimeoutError as exc:
            raise LimitError("La cámara no confirmó que se detuvo en el preset de referencia.") from exc

    def check_calibration_origin(request: Request):
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != request.headers.get("host", "").lower():
                raise HTTPException(403, "Origen no permitido.")

    async def calibration_data(request: Request) -> dict:
        check_calibration_origin(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Se requiere application/json.")
        try:
            data = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "JSON inválido.") from exc
        if not isinstance(data, dict):
            raise HTTPException(400, "La petición debe ser un objeto JSON.")
        if not all(isinstance(value, str) and value for value in (
            data.get("username"), data.get("password"), data.get("profile", "profile_1")
        )):
            raise HTTPException(400, "Indica usuario, contraseña y perfil ONVIF.")
        return data

    def calibration_ptz_path() -> str:
        path = cfg.get("ptz_path", "/onvif/service")
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "?" in path or "#" in path:
            raise HTTPException(503, "ptz_path debe ser una ruta ONVIF absoluta.")
        return path

    async def send_traced_soap(client, path, operation, payload, headers, exchanges):
        url = f"{tapo_base_url}{path}"
        if exchanges is not None:
            exchange = {
                "operation": operation, "url": onvif_trace_text(url),
                "request_content_type": headers.get("content-type", ""), "request": onvif_trace_text(payload),
                "status": None, "response_content_type": "", "response": "",
            }
            exchanges.append(exchange)
        response = await request_upstream(client, cam_name, url, "POST", payload, headers)
        if exchanges is not None:
            exchange.update(status=response.status_code,
                            response_content_type=response.headers.get("content-type", ""),
                            response=onvif_trace_text(response.content))
        return response

    async def send_calibration_soap(client, data, path, namespace, operation, command, *, exchanges=None):
        envelope = ET.Element(f"{{{SOAP_NS}}}Envelope")
        header = ET.SubElement(envelope, f"{{{SOAP_NS}}}Header")
        header.append(username_security(data["username"], data["password"]))
        ET.SubElement(envelope, f"{{{SOAP_NS}}}Body").append(command)
        payload = ET.tostring(envelope, encoding="utf-8", xml_declaration=True)
        content_type = f'application/soap+xml; charset=utf-8; action="{namespace}/{operation}"'
        return await send_traced_soap(client, path, operation, payload, {"content-type": content_type}, exchanges)

    async def calibration_estimated_absolute(client, data, pan, tilt, *, space="", exchanges=None):
        if space not in ("", PAN_TILT_POSITION_SPACE, ESTIMATED_POSITION_SPACE):
            raise LimitError("AbsoluteMove requiere coordenadas relativas al preset de referencia.")

        def security_factory():
            return ET.tostring(username_security(data["username"], data["password"]), encoding="unicode")

        try:
            completed = await execute_emulated_fov_move(
                client, calibration_ptz_path(), {}, "", escape(data.get("profile", "profile_1")), pan, tilt,
                security_factory=security_factory, absolute=True, exchanges=exchanges,
            )
        except (httpx.HTTPError, RuntimeError) as exc:
            raise HTTPException(502, "La cámara no confirmó el movimiento absoluto estimado.") from exc
        if completed is None:
            raise LimitError("La cámara está ocupada.")
        return completed

    async def camera_ptz_request(client: httpx.AsyncClient, data: dict, operation: str,
                                 position: tuple[float, float] | None = None) -> ET.Element:
        command = ET.Element(f"{{{PTZ_NS}}}{operation}")
        ET.SubElement(command, f"{{{PTZ_NS}}}ProfileToken").text = data.get("profile", "profile_1")
        if position is not None:
            target = ET.SubElement(command, f"{{{PTZ_NS}}}Position")
            ET.SubElement(target, f"{{{SCHEMA_NS}}}PanTilt", x=str(position[0]), y=str(position[1]))
        try:
            for attempt in range(3 if operation == "GetStatus" else 1):
                try:
                    response = await send_calibration_soap(
                        client, data, calibration_ptz_path(), PTZ_NS, operation, command,
                    )
                    break
                except httpx.TransportError:
                    if operation != "GetStatus" or attempt == 2:
                        raise
                    logger.warning("[%s] GetStatus falló por conexión; reintentando", cam_name)
                    await asyncio.sleep(0.5)
            response.raise_for_status()
            root = ET.fromstring(response.content)
        except (httpx.HTTPError, ET.ParseError) as exc:
            logger.warning("[%s] Error en %s: %s", cam_name, operation, type(exc).__name__)
            raise HTTPException(502, f"No se pudo completar {operation}; revisa los logs y las capacidades ONVIF.") from exc
        if root.find(f".//{{{SOAP_NS}}}Fault") is not None:
            raise HTTPException(502, f"La cámara rechazó {operation} con un SOAP Fault; revisa las capacidades ONVIF.")
        if root.find(f".//{{{PTZ_NS}}}{operation}Response") is None:
            raise HTTPException(502, f"La cámara no devolvió una respuesta válida a {operation}.")
        return root

    async def diagnostic_soap_request(client, data, paths, namespace, operation, command, *, exchanges=None):
        for path in paths:
            try:
                response = await send_calibration_soap(
                    client, data, path, namespace, operation, command, exchanges=exchanges,
                )
            except httpx.RequestError as exc:
                raise HTTPException(502, f"No se pudo conectar a la cámara para ejecutar {operation}.") from exc
            if response.status_code in (401, 403):
                raise HTTPException(401, "La cámara rechazó las credenciales ONVIF.")
            if response.status_code in (404, 405, 501):
                continue
            try:
                root = ET.fromstring(response.content)
            except ET.ParseError:
                continue
            soap_fault = root.find(f"./{{{SOAP_NS}}}Body/{{{SOAP_NS}}}Fault")
            fault_values = soap_fault.iter(f"{{{SOAP_NS}}}Value") if soap_fault is not None else ()
            fault_codes = {
                (value.text or "").strip().rsplit(":", 1)[-1]
                for value in fault_values
            }
            if "NotAuthorized" in fault_codes or "FailedAuthentication" in fault_codes:
                raise HTTPException(401, "La cámara rechazó las credenciales ONVIF.")
            if "ActionNotSupported" in fault_codes and len(paths) > 1:
                continue
            if soap_fault is not None:
                raise HTTPException(502, f"La cámara devolvió un SOAP Fault para {operation}. Consulta la respuesta.")
            result = root.find(f"./{{{SOAP_NS}}}Body/{{{namespace}}}{operation}Response")
            if response.is_success and result is not None:
                return result
            if not response.is_success:
                raise HTTPException(502, f"La cámara rechazó la operación ONVIF {operation}.")
        raise HTTPException(502, f"La cámara no devolvió una respuesta ONVIF válida a {operation}.")

    async def camera_profiles(client, data, *, exchanges=None):
        capabilities = ET.Element(f"{{{DEVICE_NS}}}GetCapabilities")
        ET.SubElement(capabilities, f"{{{DEVICE_NS}}}Category").text = "Media"
        result = await diagnostic_soap_request(
            client, data, DEVICE_PATHS, DEVICE_NS, "GetCapabilities", capabilities, exchanges=exchanges,
        )
        address = result.findtext(f".//{{{SCHEMA_NS}}}Media/{{{SCHEMA_NS}}}XAddr", "").strip()
        try:
            endpoint = urlsplit(address)
        except ValueError as exc:
            raise HTTPException(502, "La cámara anunció una dirección del servicio Media no válida.") from exc
        if endpoint.scheme not in ("http", "https") or not endpoint.netloc:
            raise HTTPException(502, "La cámara no anunció un servicio Media ONVIF.")
        # Use the configured camera address even if the advertised XAddr points elsewhere.
        media_path = urlunsplit(("", "", endpoint.path or "/", endpoint.query, ""))
        return await diagnostic_soap_request(
            client, data, (media_path,), MEDIA_NS, "GetProfiles", ET.Element(f"{{{MEDIA_NS}}}GetProfiles"),
            exchanges=exchanges,
        )

    async def initialize_position_reference(username, password):
        if estimate is None:
            return
        if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
            logger.warning("[%s] No se pudo inicializar el preset %s: faltan credenciales ONVIF.", cam_name, reference_preset)
            return
        try:
            async with move_lock:
                movement_interrupted.clear()
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                    profiles = await camera_profiles(client, {"username": username, "password": password})
                    token = next((profile.get("token") for profile in profiles.findall(f"{{{MEDIA_NS}}}Profiles")
                                  if profile.get("token") and profile.find(f"{{{SCHEMA_NS}}}PTZConfiguration") is not None), None)
                    if token is None:
                        raise LimitError("La cámara no anunció ningún perfil ONVIF con PTZ.")
                    security = lambda: ET.tostring(username_security(username, password), encoding="unicode")
                    await establish_position_reference(client, calibration_ptz_path(), {}, "", escape(token),
                                                       SOAP_NS, security, None)
            logger.info("[%s] Posición PTZ inicializada en el preset %s.", cam_name, reference_preset)
        except (HTTPException, LimitError, httpx.HTTPError, ET.ParseError) as exc:
            estimate.invalidate()
            reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
            logger.warning("[%s] No se pudo inicializar el preset %s: %s", cam_name, reference_preset, reason)

    app.state.initialize_position_reference = initialize_position_reference

    @app.post("/calibration/profiles")
    async def calibration_profiles(request: Request):
        data = await calibration_data(request)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            result = await camera_profiles(client, data)
        return {"profiles": [
            {"token": profile.get("token"), "name": profile.findtext(f"{{{SCHEMA_NS}}}Name", "").strip(),
             "ptz": profile.find(f"{{{SCHEMA_NS}}}PTZConfiguration") is not None}
            for profile in result.findall(f"{{{MEDIA_NS}}}Profiles") if profile.get("token")
        ]}

    @app.post("/calibration/onvif")
    async def calibration_onvif(request: Request, response: Response):
        data = await calibration_data(request)
        operation = data.get("operation")
        if not isinstance(operation, str) or operation not in ONVIF_DIAGNOSTIC_OPERATIONS:
            raise HTTPException(400, "Selecciona una operación ONVIF de diagnóstico.")
        is_vector_move = operation in ONVIF_MOVE_ELEMENTS
        is_preset_move = operation == "GotoPreset"
        is_move = is_vector_move or is_preset_move
        needs_profile = is_move or operation in ("GetStatus", "GetPresets")
        if needs_profile and "profile" not in data:
            raise HTTPException(400, "Selecciona un perfil ONVIF con PTZ.")
        if is_preset_move:
            preset_token = data.get("preset_token")
            if not isinstance(preset_token, str) or not preset_token.strip():
                raise HTTPException(400, "Selecciona un preset de la cámara.")
        if is_vector_move:
            pan, tilt = calibration_coordinates(data)
            space = data.get("space", "")
            if not isinstance(space, str) or len(space) > 1024 or any(char.isspace() for char in space.strip()):
                raise HTTPException(400, "Introduce una URI de espacio ONVIF válida.")
            space = space.strip()
        response.headers["Cache-Control"] = "no-store"
        exchanges = []
        limits = None
        move_sent = False
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client, AsyncExitStack() as locks:
                if operation == "AbsoluteMove" and estimate is not None:
                    await calibration_estimated_absolute(client, data, pan, tilt, space=space, exchanges=exchanges)
                    return {"exchanges": exchanges, "error": None}
                if is_move:
                    if move_lock.locked():
                        raise HTTPException(409, "La cámara está ocupada.")
                    await locks.enter_async_context(move_lock)
                    limits = configured_limits(cfg)
                    if limits is not None and is_vector_move:
                        if operation == "RelativeMove":
                            raise HTTPException(409, "RelativeMove nativo no está disponible con límites PTZ activos. Para un desplazamiento con límites, usa el movimiento FOV.")
                        if space and space != PAN_TILT_POSITION_SPACE:
                            raise HTTPException(409, "El espacio de coordenadas no coincide con los límites PTZ.")
                        space = PAN_TILT_POSITION_SPACE
                        pan, tilt = clamp_position(pan, tilt, limits)
                if operation == "GetProfiles":
                    await camera_profiles(client, data, exchanges=exchanges)
                else:
                    namespace = ONVIF_DIAGNOSTIC_OPERATIONS[operation]
                    paths = DEVICE_PATHS if namespace == DEVICE_NS else (calibration_ptz_path(),)
                    command = ET.Element(f"{{{namespace}}}{operation}")
                    if operation == "GetCapabilities":
                        ET.SubElement(command, f"{{{namespace}}}Category").text = "All"
                    elif operation == "GetServices":
                        ET.SubElement(command, f"{{{namespace}}}IncludeCapability").text = "false"
                    elif needs_profile:
                        ET.SubElement(command, f"{{{namespace}}}ProfileToken").text = data["profile"]
                    if is_vector_move:
                        vector = ET.SubElement(command, f"{{{PTZ_NS}}}{ONVIF_MOVE_ELEMENTS[operation]}")
                        coordinates = {"x": str(pan), "y": str(tilt)}
                        if space:
                            coordinates["space"] = space
                        ET.SubElement(vector, f"{{{SCHEMA_NS}}}PanTilt", coordinates)
                    if is_preset_move:
                        ET.SubElement(command, f"{{{PTZ_NS}}}PresetToken").text = preset_token
                        if limits is not None or estimate is not None:
                            movement_interrupted.clear()
                        if limits is not None or (estimate is not None and preset_token not in preset_names.get(data["profile"], {})):
                            lookup = ET.Element(f"{{{PTZ_NS}}}GetPresets")
                            ET.SubElement(lookup, f"{{{PTZ_NS}}}ProfileToken").text = data["profile"]
                            presets = await diagnostic_soap_request(
                                client, data, paths, PTZ_NS, "GetPresets", lookup, exchanges=exchanges,
                            )
                            if estimate is not None:
                                remember_presets(data["profile"], presets)
                            if limits is not None:
                                validate_preset_position(presets, preset_token, limits)
                            if movement_interrupted.is_set():
                                raise LimitError("Se solicitó Stop mientras se comprobaba el preset.")
                    move_sent = is_move
                    result = await diagnostic_soap_request(
                        client, data, paths, namespace, operation, command, exchanges=exchanges,
                    )
                    if is_move:
                        mark_native_move(escape(data["profile"]))
                        if estimate is not None:
                            if is_preset_move and not movement_interrupted.is_set():
                                track_preset_recall(data["profile"], preset_token)
                            else:
                                estimate.invalidate()
                    if operation == "GetPresets":
                        if estimate is not None:
                            remember_presets(data["profile"], result)
                        return {"exchanges": exchanges, "error": None, "presets": [
                            {"token": preset.get("token"), "name": preset.findtext(f"{{{SCHEMA_NS}}}Name", "").strip()}
                            for preset in result.findall(f"{{{PTZ_NS}}}Preset") if preset.get("token")
                        ]}
        except HTTPException as exc:
            if estimate is not None and move_sent:
                estimate.invalidate()
            return {"exchanges": exchanges, "error": exc.detail}
        except LimitError as exc:
            return {"exchanges": exchanges, "error": str(exc)}
        return {"exchanges": exchanges, "error": None}

    async def stationary_position(client, data, ignore_move_status=False, before=None, axis=None):
        async def read():
            root = await camera_ptz_request(client, data, "GetStatus")
            position = parse_position(root)
            status = parse_camera_move_status(root)
            state = status["pan_tilt"]
            if (state is not None and state.upper() != "IDLE"
                    and not ignore_move_status and before is None):
                raise LimitError(
                    f"La cámara informa MoveStatus {state or '(vacío)'}, no IDLE. "
                    "Si has comprobado que está parada y su estado es incorrecto, "
                    "activa la opción para ignorar MoveStatus."
                )
            return position, status

        readings = []
        for attempt in range(17 if before is not None else 3):
            if attempt:
                await asyncio.sleep(0.5)
            if before is not None and movement_interrupted.is_set():
                raise LimitError("Se solicitó Stop durante la medición.")
            position, status = await read()
            state = status["pan_tilt"]
            if before is not None and state is not None and state.upper() != "IDLE" and not ignore_move_status:
                readings.clear()
                continue
            readings.append((position, status))
            readings = readings[-3:]
            if len(readings) < 3:
                continue
            positions = [item[0] for item in readings]
            stable = all(max(values) - min(values) <= 0.002 for values in zip(*positions))
            if before is None:
                if not stable:
                    raise LimitError("La posición de la cámara no es estable.")
                return readings[-1]
            if stable and abs(position[axis] - before[axis]) > 0.002:
                return readings[-1]
        if readings:
            position = readings[-1][0]
            raise LimitError(
                "No se observó un desplazamiento estable suficiente tras esperar. "
                f"Antes: pan {before[0]:.6f}, tilt {before[1]:.6f}; "
                f"última posición: pan {position[0]:.6f}, tilt {position[1]:.6f}."
            )
        raise LimitError("La cámara no informó una posición parada durante la espera.")

    async def get_snapshot(client: httpx.AsyncClient):
        url = cfg.get("snapshot_url", "")
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise HTTPException(503, "Configura snapshot_url HTTP(S) sin credenciales para esta cámara.")
        try:
            response = await client.get(url, headers={"Cache-Control": "no-cache"})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("[%s] Error al obtener snapshot: %s", cam_name, type(exc).__name__)
            raise HTTPException(502, "No se pudo obtener el snapshot; revisa snapshot_url y su acceso.") from exc
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if content_type not in ("image/jpeg", "image/png", "image/webp") or not response.content:
            raise HTTPException(502, "El endpoint de snapshot no devolvió una imagen JPEG, PNG o WebP.")
        if len(response.content) > 8 * 1024 * 1024:
            raise HTTPException(502, "El snapshot supera el límite de 8 MiB.")
        return response.content, content_type

    @app.get("/calibration")
    async def calibration_page():
        return Response(
            content=Path(__file__).with_name("calibration.html").read_text(encoding="utf-8"),
            media_type="text/html",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.get("/calibration/ptz-overlay.js")
    async def calibration_overlay_script():
        return Response(content=Path(__file__).with_name("ptz_overlay.js").read_text(encoding="utf-8"),
                        media_type="application/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    register_dahua_routes(app, cfg, check_calibration_origin, calibration_data)

    @app.get("/calibration/config")
    async def calibration_config(request: Request, response: Response):
        check_calibration_origin(request)
        try:
            document = await run_in_threadpool(read_config_document)
        except (OSError, UnicodeError) as exc:
            raise HTTPException(503, "No se pudo leer cameras.yaml.") from exc
        response.headers["Cache-Control"] = "no-store"
        return document

    @app.get("/calibration/projection")
    async def calibration_projection(request: Request):
        check_calibration_origin(request)
        return {"spherical": "spherical_ptz" in cfg,
                "ptz_model": cfg.get("ptz_model", "basic")}

    async def config_editor_data(request):
        check_calibration_origin(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Se requiere application/json.")
        try:
            data = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "JSON inválido.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("yaml"), str):
            raise HTTPException(400, "Introduce el contenido de cameras.yaml.")
        data["yaml"] = data["yaml"].replace("\r\n", "\n").replace("\r", "\n")
        try:
            cameras = await run_in_threadpool(validate_config_document, data["yaml"])
            data["yaml"].encode("utf-8")
        except (ValueError, OverflowError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return data, cameras

    @app.post("/calibration/config/validate")
    async def calibration_validate_config(request: Request):
        await config_editor_data(request)
        return {"valid": True}

    @app.put("/calibration/config")
    async def calibration_save_config(request: Request):
        data, edited_cameras = await config_editor_data(request)
        if not isinstance(data.get("revision"), str):
            raise HTTPException(400, "Recarga cameras.yaml antes de guardar.")
        if any(lock.locked() for lock in camera_locks.values()):
            raise HTTPException(409, "Hay una cámara ocupada. Intenta guardar cuando termine.")
        async with AsyncExitStack() as locks:
            for lock in camera_locks.values():
                await locks.enter_async_context(lock)
            try:
                saved = await run_in_threadpool(save_config_document, data["yaml"], data["revision"])
            except OSError as exc:
                raise HTTPException(503, "No se pudo guardar cameras.yaml.") from exc
            if not saved:
                raise HTTPException(409, "cameras.yaml cambió en otra sesión. Recarga el archivo antes de guardar.")

            restart_required = running_cameras.keys() != edited_cameras.keys()
            for name in running_cameras.keys() & edited_cameras.keys():
                active = running_cameras[name]
                updated = edited_cameras[name].copy()
                for key in ("ip", "proxy_port", "onvif_port", "position_reference_preset"):
                    default = 2020 if key == "onvif_port" else None
                    if active.get(key, default) != updated.get(key, default):
                        restart_required = True
                    if key in active:
                        updated[key] = active[key]
                    else:
                        updated.pop(key, None)
                active.clear()
                active.update(updated)
        return {**config_document(data["yaml"]), "restart_required": restart_required}

    @app.get("/calibration/snapshot")
    async def calibration_snapshot(request: Request):
        check_calibration_origin(request)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            image, content_type = await get_snapshot(client)
        return Response(image, media_type=content_type, headers={"Cache-Control": "no-store"})

    @app.get("/calibration/video")
    async def calibration_video(request: Request):
        check_calibration_origin(request)
        url = cfg.get("go2rtc_mse_url")
        if url is None:
            return {"mse_url": None}
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            valid = (parsed and parsed.scheme in ("ws", "wss") and parsed.hostname
                     and parsed.port != 0 and not parsed.username and not parsed.password
                     and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(503, "Configura una URL WebSocket MSE válida para esta cámara.")
        return {"mse_url": url}

    @app.post("/calibration/webrtc")
    async def calibration_webrtc(request: Request):
        check_calibration_origin(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Se requiere application/json.")
        try:
            data = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "JSON inválido.") from exc
        if (not isinstance(data, dict) or data.get("type") != "offer"
                or not isinstance(data.get("sdp"), str) or not 1 <= len(data["sdp"]) <= 65536):
            raise HTTPException(400, "Oferta WebRTC inválida.")

        base = cfg.get("go2rtc_url")
        stream = cfg.get("go2rtc_stream")
        try:
            parsed = urlsplit(base) if isinstance(base, str) else None
            valid = (parsed and parsed.scheme in ("http", "https") and parsed.hostname
                     and parsed.port != 0 and not parsed.username and not parsed.password
                     and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid or not isinstance(stream, str) or not stream.strip():
            raise HTTPException(503, "Configura go2rtc_url y go2rtc_stream para esta cámara.")
        candidate_host = cfg.get("go2rtc_webrtc_host")
        candidate_port = cfg.get("go2rtc_webrtc_port", 8555)
        candidate = None
        if candidate_host is not None:
            if (not isinstance(candidate_host, str) or not candidate_host.strip()
                    or type(candidate_port) is not int or not 1 <= candidate_port <= 65535):
                raise HTTPException(503, "Configura un host y un puerto WebRTC válidos para go2rtc.")
            host = candidate_host.strip()
            try:
                address = str(ipaddress.ip_address(host))
            except ValueError:
                try:
                    endpoints = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                        host, candidate_port, type=socket.SOCK_DGRAM, proto=socket.IPPROTO_UDP,
                    ), timeout=3.0)
                    endpoint = min(endpoints, key=lambda item: item[0] != socket.AF_INET)
                except (asyncio.TimeoutError, OSError, ValueError) as exc:
                    raise HTTPException(503, "No se pudo resolver el host WebRTC de go2rtc desde el proxy.") from exc
                address = endpoint[4][0]
            candidate = f"candidate:lan 1 udp 2130706431 {address} {candidate_port} typ host"
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                response = await client.post(
                    base.rstrip("/") + "/api/webrtc", params={"src": stream},
                    json={"type": "offer", "sdp": data["sdp"]},
                )
                response.raise_for_status()
                answer = response.json()
            if (not isinstance(answer, dict) or answer.get("type") != "answer"
                    or not isinstance(answer.get("sdp"), str) or not answer["sdp"]):
                raise ValueError("Respuesta WebRTC inválida")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("[%s] Error al negociar WebRTC con go2rtc: %s", cam_name, type(exc).__name__)
            raise HTTPException(502, "No se pudo abrir el vídeo en go2rtc; revisa el flujo y la conexión.") from exc
        return {"type": "answer", "sdp": answer["sdp"], "candidate": candidate}

    @app.post("/calibration/move")
    async def calibration_move(request: Request):
        data = await calibration_data(request)
        username, password = data["username"], data["password"]
        profile = data.get("profile", "profile_1")
        x, y = data.get("x"), data.get("y")
        try:
            dx, dy = normalized_translation_to_fov(x, y)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if abs(dx) <= 0.01 and abs(dy) <= 0.01:
            raise HTTPException(400, "El desplazamiento es demasiado pequeño.")
        snapshots = data.get("snapshots", True)
        if not isinstance(snapshots, bool):
            raise HTTPException(400, "snapshots debe ser booleano.")
        path = calibration_ptz_path()
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        def security_factory():
            return ET.tostring(username_security(username, password), encoding="unicode")

        images = {}
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                if snapshots:
                    before, before_type = await get_snapshot(client)
                    images["before"] = f"data:{before_type};base64,{base64.b64encode(before).decode()}"
                limited_axes = await execute_emulated_fov_move(
                    client, path, {}, "", escape(profile), dx, dy, security_factory=security_factory,
                )
                if limited_axes is None:
                    raise HTTPException(409, "La cámara está ocupada.")
                if snapshots:
                    await asyncio.sleep(0.5)
                    try:
                        after, after_type = await get_snapshot(client)
                    except HTTPException as exc:
                        raise HTTPException(exc.status_code, f"El movimiento se ejecutó, pero falló la captura posterior: {exc.detail}") from exc
                    images["after"] = f"data:{after_type};base64,{base64.b64encode(after).decode()}"
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (httpx.HTTPError, RuntimeError) as exc:
            logger.exception("[%s] Error durante calibración PTZ", cam_name)
            raise HTTPException(502, "Falló el movimiento o Stop; comprueba la cámara y los logs.") from exc
        return {
            **images,
            "x": x,
            "y": y,
            "limited_axes": sorted(limited_axes),
            "may_still_move": False,
        }

    @app.post("/calibration/manual-move")
    async def calibration_manual_move(request: Request):
        data = await calibration_data(request)
        x, y = data.get("x"), data.get("y")
        if type(x) is not int or type(y) is not int or abs(x) + abs(y) != 1:
            raise HTTPException(400, "Selecciona una dirección de pan o tilt.")
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        async with move_lock:
            movement_interrupted.clear()
            try:
                limits = configured_limits(cfg)
                path = calibration_ptz_path()

                def security_factory():
                    token = username_security(data["username"], data["password"])
                    return ET.tostring(token, encoding="unicode")

                pulse = (x * FRIGATE_ARROW_SPEED, y * FRIGATE_ARROW_SPEED, MAX_MANUAL_PULSE_SECONDS)
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                    moved = await run_manual_pulse(
                        client, path, {}, "", escape(data.get("profile", "profile_1")), pulse, limits,
                        security_factory=security_factory,
                    )
            except LimitError as exc:
                raise HTTPException(409, str(exc)) from exc
            except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                raise HTTPException(502, "La cámara no confirmó el movimiento manual o su detención.") from exc
        return {"moved": moved}

    @app.post("/calibration/status")
    async def calibration_status(request: Request):
        data = await calibration_data(request)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            root = await camera_ptz_request(client, data, "GetStatus")
        try:
            position = (estimate.at(asyncio.get_running_loop().time())
                        if estimate is not None else parse_position(root))
        except LimitError as exc:
            logger.warning("[%s] GetStatus no contiene una posición PanTilt válida", cam_name)
            raise HTTPException(502, "La cámara no devolvió una posición PanTilt válida.") from exc
        state = parse_camera_move_status(root)
        pan, tilt = position if position is not None else (None, None)
        result = {
            "pan": pan, "tilt": tilt,
            **({"position_estimated": True, "reference_preset": reference_preset} if estimate is not None else {}),
            "move_status": state,
            "effective_move_status": effective_move_status(state, position, escape(data.get("profile", "profile_1"))),
        }
        if "spherical_ptz" in cfg:
            try:
                model = validate_spherical_config(cfg.get("spherical_ptz"))
                proxy_source = "estimated" if estimate is not None else "native"
                if position is None:
                    raise LimitError(f"La posición del proxy no tiene referencia; vuelve al preset {reference_preset}.")
                if proxy_source == "native":
                    position = parse_position(root, require_generic_space=True)
                grid_reference = cfg["spherical_ptz"].get("grid_reference_preset")
                legacy_source = cfg["spherical_ptz"].get("grid_position_source")
                if grid_reference is not None and (proxy_source != "estimated" or grid_reference != reference_preset):
                    raise LimitError("Marca el horizonte de nuevo para la referencia de posición actual.")
                if legacy_source == "native" and proxy_source == "estimated":
                    raise LimitError("Marca el horizonte de nuevo para la posición estimada del proxy.")
                if legacy_source == "estimated" and proxy_source == "native":
                    model = {**model, "grid_tilt_scale_mode": "fixed"}
                elif proxy_source == "estimated" or model["grid_tilt_scale_mode"] != "fov":
                    model = {**model, "tilt_zero_position": model["grid_tilt_zero_position"],
                             "tilt_degrees_per_unit": model["grid_tilt_degrees_per_unit"]}
                else:
                    model = {**model, "grid_tilt_scale_mode": "fixed"}
                model = {**model, "position_source": proxy_source}
                source_pan, source_tilt = position
                tilt = tilt_radians(model, source_tilt)
                pan_angle = None
                if model["position_source"] == "estimated":
                    pan_angle = source_pan * math.radians(model["hfov_degrees"])
                elif "fov_absolute" in cfg:
                    scale = validate_fov_absolute(cfg["fov_absolute"])
                    pan_angle = source_pan / scale["pan_units_per_fov"] * math.radians(model["hfov_degrees"])
                if pan_angle is not None:
                    if not math.isfinite(pan_angle):
                        raise ValueError("La escala FOV de pan produce un ángulo no válido.")
                    pan_angle = math.remainder(pan_angle, 2 * math.pi)
                key = (tuple(sorted(model.items())), tilt, pan_angle)
                if grid_cache["key"] != key:
                    grid_cache.update(key=key, value=spherical_grid(model, tilt, pan_angle or 0))
                fx, fy = focal_lengths(model)
                result["spherical_grid"] = {"tilt_degrees": math.degrees(tilt), "lines": grid_cache["value"],
                                            "cx": model["cx"], "cy": model["cy"], "pan_position": source_pan,
                                            "tilt_position": source_tilt, "tilt_zero_position": model["tilt_zero_position"],
                                            "position_source": model["position_source"], "pan_tracks": pan_angle is not None,
                                            "tilt_degrees_per_unit": model["tilt_degrees_per_unit"],
                                            "tilt_scale_mode": model["grid_tilt_scale_mode"],
                                            "motion_position_source": cfg["spherical_ptz"].get("position_source", "native"),
                                            "pan_degrees": math.degrees(pan_angle) if pan_angle is not None else None,
                                            "intrinsics": {"fx": fx, "fy": fy, "cx": model["cx"], "cy": model["cy"],
                                                           "k1": model["k1"], "k2": model["k2"], "k3": model["k3"],
                                                           "hfov_degrees": model["hfov_degrees"], "vfov_degrees": model["vfov_degrees"]}}
            except (ValueError, LimitError) as exc:
                result["spherical_grid_error"] = str(exc)
        return result

    @app.post("/calibration/grid/horizon")
    async def calibration_grid_horizon(request: Request):
        data = await calibration_data(request)
        if move_lock.locked():
            raise HTTPException(409, "Espera a que termine el movimiento antes de marcar el horizonte.")
        async with move_lock:
            try:
                model = validate_spherical_config(cfg.get("spherical_ptz"))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                root = await camera_ptz_request(client, data, "GetStatus")
            now = asyncio.get_running_loop().time()
            try:
                position = (estimate.at(now) if estimate is not None
                            else parse_position(root, require_generic_space=True))
            except LimitError as exc:
                raise HTTPException(409, str(exc)) from exc
            if position is None:
                raise HTTPException(409, f"Vuelve al preset de referencia {reference_preset} antes de marcar el horizonte.")
            if estimate is not None and estimate.motion is not None:
                _, started, duration = estimate.motion
                if duration is None or now < started + duration:
                    raise HTTPException(409, "Espera a que termine el movimiento antes de marcar el horizonte.")
            source = "estimated" if estimate is not None else "native"
            changes = {"grid_reference_preset": reference_preset if estimate is not None else None,
                       "grid_tilt_zero_position": position[1],
                       "grid_tilt_scale_mode": "fov" if estimate is not None else "fixed",
                       "grid_tilt_degrees_per_unit": (model["vfov_degrees"] * (-1 if model["tilt_invert"] else 1)
                                                      if estimate is not None else model["tilt_degrees_per_unit"])}
            updated = {**cfg["spherical_ptz"], **changes}
            updated.pop("grid_position_source", None)
            if updated["grid_reference_preset"] is None:
                updated.pop("grid_reference_preset")
            try:
                validate_spherical_config(updated)
                await run_in_threadpool(save_camera_grid_calibration, cam_name, changes)
            except (OSError, ValueError) as exc:
                raise HTTPException(503, "No se pudo guardar la calibración del horizonte.") from exc
            cfg["spherical_ptz"] = updated
        return {"position": position[1], "position_source": source, "reference_preset": reference_preset}

    @app.post("/calibration/measure-fov")
    async def calibration_measure_fov(request: Request):
        data = await calibration_data(request)
        axis, direction = data.get("axis"), data.get("direction")
        if axis not in ("pan", "tilt") or type(direction) is not int or direction not in (-1, 1):
            raise HTTPException(400, "Indica pan o tilt y una dirección -1 o 1.")
        if data.get("confirm_unbounded") is not True:
            raise HTTPException(400, "Confirma que el pulso se enviará sin aplicar límites PTZ.")
        ignore_move_status = data.get("ignore_move_status", False)
        if not isinstance(ignore_move_status, bool):
            raise HTTPException(400, "La opción para ignorar MoveStatus debe ser booleana.")
        seconds = cfg.get(f"{axis}_seconds", 1.6 if axis == "pan" else 0.9)
        speed = cfg.get("speed", 0.8)
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds) or seconds <= 0
                or isinstance(speed, bool) or not isinstance(speed, (int, float))
                or not math.isfinite(speed) or not 0 < speed <= 1):
            raise HTTPException(503, "Configura tiempos FOV positivos y una velocidad entre 0 y 1.")
        fraction = 0.1 * direction
        dx, dy = (fraction, 0.0) if axis == "pan" else (0.0, fraction)
        vx, vy, duration = calculate_fov_move(dx, dy, cfg)
        if not (vx or vy) or not 0 < duration <= 5:
            raise HTTPException(503, "El pulso calculado es demasiado corto o supera los 5 segundos.")
        path = calibration_ptz_path()
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        profile = escape(data.get("profile", "profile_1"))
        headers = {"content-type": "application/soap+xml; charset=utf-8"}

        def security_factory():
            return ET.tostring(username_security(data["username"], data["password"]), encoding="unicode")

        async with move_lock:
            movement_interrupted.clear()
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                try:
                    before, before_status = await stationary_position(client, data, ignore_move_status)
                except LimitError as exc:
                    raise HTTPException(409, f"No se envió ningún pulso: {exc}") from exc
                if movement_interrupted.is_set():
                    raise HTTPException(409, "No se envió ningún pulso: se solicitó Stop.")
                try:
                    await perform_timed_fov_moves(
                        client, path, headers, "", profile, dx, dy, [(vx, vy, duration)],
                        security_factory=security_factory,
                    )
                    await asyncio.sleep(0.5)
                    index = 0 if axis == "pan" else 1
                    after, after_status = await stationary_position(
                        client, data, ignore_move_status, before=before, axis=index,
                    )
                    if movement_interrupted.is_set():
                        raise LimitError("Se solicitó Stop durante la medición.")
                    delta = after[index] - before[index]
                    if (not math.isfinite(delta) or abs(delta) <= 0.002
                            or abs(after[1 - index] - before[1 - index]) > 0.002):
                        raise LimitError(
                            "El desplazamiento del eje medido es insuficiente o cambió el otro eje. "
                            f"Antes: pan {before[0]:.6f}, tilt {before[1]:.6f}; "
                            f"después: pan {after[0]:.6f}, tilt {after[1]:.6f}."
                        )
                except HTTPException as exc:
                    raise HTTPException(exc.status_code, f"La cámara pudo moverse; no se obtuvo la medida: {exc.detail}") from exc
                except (LimitError, httpx.HTTPError, RuntimeError) as exc:
                    logger.warning("[%s] Medición PTZ fallida: %s", cam_name, str(exc))
                    raise HTTPException(502, f"La cámara pudo moverse; no se obtuvo la medida: {exc}") from exc
        return {
            "axis": axis, "fraction": fraction,
            "before": {"pan": before[0], "tilt": before[1], "move_status": before_status},
            "after": {
                "pan": after[0], "tilt": after[1], "move_status": after_status,
                "effective_move_status": effective_move_status(after_status, after, profile),
            },
            "delta": delta,
            "units_per_fov": delta / fraction,
            "velocity": vx if axis == "pan" else vy, "duration": duration,
        }

    @app.get("/calibration/limits")
    async def calibration_limits(request: Request):
        check_calibration_origin(request)
        try:
            limits = configured_limits(cfg)
        except LimitError as exc:
            raise HTTPException(503, str(exc)) from exc
        return {"limits": limits, "presets": limit_corner_presets(limits, cfg)}

    async def update_limits(data, limits):
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        async with move_lock:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                root = await camera_ptz_request(client, data, "GetStatus")
            try:
                parse_position(root)
                await run_in_threadpool(save_camera_limits, cam_name, limits)
            except LimitError as exc:
                raise HTTPException(502, str(exc)) from exc
            except (OSError, ValueError, RoundTripYAMLError) as exc:
                logger.warning("[%s] No se pudieron guardar los límites: %s", cam_name, type(exc).__name__)
                raise HTTPException(503, "No se pudieron guardar los límites en cameras.yaml; revisa permisos y configuración.") from exc
            if limits is None:
                cfg.pop("ptz_limits", None)
            else:
                cfg["ptz_limits"] = limits
        return {"limits": limits, "presets": limit_corner_presets(limits, cfg)}

    @app.post("/calibration/limits")
    async def calibration_save_limits(request: Request):
        data = await calibration_data(request)
        try:
            limits = validate_limits(data.get("limits"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return await update_limits(data, limits)

    @app.post("/calibration/limits/disable")
    async def calibration_disable_limits(request: Request):
        data = await calibration_data(request)
        return await update_limits(data, None)

    @app.get("/calibration/fov-absolute")
    async def calibration_get_fov_absolute(request: Request):
        check_calibration_origin(request)
        if "fov_absolute" not in cfg:
            return {"fov_absolute": None}
        try:
            return {"fov_absolute": validate_fov_absolute(cfg["fov_absolute"])}
        except ValueError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.post("/calibration/fov-absolute")
    async def calibration_save_fov_absolute(request: Request):
        data = await calibration_data(request)
        try:
            scale = validate_fov_absolute(data.get("fov_absolute"))
            feedback_scale = (validate_fov_absolute(data["position_feedback_scale"])
                              if "position_feedback_scale" in data else None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        async with move_lock:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                root = await camera_ptz_request(client, data, "GetStatus")
            try:
                parse_position(root)
                if feedback_scale is not None or "position_feedback_scale" in cfg:
                    await run_in_threadpool(save_camera_fov_scales, cam_name, scale, feedback_scale)
                else:
                    await run_in_threadpool(save_camera_setting, cam_name, "fov_absolute", scale)
            except LimitError as exc:
                raise HTTPException(502, str(exc)) from exc
            except (OSError, ValueError, RoundTripYAMLError) as exc:
                logger.warning("[%s] No se pudieron guardar las escalas FOV: %s", cam_name, type(exc).__name__)
                raise HTTPException(503, "No se pudieron guardar las escalas FOV en cameras.yaml.") from exc
            cfg["fov_absolute"] = scale
            if feedback_scale is None:
                cfg.pop("position_feedback_scale", None)
            else:
                cfg["position_feedback_scale"] = feedback_scale
        return {"fov_absolute": scale, **({"position_feedback_scale": feedback_scale} if feedback_scale else {})}

    @app.post("/calibration/absolute")
    async def calibration_absolute(request: Request):
        data = await calibration_data(request)
        limit_preset = data.get("limit_preset")
        if limit_preset is None:
            pan, tilt = calibration_coordinates(data)
        elif limit_preset not in ("min", "max", "bottom_left", "top_right"):
            raise HTTPException(400, "Selecciona un preset de límites válido.")
        if estimate is not None:
            if limit_preset is not None:
                raise HTTPException(409, "Los presets de límites usan coordenadas absolutas de la cámara.")
            try:
                async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                    await calibration_estimated_absolute(client, data, pan, tilt)
            except LimitError as exc:
                raise HTTPException(409, str(exc)) from exc
            return {
                "message": "Movimiento absoluto estimado completado.",
                "pan": pan, "tilt": tilt, "limited_axes": [],
            }
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        async with move_lock:
            try:
                limits = configured_limits(cfg)
            except LimitError as exc:
                raise HTTPException(409, str(exc)) from exc
            limited_axes = []
            if limit_preset is not None:
                if limits is None:
                    raise HTTPException(409, "No hay límites PTZ guardados para esta cámara.")
                if limit_preset in ("min", "max"):
                    pan, tilt = limits[f"pan_{limit_preset}"], limits[f"tilt_{limit_preset}"]
                else:
                    target = limit_corner_presets(limits, cfg)[limit_preset]
                    pan, tilt = target["pan"], target["tilt"]
            elif limits is not None:
                target_pan, target_tilt = clamp_position(pan, tilt, limits)
                if target_pan != pan:
                    limited_axes.append("pan")
                if target_tilt != tilt:
                    limited_axes.append("tilt")
                pan, tilt = target_pan, target_tilt
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                await camera_ptz_request(client, data, "AbsoluteMove", (pan, tilt))
            mark_native_move(escape(data.get("profile", "profile_1")))
        return {
            "message": "Orden AbsoluteMove aceptada; la cámara podría seguir moviéndose.",
            "pan": pan, "tilt": tilt, "limited_axes": limited_axes,
        }

    @app.api_route("/{path:path}", methods=["POST", "GET"])
    async def onvif_proxy(request: Request, path: str):
        body = await request.body()
        operation = get_soap_operation(body) or get_soap_action(request.headers)
        operation_label = f" operación={operation}" if operation else ""
        logger.info(
            "[%s] -> Cliente: %s /%s%s",
            cam_name,
            request.method,
            path,
            operation_label,
        )
        log_body(logging.DEBUG, f"[{cam_name}] Petición del cliente", body)
        forward_headers = {
            k: v for k, v in request.headers.items()
            if k.lower() not in ("host", "content-length")
        }

        upstream_url = f"{tapo_base_url}/{path}"
        estimated_absolute = operation == "AbsoluteMove" and estimate is not None
        async with httpx.AsyncClient(timeout=10.0) as client, AsyncExitStack() as locks:
            try:
                guarded_operations = ("RelativeMove", "ContinuousMove", "AbsoluteMove", "GotoPreset", "GotoHomePosition", "GeoMove")
                if operation == "Stop" and move_lock.locked():
                    movement_interrupted.set()
                if move_lock.locked() and operation in guarded_operations:
                    raise LimitError("La cámara está ocupada.")
                limits = configured_limits(cfg) if operation in guarded_operations else None
                if limits is not None and operation in ("GotoHomePosition", "GeoMove"):
                    raise LimitError("La operación no permite supervisar los límites PTZ.")
                if limits is not None and operation == "ContinuousMove":
                    await locks.enter_async_context(move_lock)
                    movement_interrupted.clear()
                    try:
                        return await execute_limited_continuous_move(client, f"/{path}", body, forward_headers, limits)
                    except (asyncio.TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                        raise LimitError("La cámara no confirmó el movimiento manual o su detención.") from exc
                # Keep preset edits from racing with the destination check and recall.
                if ("ptz_limits" in cfg or estimate is not None) and operation in ("GotoPreset", "SetPreset", "RemovePreset"):
                    if move_lock.locked():
                        raise LimitError("La cámara está ocupada.")
                    await locks.enter_async_context(move_lock)
                    if estimate is not None and operation == "GotoPreset":
                        movement_interrupted.clear()
                if limits is not None and operation == "GotoPreset":
                    movement_interrupted.clear()
                    await check_preset_limits(client, upstream_url, body, forward_headers, limits)
                    if movement_interrupted.is_set():
                        raise LimitError("Se solicitó Stop mientras se comprobaba el preset.")
                if limits is not None and operation == "RelativeMove":
                    root = ET.fromstring(body)
                    if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None:
                        raise LimitError("No se puede modificar un movimiento firmado.")
                if limits is not None and operation == "AbsoluteMove" and not estimated_absolute:
                    root = ET.fromstring(body)
                    target = root.find(f".//{{{PTZ_NS}}}Position/{{{SCHEMA_NS}}}PanTilt")
                    if target is not None:
                        space = target.get("space")
                        if space and space != PAN_TILT_POSITION_SPACE:
                            raise LimitError("El espacio de coordenadas no coincide con los límites PTZ.")
                        pan, tilt = float(target.attrib["x"]), float(target.attrib["y"])
                        if not math.isfinite(pan) or not math.isfinite(tilt):
                            raise LimitError("El destino PTZ no es válido.")
                        target_pan, target_tilt = clamp_position(pan, tilt, limits)
                        if (target_pan, target_tilt) != (pan, tilt):
                            if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None:
                                raise LimitError("No se puede modificar un movimiento firmado.")
                            target.set("x", str(target_pan))
                            target.set("y", str(target_tilt))
                            body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                            logger.info("[%s] Destino AbsoluteMove ajustado a los límites PTZ", cam_name)
            except (LimitError, ET.ParseError, KeyError, ValueError) as exc:
                logger.warning("[%s] Movimiento ONVIF rechazado: %s", cam_name, str(exc))
                if isinstance(exc, LimitError):
                    acknowledgement = runtime_acknowledgement(operation, body, str(exc))
                    if acknowledgement is not None:
                        return acknowledgement
                reason = (
                    f"PTZ move rejected: {exc}" if operation in ("ContinuousMove", "GotoPreset") and isinstance(exc, LimitError)
                    else "PTZ move rejected by configured limits."
                )
                return soap_fault_response(cam_name, reason)
            if operation == "RelativeMove" or estimated_absolute:
                try:
                    soap_namespace = SOAP_NS
                    if estimated_absolute:
                        root = ET.fromstring(body)
                        soap_namespace = root.tag.removeprefix("{").removesuffix("}Envelope")
                        if soap_namespace not in (SOAP_NS, SOAP11_NS):
                            raise LimitError("AbsoluteMove requiere un sobre SOAP válido.")
                        command = root.find(f"./{{{soap_namespace}}}Body/{{{PTZ_NS}}}AbsoluteMove")
                        if command is None:
                            raise LimitError("No se encontró la orden AbsoluteMove.")
                        token = command.findtext(f"{{{PTZ_NS}}}ProfileToken")
                        destination = command.find(f"{{{PTZ_NS}}}Position")
                        target = destination.find(f"{{{SCHEMA_NS}}}PanTilt") if destination is not None else None
                        if not token or target is None or destination.find(f"{{{SCHEMA_NS}}}Zoom") is not None:
                            raise LimitError("AbsoluteMove estimado requiere un perfil y un destino PanTilt.")
                        if target.get("space") not in (None, "", PAN_TILT_POSITION_SPACE, ESTIMATED_POSITION_SPACE):
                            raise LimitError("AbsoluteMove requiere coordenadas relativas al preset de referencia.")
                        dx, dy = (float(target.attrib[axis]) for axis in ("x", "y"))
                        if not all(-1 <= value <= 1 for value in (dx, dy)):
                            raise LimitError("Pan y tilt deben ser números entre -1 y 1.")
                        security = root.find(f"./{{{soap_namespace}}}Header/{{{WSSE}}}Security")
                        sec_header = ET.tostring(security, encoding="unicode") if security is not None else ""
                    else:
                        sec_header, token, dx, dy = extract_soap_parts(body)
                        try:
                            fov_dx, fov_dy = normalized_translation_to_fov(dx, dy)
                        except ValueError as exc:
                            raise LimitError(str(exc)) from exc
                        logger.info("[%s] RelativeMove normalizado (%+.3f, %+.3f) -> FOV (%+.3f, %+.3f)",
                                    cam_name, dx, dy, fov_dx, fov_dy)
                        dx, dy = fov_dx, fov_dy
                    security_factory = None
                    if onvif_password is not None or estimated_absolute:
                        root = ET.fromstring(body)
                        if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None:
                            raise LimitError("No se puede modificar un movimiento firmado.")
                    if onvif_password is not None:
                        security = root.find(f"./{{{soap_namespace}}}Header/{{{WSSE}}}Security")
                        username = (
                            security.findtext(f"./{{{WSSE}}}UsernameToken/{{{WSSE}}}Username")
                            if security is not None else None
                        )
                        if not username:
                            raise LimitError("El movimiento requiere un UsernameToken ONVIF.")
                        sec_header = ET.tostring(security, encoding="unicode")

                        def security_factory():
                            return ET.tostring(username_security(username, onvif_password), encoding="unicode")

                    limited_axes = await execute_emulated_fov_move(
                        client, f"/{path}", forward_headers, sec_header, escape(token), dx, dy,
                        security_factory=security_factory, authenticate_forwarded=security_factory is not None,
                        absolute=estimated_absolute, soap_namespace=soap_namespace,
                    )
                    if limited_axes is None:
                        raise LimitError("La cámara está ocupada.")
                    if limited_axes:
                        logger.info("[%s] FOV limitado en: %s", cam_name, ", ".join(sorted(limited_axes)))
                except (MovementTooSmall, MovementAtLimit) as exc:
                    if operation != "RelativeMove":
                        logger.warning("[%s] %s rechazado: %s", cam_name, operation, str(exc))
                        acknowledgement = runtime_acknowledgement(operation, body, str(exc))
                        if acknowledgement is not None:
                            return acknowledgement
                        return soap_fault_response(cam_name, f"PTZ move rejected: {exc}")
                    logger.info("[%s] RelativeMove sin movimiento: %s", cam_name, str(exc))
                except LimitError as exc:
                    logger.warning("[%s] %s rechazado: %s", cam_name, operation, str(exc))
                    acknowledgement = runtime_acknowledgement(operation, body, str(exc))
                    if acknowledgement is not None:
                        return acknowledgement
                    return soap_fault_response(cam_name, f"PTZ move rejected: {exc}")
                except (ET.ParseError, KeyError, TypeError, ValueError):
                    return soap_fault_response(cam_name, "La petición de movimiento no es válida.")
                except (httpx.HTTPError, RuntimeError) as exc:
                    logger.warning(
                        "[%s] %s failed upstream (%s): %s",
                        cam_name, operation,
                        type(exc).__name__,
                        str(exc),
                    )
                    acknowledgement = runtime_acknowledgement(operation, body, type(exc).__name__)
                    if acknowledgement is not None:
                        return acknowledgement
                    if operation != "RelativeMove":
                        return soap_fault_response(
                            cam_name, "The ONVIF camera could not complete the PTZ move."
                        )
                    # A RelativeMove response acknowledges processing, not a verified
                    # displacement. Keep the client's tracking queue alive; the
                    # original failure and any uncertain position remain recorded.
                    logger.warning("[%s] RelativeMove no confirmado; se devuelve respuesta compatible con autotracking", cam_name)
                response_xml = RELATIVE_MOVE_RESPONSE
                if estimated_absolute:
                    response_xml = (f'<s:Envelope xmlns:s="{soap_namespace}" xmlns:t="{PTZ_NS}"><s:Body>'
                                    '<t:AbsoluteMoveResponse/></s:Body></s:Envelope>')
                media_type = "text/xml" if soap_namespace == SOAP11_NS else "application/soap+xml"
                log_proxy_response(cam_name, 200, response_xml)
                return Response(content=response_xml, media_type=media_type)

            sent_at = asyncio.get_running_loop().time()
            try:
                resp = await request_upstream_with_retry(
                    client,
                    cam_name,
                    upstream_url,
                    request.method,
                    body,
                    forward_headers,
                )
            except httpx.HTTPError as exc:
                if estimate is not None and operation in (*guarded_operations, "Stop"):
                    estimate.invalidate()
                logger.warning(
                    "[%s] ONVIF upstream failed (%s): %s",
                    cam_name,
                    type(exc).__name__,
                    str(exc),
                )
                if operation == "GetStatus":
                    return unavailable_status(body)
                acknowledgement = runtime_acknowledgement(operation, body, type(exc).__name__)
                if acknowledgement is not None:
                    return acknowledgement
                if request.method == "POST":
                    return soap_fault_response(
                        cam_name, "The ONVIF camera did not return a response."
                    )
                raise HTTPException(
                    status_code=502, detail="The ONVIF camera did not return a response."
                ) from exc

            if request.method == "POST" and not is_soap_envelope(resp.content):
                logger.warning(
                    "[%s] ONVIF upstream returned a non-SOAP response (HTTP %s)",
                    cam_name,
                    resp.status_code,
                )
                if operation == "GetStatus":
                    return unavailable_status(body)
                acknowledgement = runtime_acknowledgement(operation, body, "respuesta SOAP inválida")
                if acknowledgement is not None:
                    return acknowledgement
                return soap_fault_response(
                    cam_name, "The ONVIF camera returned an invalid SOAP response."
                )

            resp_text = resp.text
            status_operation = operation in (*guarded_operations, "GetStatus", "Stop")
            confirmed = resp.is_success and status_operation and get_soap_operation(resp.content) == f"{operation}Response"
            if operation == "GetStatus" and not confirmed:
                return unavailable_status(body)
            if operation in guarded_operations + ("Stop",) and not confirmed:
                if estimate is not None:
                    estimate.invalidate()
                acknowledgement = runtime_acknowledgement(operation, body, "respuesta ONVIF no confirmada")
                if acknowledgement is not None:
                    return acknowledgement
            if estimate is not None and resp.is_success:
                if operation == "GetProfiles" and get_soap_operation(resp.content) == "GetProfilesResponse":
                    for profile in ET.fromstring(resp.content).findall(f".//{{{MEDIA_NS}}}Profiles"):
                        timeout = profile.findtext(
                            f"{{{SCHEMA_NS}}}PTZConfiguration/{{{SCHEMA_NS}}}DefaultPTZTimeout",
                        )
                        if timeout:
                            try:
                                profile_timeouts[profile.get("token")] = ptz_timeout(timeout)
                            except ValueError:
                                pass
                elif operation in ("GetPresets", "SetPreset", "RemovePreset") and get_soap_operation(resp.content) == f"{operation}Response":
                    query = ET.fromstring(body).find(f".//{{{PTZ_NS}}}{operation}")
                    if query is not None:
                        profile = query.findtext(f"{{{PTZ_NS}}}ProfileToken")
                        if operation == "GetPresets":
                            result = ET.fromstring(resp.content).find(f".//{{{PTZ_NS}}}GetPresetsResponse")
                            remember_presets(profile, result)
                        else:
                            previous = preset_names.pop(profile, {})
                            preset = query.findtext(f"{{{PTZ_NS}}}PresetToken")
                            name = query.findtext(f"{{{PTZ_NS}}}PresetName")
                            if previous.get(preset) == reference_preset or name == reference_preset:
                                estimate.invalidate()
            if confirmed:
                try:
                    command = ET.fromstring(body).find(f".//{{{PTZ_NS}}}{operation}")
                except ET.ParseError:
                    command = None
                token = command.findtext(f"{{{PTZ_NS}}}ProfileToken") if command is not None else None
                profile_token = escape(token) if token else ""
                if estimate is not None and command is not None:
                    if operation == "GotoPreset":
                        preset = command.findtext(f"{{{PTZ_NS}}}PresetToken")
                        if token and preset not in preset_names.get(token, {}) and onvif_password is not None:
                            username = ET.fromstring(body).findtext(f".//{{{WSSE}}}UsernameToken/{{{WSSE}}}Username")
                            if username:
                                lookup = ET.Element(f"{{{PTZ_NS}}}GetPresets")
                                ET.SubElement(lookup, f"{{{PTZ_NS}}}ProfileToken").text = token
                                auth = {"username": username, "password": onvif_password}
                                try:
                                    result = await diagnostic_soap_request(client, auth, (f"/{path}",), PTZ_NS,
                                                                           "GetPresets", lookup)
                                    remember_presets(token, result)
                                except HTTPException:
                                    logger.warning("[%s] No se pudo identificar el preset de referencia.", cam_name)
                        if movement_interrupted.is_set():
                            estimate.invalidate()
                        else:
                            track_preset_recall(token, preset)
                    elif operation == "ContinuousMove":
                        velocity = command.find(f"{{{PTZ_NS}}}Velocity/{{{SCHEMA_NS}}}PanTilt")
                        if velocity is not None:
                            timeout = command.findtext(f"{{{PTZ_NS}}}Timeout")
                            try:
                                duration = ptz_timeout(timeout) if timeout is not None else profile_timeouts.get(token)
                                vx, vy = (float(velocity.get(axis)) for axis in ("x", "y"))
                                if (velocity.get("space") not in (None, "", PAN_TILT_VELOCITY_SPACE)
                                        or not all(math.isfinite(value) for value in (vx, vy))):
                                    raise ValueError("Velocidad PanTilt no estimable.")
                            except (TypeError, ValueError):
                                estimate.invalidate()
                            else:
                                estimate.start(vx, vy, sent_at, duration, cfg)
                    elif operation in ("AbsoluteMove", "GotoHomePosition", "GeoMove"):
                        estimate.invalidate()
                if operation in guarded_operations:
                    mark_native_move(profile_token)
                elif operation == "Stop" and command is not None:
                    pan_tilt = command.findtext(f"{{{PTZ_NS}}}PanTilt")
                    zoom = command.find(f"{{{PTZ_NS}}}Zoom")
                    if pan_tilt in ("true", "1") or (pan_tilt is None and zoom is None):
                        position_samples.pop(profile_token, None)
                        if estimate is not None:
                            estimate.stop(sent_at)

            if resp.is_success and operation == "GetServiceCapabilities":
                updated_response = advertise_move_status(resp_text)
                if updated_response is None:
                    logger.warning(
                        "[%s] No se pudo anunciar MoveStatus en GetServiceCapabilities",
                        cam_name,
                    )
                else:
                    logger.info("[%s] Anunciando soporte ONVIF MoveStatus", cam_name)
                    resp_text = updated_response
            elif confirmed and operation == "GetStatus":
                root = ET.fromstring(resp.content)
                if estimate is not None:
                    position = estimate.at(asyncio.get_running_loop().time())
                    if position is None:
                        # The native position is not in the advertised reference
                        # space. Omit it rather than report fabricated coordinates.
                        status = root.find(f".//{{{PTZ_NS}}}GetStatusResponse/{{{PTZ_NS}}}PTZStatus")
                        if status is not None:
                            native_position = status.find(f"{{{SCHEMA_NS}}}Position")
                            if native_position is not None:
                                pan_tilt = native_position.find(f"{{{SCHEMA_NS}}}PanTilt")
                                if pan_tilt is not None:
                                    native_position.remove(pan_tilt)
                        logger.warning("[%s] Posición estimada desconocida; vuelve al preset %s para recuperarla", cam_name, reference_preset)
                    else:
                        update_estimated_position(root, position)
                else:
                    try:
                        position = parse_position(root)
                    except LimitError:
                        position = None
                state = effective_move_status(parse_camera_move_status(root), position, profile_token)
                updated_response = update_move_status(root, state)
                if updated_response is None:
                    logger.warning(
                        "[%s] No se pudo actualizar MoveStatus en GetStatus",
                        cam_name,
                    )
                else:
                    resp_text = updated_response

            proxy_host = request.headers.get("host", f"127.0.0.1:{cfg['proxy_port']}")
            resp_text = re.sub(
                rf"http://{re.escape(cfg['ip'])}:{onvif_port}",
                f"http://{proxy_host}",
                resp_text,
            )
            resp_text = rewrite_service_xaddrs(resp_text, proxy_host)

            if resp.is_success and operation in ("GetProfiles", "GetConfigurationOptions"):
                resp_text = normalize_ptz_response(resp_text, operation)

            if (resp.is_success and operation in ("GetProfile", "GetProfiles", "GetConfiguration", "GetConfigurations",
                                                   "GetCompatibleConfigurations")
                    and get_soap_operation(resp.content) == f"{operation}Response"):
                limits = configured_limits(cfg)
                if limits is not None:
                    resp_text = advertise_ptz_limits(resp_text, operation, limits)

            log_proxy_response(cam_name, resp.status_code, resp_text)
            return Response(
                content=resp_text.encode("utf-8"),
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "application/soap+xml"),
            )

    return app


async def check_camera_connectivity(name, cfg, timeout=3.0):
    host, port = cfg["ip"], cfg.get("onvif_port", 2020)
    async def probe():
        addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not addresses:
            raise OSError("la resolución no devolvió direcciones")
        logger.info("[%s] Nombre %s resuelto: %s", name, host,
                    ", ".join(dict.fromkeys(item[4][0] for item in addresses)))
        last_error = None
        for family, _, _, _, address in addresses:
            try:
                _, writer = await asyncio.open_connection(address[0], address[1], family=family)
                writer.close()
                await writer.wait_closed()
                return
            except OSError as exc:
                last_error = exc
        raise last_error or OSError("ninguna dirección accesible")

    for attempt in range(2):
        try:
            await asyncio.wait_for(probe(), timeout=timeout)
            logger.info("[%s] Conexión TCP a cámara disponible (%s:%s)", name, host, port)
            return True
        except (OSError, asyncio.TimeoutError) as exc:
            logger.warning("[%s] Cámara inaccesible al arrancar (%s:%s, intento %s/2): %s",
                           name, host, port, attempt + 1, str(exc) or "tiempo agotado")
            if attempt == 0:
                await asyncio.sleep(0.5)
    return False


async def main():
    cameras = load_config()
    secrets_path = Path(os.getenv("SECRETS_PATH") or Path(CONFIG_PATH).with_name("secrets.yaml"))
    passwords = load_onvif_passwords(secrets_path)
    mqtt_config, camera_secrets = load_mqtt_config(secrets_path)
    await asyncio.gather(*(check_camera_connectivity(name, cfg) for name, cfg in cameras.items()))
    camera_locks = {name: asyncio.Lock() for name in cameras}
    servers = []
    apps = {}
    for name, cfg in cameras.items():
        port = cfg["proxy_port"]
        logger.info(f"Iniciando proxy para '{name}' en puerto {port} -> {cfg['ip']}:{cfg.get('onvif_port', 2020)}")
        app = create_camera_app(
            name, cfg, running_cameras=cameras, camera_locks=camera_locks,
            onvif_password=passwords.get(name),
        )
        apps[name] = app
        config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level=LOG_LEVEL.lower())
        servers.append(uvicorn.Server(config).serve())

    await asyncio.gather(*(
        app.state.initialize_position_reference(
            (camera_secrets.get(name) or {}).get("onvif_user", "admin"), passwords.get(name),
        )
        for name, app in apps.items() if cameras[name].get("position_reference_preset")
    ))

    mqtt_task = None
    if mqtt_config:
        mqtt_task = asyncio.create_task(DahuaMQTT(mqtt_config, cameras, apps, camera_secrets).run())
    try:
        await asyncio.gather(*servers)
    finally:
        if mqtt_task:
            mqtt_task.cancel()
            await asyncio.gather(mqtt_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
