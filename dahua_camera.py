"""DVRIP configuration access for Dahua-derived cameras."""
import asyncio
import copy
import hashlib
import json
import re
import socket
import struct

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

SECTIONS = {
    'Red y sistema': ['Network', 'IPv6', 'General', 'Language', 'Locales', 'NTP', 'Web', 'Https', 'RTSP', 'DVRIP', 'VSP_ONVIF', 'VSP_CGI', 'AutoMaintain'],
    'Imagen y visión nocturna': ['VideoColor', 'VideoImageControl', 'VideoInSharpness', 'VideoInExposure', 'VideoInDenoise', 'VideoInBacklight', 'VideoInWhiteBalance', 'VideoInDayNight', 'VideoInOptions', 'Lighting', 'Lighting_V2', 'LightingScheme', 'LightGlobal', 'VideoWidget'],
    'Grabación y eventos': ['Encode', 'SmartEncode', 'Record', 'RecordMode', 'SnapMode', 'RecordStoragePoint', 'StorageGlobal', 'StorageGroup', 'AudioInputVolume', 'AudioOutputVolume', 'AudioInDenoise'],
    'Detección y asociación de sirena y focos de luz': ['MotionDetect', 'SmartMotionDetect', 'AudioDetect', 'BlindDetect', 'UnFocusDetect', 'LeSmartTrack', 'DeviceAbility'],
}
READ_ONLY = {'DeviceAbility', 'VideoInOptions'}

class NativeError(Exception):
    pass

class DVRIP:
    def __init__(self, host, user, password):
        self.sock = socket.create_connection((host, 37777), timeout=5)
        self.sock.settimeout(5)
        self.session = 0
        self.sequence = 0
        try:
            header = bytes.fromhex('a0010000') + bytes(20) + bytes.fromhex('050201010000a1aa')
            _, challenge = self.exchange(header)
            text = challenge.decode('latin-1')
            realm = text[text.find('Login to'):text.find('\r\n')]
            random = text[text.rfind(':') + 1:text.rfind('\r\n') - 2]
            if not realm or not random:
                raise NativeError('La cámara no devolvió un desafío válido')
            digest = lambda value: hashlib.md5(value.encode('latin-1')).hexdigest().upper()
            raw = hashlib.md5(password.encode('latin-1')).digest()
            alphabet = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'
            gen1 = ''.join(alphabet[(raw[i] + raw[i + 1]) % 62] for i in range(0, 16, 2))
            response = user + '&&' + digest(f'{user}:{random}:{digest(f"{user}:{realm}:{password}")}') + digest(f'{user}:{random}:{gen1}')
            payload = response.encode('latin-1')
            header = bytes.fromhex('a0050000') + struct.pack('<I', len(payload)) + bytes(16) + bytes.fromhex('050200080000a1aa')
            reply, _ = self.exchange(header, payload)
            if reply[8:10] != b'\x00\x08':
                raise NativeError('La cámara rechazó la autenticación DVRIP')
            self.session = struct.unpack('<I', reply[16:20])[0]
        except Exception:
            self.sock.close()
            raise

    def read_exact(self, size):
        data = bytearray()
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise NativeError('La cámara cerró la conexión')
            data.extend(part)
        return bytes(data)

    def exchange(self, header, payload=b''):
        self.sock.sendall(header + payload)
        response = self.read_exact(32)
        length = struct.unpack('<I', response[4:8])[0]
        if length > 16 * 1024 * 1024:
            raise NativeError('Respuesta DVRIP demasiado grande')
        return response, self.read_exact(length)

    def call(self, method, params=None, *, object_id=None, raw=False):
        self.sequence += 1
        request = {'method': method, 'params': params, 'id': self.sequence, 'session': self.session}
        if object_id is not None:
            request['object'] = object_id
        packet = json.dumps(request).encode('latin-1')
        header = bytes.fromhex('f6000000') + struct.pack('<IIIIIII', len(packet), self.sequence, 0, len(packet), 0, self.session, 0)
        trace = getattr(self, 'trace', None)
        entry = None
        if trace is not None and method != 'global.logout':
            entry = {'request': request}
            trace.append(entry)
        _, payload = self.exchange(header, packet)
        result = json.loads(payload.decode('latin-1'))
        if entry is not None:
            entry['response'] = copy.deepcopy(result)
        if raw:
            return result
        if not result.get('result'):
            error = result.get('error') or {}
            if error.get('code') == 285278249:
                raise NativeError('La cámara rechazó la operación por permisos de la cuenta (Authority:check failure).')
            raise NativeError(str(error or 'La cámara rechazó la operación'))
        return result.get('params') or {}

    def close(self):
        try:
            self.call('global.logout')
        except (OSError, ValueError, NativeError):
            pass
        finally:
            self.sock.close()


def native_unapplied_paths(original, desired, actual, path=""):
    """Return changed fields that the device did not retain after a write."""
    if type(original) is dict and type(desired) is dict and original.keys() == desired.keys():
        result = []
        for key in desired:
            child_path = f"{path}.{key}" if path else key
            actual_child = actual.get(key) if isinstance(actual, dict) else None
            result.extend(native_unapplied_paths(original[key], desired[key], actual_child, child_path))
        return result
    if type(original) is list and type(desired) is list and len(original) == len(desired):
        result = []
        for index, value in enumerate(desired):
            child = actual[index] if isinstance(actual, list) and index < len(actual) else None
            result.extend(native_unapplied_paths(original[index], value, child, f"{path}[{index}]"))
        return result
    if original != desired and (type(actual) is not type(desired) or actual != desired):
        return [path or "valor"]
    return []


def register_dahua_routes(app, cfg, check_calibration_origin, calibration_data):
    """Register the native camera endpoints for one camera application."""
    native_lock = asyncio.Lock()

    @app.get("/calibration/native/model")
    async def native_model(request: Request):
        check_calibration_origin(request)
        return {"enabled": str(cfg.get("camera_model", "")).lower() in ("imou", "dahua")}

    @app.post("/calibration/native/config")
    async def native_config(request: Request):
        if str(cfg.get("camera_model", "")).lower() not in ("imou", "dahua"):
            raise HTTPException(404, "La cámara no tiene configurado acceso nativo.")
        data = await calibration_data(request)
        changes = data.get("changes")
        if changes is not None and not isinstance(changes, dict):
            raise HTTPException(400, "Cambios inválidos.")

        exchanges = []

        def operate():
            camera = DVRIP(cfg["ip"], data["username"], data["password"])
            camera.trace = exchanges
            applied = []
            try:
                if changes is None:
                    sections = {}
                    for section, names in SECTIONS.items():
                        sections[section] = []
                        for name in names:
                            try:
                                table = camera.call("configManager.getConfig", {"name": name})["table"]
                                sections[section].append({"name": name, "value": table, "editable": name not in READ_ONLY})
                            except (NativeError, KeyError) as exc:
                                sections[section].append({"name": name, "error": str(exc)})
                    return {"sections": sections, "exchanges": exchanges}
                allowed = {name for names in SECTIONS.values() for name in names} - READ_ONLY
                if not set(changes).issubset(allowed):
                    raise NativeError("La solicitud contiene tablas que no se pueden editar")
                for name, change in changes.items():
                    if not isinstance(change, dict) or set(change) != {"original", "value"}:
                        raise NativeError("Cambio inválido para " + name)
                    current = camera.call("configManager.getConfig", {"name": name})["table"]
                    if current != change["original"]:
                        raise NativeError("La tabla " + name + " cambió desde su lectura. Recarga la configuración.")
                for name, change in changes.items():
                    if change["value"] != change["original"]:
                        camera.call("configManager.setConfig", {"name": name, "table": change["value"]})
                        actual = camera.call("configManager.getConfig", {"name": name})["table"]
                        unapplied = native_unapplied_paths(change["original"], change["value"], actual)
                        if unapplied:
                            raise NativeError(
                                f"La cámara aceptó la escritura de {name}, pero no conservó estos campos: "
                                + ", ".join(unapplied)
                            )
                        applied.append(name)
                return {"applied": applied, "exchanges": exchanges}
            except (NativeError, OSError, ValueError, KeyError) as exc:
                raise NativeError(str(exc) + (". Tablas ya aplicadas: " + ", ".join(applied) if applied else "")) from exc
            finally:
                camera.close()

        try:
            async with native_lock:
                return await run_in_threadpool(operate)
        except (NativeError, OSError, ValueError) as exc:
            return JSONResponse(status_code=502, content={"detail": str(exc), "exchanges": exchanges})

    @app.post("/calibration/native/operation")
    async def native_operation(request: Request):
        if str(cfg.get("camera_model", "")).lower() not in ("imou", "dahua"):
            raise HTTPException(404, "La cámara no tiene configurado acceso nativo.")
        data = await calibration_data(request)
        operation = data.get("operation")
        operations = {
            "light_on", "light_off", "light_auto", "fullcolor_on", "fullcolor_off", "privacy_on", "privacy_off",
            "tracking_on", "tracking_off", "human_on", "human_off", "alarm_on", "alarm_off", "reboot",
        }
        if operation not in operations:
            raise HTTPException(400, "Operación no disponible.")
        exchanges = []

        def operate():
            camera = DVRIP(cfg["ip"], data["username"], data["password"])
            camera.trace = exchanges
            try:
                if operation == "reboot":
                    camera.call("magicBox.reboot")
                    return
                if operation in ("alarm_on", "alarm_off"):
                    camera.call("CoaxialControlIO.control", {
                        "channel": 0,
                        "info": [{"Type": 2, "IO": 1 if operation == "alarm_on" else 2, "TriggerMode": 2}],
                    })
                    return
                if operation in ("light_on", "light_off"):
                    caps = camera.call("CoaxialControlIO.getCaps", {"channel": 0}).get("caps", {})
                    if not caps.get("SupportControlLight"):
                        raise NativeError("La cámara no anuncia control directo de la luz blanca.")
                    camera.call("CoaxialControlIO.control", {
                        "channel": 0,
                        "info": [{"Type": 1, "IO": 1 if operation == "light_on" else 2, "TriggerMode": 2}],
                    })
                    return
                if operation in ("fullcolor_on", "fullcolor_off"):
                    caps = camera.call("CoaxialControlIO.getCaps", {"channel": 0}).get("caps", {})
                    if not caps.get("SupportControlFullcolorLight"):
                        raise NativeError("La cámara no anuncia control FullcolorLight.")
                    camera.call("CoaxialControlIO.control", {
                        "channel": 0,
                        "info": [{"Type": 3, "IO": 1 if operation == "fullcolor_on" else 2, "TriggerMode": 2}],
                    })
                    return
                if operation == "light_auto":
                    name = "Lighting_V2"
                    table = camera.call("configManager.getConfig", {"name": name})["table"]
                    if not isinstance(table, list) or not table or not isinstance(table[0], list):
                        raise NativeError("La cámara no devuelve perfiles de iluminación compatibles.")
                    original = copy.deepcopy(table)
                    mode = "Auto"
                    found = False
                    for profile in table[0]:
                        if not isinstance(profile, list):
                            continue
                        for light in profile:
                            if isinstance(light, dict) and light.get("LightType") == "WhiteLight" and "Mode" in light:
                                light["Mode"] = mode
                                found = True
                    if not found:
                        raise NativeError("La cámara no anuncia un control de luz blanca compatible.")
                elif operation in ("human_on", "human_off"):
                    name = "SmartMotionDetect"
                    table = camera.call("configManager.getConfig", {"name": name})["table"]
                    if not isinstance(table, list) or not table or not isinstance(table[0], dict):
                        raise NativeError("La cámara no devuelve una configuración de detección inteligente compatible.")
                    target = table[0]
                    if not isinstance(target.get("Enable"), bool):
                        raise NativeError("La cámara no anuncia un interruptor de detección inteligente compatible.")
                    original = copy.deepcopy(table)
                    target["Enable"] = operation == "human_on"
                else:
                    name = "LeLensMask" if operation.startswith("privacy_") else "LeSmartTrack"
                    table = camera.call("configManager.getConfig", {"name": name})["table"]
                    original = copy.deepcopy(table)
                    target = table[0] if isinstance(table, list) and table else table
                    if not isinstance(target, dict) or not isinstance(target.get("Enable"), bool):
                        raise NativeError("La cámara no anuncia esta función con un control compatible.")
                    target["Enable"] = operation.endswith("_on")
                camera.call("configManager.setConfig", {"name": name, "table": table})
                actual = camera.call("configManager.getConfig", {"name": name})["table"]
                unapplied = native_unapplied_paths(original, table, actual)
                if unapplied:
                    raise NativeError(
                        f"La cámara aceptó la escritura de {name}, pero no conservó estos campos: "
                        + ", ".join(unapplied)
                    )
            finally:
                camera.close()

        try:
            async with native_lock:
                await run_in_threadpool(operate)
            return {"operation": operation, "exchanges": exchanges}
        except (NativeError, OSError, ValueError, KeyError) as exc:
            return JSONResponse(status_code=502, content={"detail": str(exc), "exchanges": exchanges})

    @app.post("/calibration/native/rpc")
    async def native_rpc(request: Request):
        if str(cfg.get("camera_model", "")).lower() not in ("imou", "dahua"):
            raise HTTPException(404, "La cámara no tiene configurado acceso nativo.")
        data = await calibration_data(request)
        service = data.get("service")
        calls = data.get("calls")
        if service is not None and (not isinstance(service, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", service)):
            raise HTTPException(400, "Nombre de servicio inválido.")
        if calls is not None and (not isinstance(calls, list) or not 1 <= len(calls) <= 20):
            raise HTTPException(400, "Introduce entre 1 y 20 llamadas RPC.")
        exchanges = []

        def operate():
            camera = DVRIP(cfg["ip"], data["username"], data["password"])
            camera.trace = exchanges
            try:
                if calls is None:
                    services = set("CoaxialControlIO magicBox configManager ptz encode eventManager userManager system global audio audioInput audioOutput videoIn videoOut devVideoAnalyse videoAnalyse videoDetect storageDevice recordManager recordStorage recordFinder snapManager netApp deviceDiscovery devLight lighting lightManager mediaStream console".split())
                    if service:
                        services = {service}
                    else:
                        try:
                            advertised = camera.call("system.listService").get("service", [])
                            services.update(name for name in advertised if isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name))
                        except NativeError:
                            pass
                    methods = {}
                    for name in sorted(services):
                        try:
                            listed = camera.call(name + ".listMethod").get("method", [])
                            if isinstance(listed, list):
                                methods[name] = [method for method in listed if isinstance(method, str)]
                        except NativeError:
                            continue
                    return {"methods": methods, "exchanges": exchanges}
                advertised = {}
                results = []
                last_object = None
                for call in calls:
                    if not isinstance(call, dict) or set(call) - {"method", "params", "object"}:
                        raise NativeError("Formato de llamada RPC inválido.")
                    method = call.get("method")
                    if not isinstance(method, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", method):
                        raise NativeError("Método RPC inválido.")
                    namespace = method.split(".", 1)[0]
                    if namespace not in advertised:
                        advertised[namespace] = camera.call(namespace + ".listMethod").get("method", [])
                    if method not in advertised[namespace]:
                        raise NativeError("La cámara no anuncia el método " + method)
                    params = call.get("params")
                    if params is not None and not isinstance(params, dict):
                        raise NativeError("Los parámetros deben ser un objeto JSON o null.")
                    object_id = call.get("object")
                    if object_id == "$last":
                        object_id = last_object
                        if object_id is None:
                            raise NativeError("No hay una instancia anterior para $last.")
                    if object_id is not None and (type(object_id) is not int or object_id < 0):
                        raise NativeError("El objeto debe ser un entero no negativo o $last.")
                    result = camera.call(method, params, object_id=object_id, raw=True)
                    results.append(result)
                    if method.endswith(".factory.instance") and type(result.get("result")) is int:
                        last_object = result["result"]
                    if result.get("result") is False:
                        break
                return {"results": results, "exchanges": exchanges}
            finally:
                camera.close()

        try:
            async with native_lock:
                return await run_in_threadpool(operate)
        except (NativeError, OSError, ValueError, KeyError) as exc:
            return JSONResponse(status_code=502, content={"detail": str(exc), "exchanges": exchanges})

