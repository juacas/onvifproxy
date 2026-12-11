import asyncio
import base64
import fcntl
import io
import ipaddress
import logging
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from xml.sax.saxutils import escape

import httpx
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request, Response
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError as RoundTripYAMLError
from starlette.concurrency import run_in_threadpool

from fov_math import calculate_fov_move, calculate_sequential_fov_moves
from onvif_security import username_security

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("onvif-fov-proxy")

CONFIG_PATH = os.getenv("CONFIG_PATH", "/app/config/cameras.yaml")
SOAP_NS = "http://www.w3.org/2003/05/soap-envelope"
SOAP11_NS = "http://schemas.xmlsoap.org/soap/envelope/"
PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA_NS = "http://www.onvif.org/ver10/schema"

CONTINUOUS_MOVE_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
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
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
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
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">
  <s:Header>{security_header}</s:Header>
  <s:Body><tptz:GetStatus><tptz:ProfileToken>{profile_token}</tptz:ProfileToken>
  </tptz:GetStatus></s:Body>
</s:Envelope>"""

class LimitError(Exception):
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
           or not math.isfinite(value[k]) or value[k] <= 0 for k in keys):
        raise ValueError("Las escalas FOV deben ser números finitos mayores que cero.")
    return {key: float(value[key]) for key in keys}


def save_camera_setting(cam_name, key, value):
    yaml_editor = YAML()
    yaml_editor.preserve_quotes = True
    with open(CONFIG_PATH, "r+", encoding="utf-8") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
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
        try:
            file.seek(0)
            file.write(output.getvalue())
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


def save_camera_limits(cam_name, limits):
    save_camera_setting(cam_name, "ptz_limits", limits)


def parse_position(root):
    pan_tilt = root.find(
        f".//{{{PTZ_NS}}}GetStatusResponse/{{{PTZ_NS}}}PTZStatus/"
        f"{{{SCHEMA_NS}}}Position/{{{SCHEMA_NS}}}PanTilt"
    )
    try:
        if pan_tilt is None:
            raise ValueError("PanTilt ausente")
        space = pan_tilt.get("space")
        if space and space != "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace":
            raise ValueError("espacio PanTilt no genérico")
        pan, tilt = float(pan_tilt.attrib["x"]), float(pan_tilt.attrib["y"])
        if not math.isfinite(pan) or not math.isfinite(tilt):
            raise ValueError("coordenadas no finitas")
        return pan, tilt
    except (KeyError, ValueError) as exc:
        raise LimitError("La cámara no devolvió una posición PanTilt válida.") from exc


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


def clamp_fov_displacement(dx, dy, position, limits, scale):
    def clamp_axis(delta, current, low, high, units_per_fov):
        if delta > 0:
            return min(delta, max(0.0, (high - current) / units_per_fov))
        if delta < 0:
            return max(delta, min(0.0, (low - current) / units_per_fov))
        return 0.0

    return (
        clamp_axis(dx, position[0], limits["pan_min"], limits["pan_max"], scale["pan_units_per_fov"]),
        clamp_axis(dy, position[1], limits["tilt_min"], limits["tilt_max"], scale["tilt_units_per_fov"]),
    )


def log_body(level: int, label: str, body: bytes | str):
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    text = re.sub(
        r"(<(?P<tag>(?:[\w.-]+:)?(?:Username|Password|PasswordDigest|Nonce))\b[^>]*>).*?(</(?P=tag)\s*>)",
        r"\1[REDACTED]\3",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    logger.log(level, "%s: %s", label, text if text else "<vacío>")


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
        response = await client.request(
            method=method,
            url=url,
            content=content,
            headers=headers,
        )
    except httpx.RequestError:
        logger.exception("[%s] Error en petición a cámara: %s %s", cam_name, method, url)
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
    return response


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
    return cameras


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


def inject_fov_capability(xml_text: str) -> str:
    fov_block = """
    <tt:RelativePanTiltTranslationSpace>
      <tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationSpaceFov</tt:URI>
      <tt:XRange><tt:Min>-1.0</tt:Min><tt:Max>1.0</tt:Max></tt:XRange>
      <tt:YRange><tt:Min>-1.0</tt:Min><tt:Max>1.0</tt:Max></tt:YRange>
    </tt:RelativePanTiltTranslationSpace>
    """
    if "TranslationSpaceFov" not in xml_text and "<tt:Spaces>" in xml_text:
        xml_text = xml_text.replace("<tt:Spaces>", f"<tt:Spaces>{fov_block}", 1)
    return xml_text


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


def update_move_status(xml_text: str, moving: bool) -> str | None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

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
    namespace = ""
    if position is not None and position.tag.startswith("{"):
        namespace = position.tag.split("}", 1)[0] + "}"
    elif ptz_status.tag.startswith("{"):
        namespace = ptz_status.tag.split("}", 1)[0] + "}"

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
    pan_tilt.text = "MOVING" if moving else "IDLE"

    zoom = next(
        (element for element in move_status
         if element.tag.rsplit("}", 1)[-1] == "Zoom"),
        None,
    )
    if zoom is None:
        zoom = ET.SubElement(move_status, f"{namespace}Zoom")
    zoom.text = "IDLE"

    return ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=xml_text.lstrip().startswith("<?xml"),
    )


def create_camera_app(cam_name: str, cfg: dict) -> FastAPI:
    app = FastAPI(title=f"ONVIF FOV Proxy - {cam_name}")
    move_lock = asyncio.Lock()
    movement_interrupted = asyncio.Event()
    onvif_port = cfg.get("onvif_port", 2020)
    tapo_base_url = f"http://{cfg['ip']}:{onvif_port}"

    async def limited_position(client, path, security_header, profile_token):
        payload = GET_STATUS_TEMPLATE.format(security_header=security_header, profile_token=profile_token)
        try:
            response = await asyncio.wait_for(request_upstream(
                client, cam_name, f"{tapo_base_url}{path}", "POST", payload.encode(),
                {"content-type": f'application/soap+xml; charset=utf-8; action="{PTZ_NS}/GetStatus"'},
            ), timeout=1.0)
            response.raise_for_status()
            return parse_position(ET.fromstring(response.content))
        except (asyncio.TimeoutError, httpx.HTTPError, ET.ParseError) as exc:
            raise LimitError("No se pudo comprobar la posición ONVIF; no se envió ninguna orden nueva.") from exc

    async def perform_timed_fov_moves(client, path, headers, security_header, profile_token, dx, dy, moves,
                                      security_factory=None):
        def action_headers(operation):
            if security_factory is None:
                return headers
            return {**headers, "content-type": f'application/soap+xml; charset=utf-8; action="{PTZ_NS}/{operation}"'}

        executed = False
        for vx, vy, duration in moves:
            if duration <= 0 or not (vx or vy):
                continue
            logger.info(
                f"[{cam_name}] FOV ({dx:+.2f}, {dy:+.2f}) -> "
                f"ContinuousMove (vx={vx:+.2f}, vy={vy:+.2f}) durante {duration:.2f}s"
            )
            move_payload = CONTINUOUS_MOVE_TEMPLATE.format(
                security_header=security_factory() if security_factory else security_header,
                profile_token=profile_token, vx=vx, vy=vy,
            )
            try:
                response = await request_upstream(
                    client, cam_name, f"{tapo_base_url}{path}", "POST",
                    move_payload.encode("utf-8"), action_headers("ContinuousMove"),
                )
                response.raise_for_status()
                if get_soap_operation(response.content) != "ContinuousMoveResponse":
                    raise RuntimeError(f"[{cam_name}] La cámara no confirmó ContinuousMove")
                executed = True
                await asyncio.sleep(duration)
            finally:
                stop_payload = STOP_TEMPLATE.format(
                    security_header=security_factory() if security_factory else security_header,
                    profile_token=profile_token,
                )
                stop_response = await request_upstream(
                    client, cam_name, f"{tapo_base_url}{path}", "POST",
                    stop_payload.encode("utf-8"), action_headers("Stop"),
                )
                stop_response.raise_for_status()
                if get_soap_operation(stop_response.content) != "StopResponse":
                    raise RuntimeError(f"[{cam_name}] La cámara no confirmó Stop")
        if not executed:
            raise LimitError("No se envió ningún movimiento PTZ.")

    async def execute_emulated_fov_move(
        client: httpx.AsyncClient, path: str, headers: dict,
        security_header: str, profile_token: str, dx: float, dy: float
    ):
        if move_lock.locked():
            logger.debug(f"[{cam_name}] Movimiento descartado: motor ocupado")
            return None

        async with move_lock:
            limits = configured_limits(cfg)
            limited_axes = set()
            if limits is not None:
                if any(not math.isfinite(value) or abs(value) > 1 for value in (dx, dy)):
                    raise LimitError("El desplazamiento FOV debe estar entre -1 y 1.")
                try:
                    scale = validate_fov_absolute(cfg.get("fov_absolute"))
                except ValueError as exc:
                    raise LimitError(
                        "El movimiento FOV con límites requiere escalas FOV: "
                        "usa la medición rápida o la calibración óptica y guarda las escalas; "
                        "pan_seconds, tilt_seconds y speed no definen la escala de posición."
                    ) from exc
                if abs(dx) <= 0.01 and abs(dy) <= 0.01:
                    return set()
                position = await limited_position(client, path, security_header, profile_token)
                bounded_dx, bounded_dy = clamp_fov_displacement(dx, dy, position, limits, scale)
                if bounded_dx != dx:
                    limited_axes.add("pan")
                if bounded_dy != dy:
                    limited_axes.add("tilt")
                dx, dy = bounded_dx, bounded_dy
                if not dx and not dy:
                    raise LimitError("Se alcanzó un límite PTZ; no se envió ninguna orden nueva.")
            if cfg.get("sequential_axes", False):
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
                    raise LimitError("El desplazamiento permitido es demasiado pequeño para el motor.")
                return set()

            await perform_timed_fov_moves(client, path, headers, security_header, profile_token, dx, dy, moves)
            return limited_axes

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

    async def camera_ptz_request(client: httpx.AsyncClient, data: dict, operation: str,
                                 position: tuple[float, float] | None = None) -> ET.Element:
        try:
            for attempt in range(3 if operation == "GetStatus" else 1):
                envelope = ET.Element(f"{{{SOAP_NS}}}Envelope")
                header = ET.SubElement(envelope, f"{{{SOAP_NS}}}Header")
                header.append(username_security(data["username"], data["password"]))
                body = ET.SubElement(envelope, f"{{{SOAP_NS}}}Body")
                command = ET.SubElement(body, f"{{{PTZ_NS}}}{operation}")
                ET.SubElement(command, f"{{{PTZ_NS}}}ProfileToken").text = data.get("profile", "profile_1")
                if position is not None:
                    target = ET.SubElement(command, f"{{{PTZ_NS}}}Position")
                    ET.SubElement(target, f"{{{SCHEMA_NS}}}PanTilt", x=str(position[0]), y=str(position[1]))
                try:
                    response = await request_upstream(
                        client, cam_name, f"{tapo_base_url}{calibration_ptz_path()}", "POST",
                        ET.tostring(envelope, encoding="utf-8", xml_declaration=True),
                        {"content-type": f'application/soap+xml; charset=utf-8; action="{PTZ_NS}/{operation}"'},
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

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    @app.get("/calibration/snapshot")
    async def calibration_snapshot(request: Request):
        check_calibration_origin(request)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            image, content_type = await get_snapshot(client)
        return Response(image, media_type=content_type, headers={"Cache-Control": "no-store"})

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
            try:
                address = ipaddress.ip_address(candidate_host)
                if (isinstance(candidate_port, bool) or not isinstance(candidate_port, int)
                        or not 1 <= candidate_port <= 65535):
                    raise ValueError("Puerto inválido")
            except ValueError as exc:
                raise HTTPException(503, "Configura una IP y un puerto WebRTC válidos para go2rtc.") from exc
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
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or abs(v) > 1 for v in (x, y)):
            raise HTTPException(400, "x e y deben ser números entre -1 y 1.")
        if abs(x) <= 0.01 and abs(y) <= 0.01:
            raise HTTPException(400, "El desplazamiento es demasiado pequeño.")
        path = calibration_ptz_path()
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        security = ET.tostring(username_security(username, password), encoding="unicode")
        headers = {"content-type": "application/soap+xml; charset=utf-8"}
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                before, before_type = await get_snapshot(client)
                limited_axes = await execute_emulated_fov_move(
                    client, path, headers, security, escape(profile), x, y,
                )
                if limited_axes is None:
                    raise HTTPException(409, "La cámara está ocupada.")
                await asyncio.sleep(0.5)
                try:
                    after, after_type = await get_snapshot(client)
                except HTTPException as exc:
                    raise HTTPException(exc.status_code, f"El movimiento se ejecutó, pero falló la captura posterior: {exc.detail}") from exc
        except LimitError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (httpx.HTTPError, RuntimeError) as exc:
            logger.exception("[%s] Error durante calibración PTZ", cam_name)
            raise HTTPException(502, "Falló el movimiento o Stop; comprueba la cámara y los logs.") from exc
        return {
            "before": f"data:{before_type};base64,{base64.b64encode(before).decode()}",
            "after": f"data:{after_type};base64,{base64.b64encode(after).decode()}",
            "x": x,
            "y": y,
            "limited_axes": sorted(limited_axes),
            "may_still_move": False,
        }

    @app.post("/calibration/status")
    async def calibration_status(request: Request):
        data = await calibration_data(request)
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            root = await camera_ptz_request(client, data, "GetStatus")
        try:
            pan, tilt = parse_position(root)
        except LimitError as exc:
            logger.warning("[%s] GetStatus no contiene una posición PanTilt válida", cam_name)
            raise HTTPException(502, "La cámara no devolvió una posición PanTilt válida.") from exc
        return {"pan": pan, "tilt": tilt, "move_status": parse_camera_move_status(root)}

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
                    if (not math.isfinite(delta) or delta * direction <= 0.002
                            or abs(after[1 - index] - before[1 - index]) > 0.002):
                        raise LimitError(
                            "El desplazamiento tiene signo contrario o cambió el otro eje. "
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
            "after": {"pan": after[0], "tilt": after[1], "move_status": after_status}, "delta": delta,
            "units_per_fov": abs(delta) / abs(fraction),
            "velocity": vx if axis == "pan" else vy, "duration": duration,
        }

    @app.get("/calibration/limits")
    async def calibration_limits(request: Request):
        check_calibration_origin(request)
        try:
            return {"limits": configured_limits(cfg)}
        except LimitError as exc:
            raise HTTPException(503, str(exc)) from exc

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
        return {"limits": limits}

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

    @app.post("/calibration/fov-absolute")
    async def calibration_save_fov_absolute(request: Request):
        data = await calibration_data(request)
        try:
            scale = validate_fov_absolute(data.get("fov_absolute"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        async with move_lock:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                root = await camera_ptz_request(client, data, "GetStatus")
            try:
                parse_position(root)
                await run_in_threadpool(save_camera_setting, cam_name, "fov_absolute", scale)
            except LimitError as exc:
                raise HTTPException(502, str(exc)) from exc
            except (OSError, ValueError, RoundTripYAMLError) as exc:
                logger.warning("[%s] No se pudieron guardar las escalas FOV: %s", cam_name, type(exc).__name__)
                raise HTTPException(503, "No se pudieron guardar las escalas FOV en cameras.yaml.") from exc
            cfg["fov_absolute"] = scale
        return {"fov_absolute": scale}

    @app.post("/calibration/optical")
    async def calibration_optical(request: Request):
        check_calibration_origin(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Se requiere application/json.")
        try:
            data = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "JSON inválido.") from exc
        if not isinstance(data, dict):
            raise HTTPException(400, "La petición debe ser un objeto JSON.")
        try:
            from optical_calibration import fit_optical_calibration
        except ImportError as exc:
            logger.exception("[%s] Dependencia de calibración óptica no disponible", cam_name)
            raise HTTPException(503, "Reconstruye la imagen Docker para instalar las dependencias de calibración óptica.") from exc
        try:
            return await run_in_threadpool(fit_optical_calibration, data.get("samples"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/calibration/absolute")
    async def calibration_absolute(request: Request):
        data = await calibration_data(request)
        pan, tilt = data.get("pan"), data.get("tilt")
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or abs(v) > 1 for v in (pan, tilt)):
            raise HTTPException(400, "Pan y tilt deben ser números entre -1 y 1.")
        if move_lock.locked():
            raise HTTPException(409, "La cámara está ocupada.")
        async with move_lock:
            try:
                limits = configured_limits(cfg)
            except LimitError as exc:
                raise HTTPException(409, str(exc)) from exc
            limited_axes = []
            if limits is not None:
                target_pan, target_tilt = clamp_position(pan, tilt, limits)
                if target_pan != pan:
                    limited_axes.append("pan")
                if target_tilt != tilt:
                    limited_axes.append("tilt")
                pan, tilt = target_pan, target_tilt
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                await camera_ptz_request(client, data, "AbsoluteMove", (pan, tilt))
        return {
            "message": "Orden AbsoluteMove aceptada; la cámara podría seguir moviéndose.",
            "pan": pan, "tilt": tilt, "limited_axes": limited_axes,
        }

    @app.api_route("/{path:path}", methods=["POST", "GET"])
    async def onvif_proxy(request: Request, path: str):
        body = await request.body()
        body_str = body.decode("utf-8", errors="ignore")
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

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                guarded_operations = ("RelativeMove", "ContinuousMove", "AbsoluteMove", "GotoPreset", "GotoHomePosition", "GeoMove")
                if operation == "Stop" and move_lock.locked():
                    movement_interrupted.set()
                if move_lock.locked() and operation in guarded_operations:
                    raise LimitError("La cámara está ocupada.")
                limits = configured_limits(cfg) if operation in guarded_operations else None
                if limits is not None and operation in ("ContinuousMove", "GotoPreset", "GotoHomePosition", "GeoMove"):
                    raise LimitError("La operación no permite supervisar los límites PTZ.")
                if limits is not None and operation == "RelativeMove":
                    root = ET.fromstring(body)
                    if root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None:
                        raise LimitError("No se puede modificar un movimiento firmado.")
                if limits is not None and operation == "AbsoluteMove":
                    root = ET.fromstring(body)
                    target = root.find(f".//{{{PTZ_NS}}}Position/{{{SCHEMA_NS}}}PanTilt")
                    if target is not None:
                        space = target.get("space")
                        if space and space != "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace":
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
                return soap_fault_response(cam_name, "PTZ move rejected by configured limits.")
            if "RelativeMove" in body_str:
                sec_header, token, dx, dy = extract_soap_parts(body)
                try:
                    limited_axes = await execute_emulated_fov_move(
                        client, f"/{path}", forward_headers, sec_header, escape(token), dx, dy
                    )
                    if limited_axes is None:
                        raise LimitError("La cámara está ocupada.")
                    if limited_axes:
                        logger.info("[%s] FOV limitado en: %s", cam_name, ", ".join(sorted(limited_axes)))
                except LimitError as exc:
                    logger.warning("[%s] RelativeMove rechazado: %s", cam_name, str(exc))
                    return soap_fault_response(cam_name, f"PTZ move rejected: {exc}")
                except (httpx.HTTPError, RuntimeError) as exc:
                    logger.warning(
                        "[%s] RelativeMove failed upstream (%s): %s",
                        cam_name,
                        type(exc).__name__,
                        str(exc),
                    )
                    return soap_fault_response(
                        cam_name, "The ONVIF camera could not complete the PTZ move."
                    )
                log_proxy_response(cam_name, 200, RELATIVE_MOVE_RESPONSE)
                return Response(content=RELATIVE_MOVE_RESPONSE, media_type="application/soap+xml")

            try:
                resp = await request_upstream(
                    client,
                    cam_name,
                    f"{tapo_base_url}/{path}",
                    request.method,
                    body,
                    forward_headers,
                )
            except httpx.HTTPError as exc:
                logger.warning(
                    "[%s] ONVIF upstream failed (%s): %s",
                    cam_name,
                    type(exc).__name__,
                    str(exc),
                )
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
                return soap_fault_response(
                    cam_name, "The ONVIF camera returned an invalid SOAP response."
                )

            resp_text = resp.text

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
            elif resp.is_success and operation == "GetStatus" and (move_lock.locked() or "ptz_limits" not in cfg):
                updated_response = update_move_status(resp_text, move_lock.locked())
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

            if "GetConfigurationOptions" in body_str:
                logger.info(f"[{cam_name}] Inyectando soporte TranslationSpaceFov para Frigate")
                resp_text = inject_fov_capability(resp_text)

            log_proxy_response(cam_name, resp.status_code, resp_text)
            return Response(
                content=resp_text.encode("utf-8"),
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "application/soap+xml"),
            )

    return app


async def main():
    cameras = load_config()
    servers = []
    for name, cfg in cameras.items():
        port = cfg["proxy_port"]
        logger.info(f"Iniciando proxy para '{name}' en puerto {port} -> {cfg['ip']}:{cfg.get('onvif_port', 2020)}")
        app = create_camera_app(name, cfg)
        config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level=LOG_LEVEL.lower())
        servers.append(uvicorn.Server(config).serve())

    await asyncio.gather(*servers)


if __name__ == "__main__":
    asyncio.run(main())
