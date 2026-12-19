"""Home Assistant MQTT discovery for locally controlled Dahua camera outputs."""
import asyncio
import hashlib
import json
import logging

import httpx
import paho.mqtt.client as mqtt
import yaml

logger = logging.getLogger('onvif-fov-proxy')

# Capability flags advertise possible controls, rather than an on/off state.
CONTROLS = {
    'SupportControlLight': ('Luz blanca', 'light_on', 'light_off'),
    'SupportControlFullcolorLight': ('FullcolorLight', 'fullcolor_on', 'fullcolor_off'),
    'SupportControlSpeaker': ('Alarma sonora', 'alarm_on', 'alarm_off'),
}


def load_mqtt_config(path):
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except FileNotFoundError:
        return None, {}
    if not isinstance(data, dict):
        raise ValueError('El fichero de secretos debe contener un mapa.')
    config = data.get('mqtt')
    if config is None:
        return None, data.get('cameras') or {}
    if (not isinstance(config, dict) or not isinstance(config.get('host'), str)
            or not config['host'].strip() or type(config.get('port', 1883)) is not int
            or not 1 <= config.get('port', 1883) <= 65535
            or any(key in config and not isinstance(config[key], str) for key in ('user', 'password'))):
        raise ValueError('La configuración MQTT de secrets.yaml no es válida.')
    return config, data.get('cameras') or {}


class DahuaMQTT:
    def __init__(self, config, cameras, apps, secrets):
        self.config = config
        self.cameras = {
            name: (camera, apps[name], secrets.get(name) or {})
            for name, camera in cameras.items()
            if str(camera.get('camera_model', '')).lower() in ('imou', 'dahua') and name in apps
        }
        self.loop = asyncio.get_running_loop()
        self.refresh = asyncio.Event()
        self.online_topic = 'onvif_fov_proxy/availability'
        self.commands = {}
        self.states = {
            f'onvif_fov_proxy/{self.camera_key(name)}/{output}/state': 'unknown'
            for name in self.cameras for output in ('light', 'fullcolor', 'alarm')
        }
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='onvif-fov-proxy', protocol=mqtt.MQTTv311)
        self.client.will_set(self.online_topic, 'offline', qos=1, retain=True)
        if config.get('user'):
            self.client.username_pw_set(config['user'], config.get('password'))
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logger.warning('MQTT: conexión rechazada por el broker (%s)', reason_code)
            return
        client.subscribe('onvif_fov_proxy/+/+/set', qos=1)
        for name in self.cameras:
            base = f'onvif_fov_proxy/{self.camera_key(name)}'
            client.publish(f'{base}/availability', 'offline', qos=1, retain=True)
            for output in ('light', 'fullcolor', 'alarm'):
                topic = f'{base}/{output}/state'
                client.publish(topic, self.states[topic], qos=1, retain=True)
        client.publish(self.online_topic, 'online', qos=1, retain=True)
        self.loop.call_soon_threadsafe(self.refresh.set)

    def on_message(self, client, userdata, message):
        if message.retain:
            return
        actions = self.commands.get(message.topic, {})
        target = actions.get(message.payload)
        if target:
            asyncio.run_coroutine_threadsafe(self.execute(*target), self.loop)

    async def request(self, name, path, body):
        camera, app, secrets = self.cameras[name]
        password = secrets.get('onvif_password')
        if not isinstance(password, str) or not password:
            raise ValueError('No hay contraseña para la cámara')
        user = secrets.get('onvif_user', 'admin')
        if not isinstance(user, str) or not user:
            raise ValueError('Usuario de cámara inválido')
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://localhost', timeout=20) as client:
            response = await client.post(path, json={'username': user, 'password': password, **body})
            response.raise_for_status()
            return response.json()

    async def execute(self, name, action, state_topic, state):
        try:
            await self.request(name, '/calibration/native/operation', {'operation': action})
            self.states[state_topic] = state
            self.client.publish(state_topic, state, qos=1, retain=True)
        except (httpx.HTTPError, ValueError, OSError):
            logger.warning('[%s] MQTT: la operación %s falló', name, action)

    def camera_key(self, name):
        return hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]

    def publish_camera(self, name, caps):
        key = self.camera_key(name)
        base = f'onvif_fov_proxy/{key}'
        availability = f'{base}/availability'
        for capability, (label, on_action, off_action) in CONTROLS.items():
            supported = caps.get(capability) in (True, 1, '1')
            output = {
                'SupportControlLight': 'light',
                'SupportControlFullcolorLight': 'fullcolor',
                'SupportControlSpeaker': 'alarm',
            }[capability]
            state_topic = f'{base}/{output}/state'
            switch_command = f'{base}/{output}/set'
            switch_id = f'onvif_fov_{key}_{output}'
            switch_discovery = f'homeassistant/switch/{switch_id}/config'
            if supported:
                self.commands[switch_command] = {
                    b'ON': (name, on_action, state_topic, 'ON'),
                    b'OFF': (name, off_action, state_topic, 'OFF'),
                }
                switch = {
                    'name': f'{name} {label}',
                    'unique_id': switch_id,
                    'command_topic': switch_command,
                    'state_topic': state_topic,
                    'value_template': "{{ value if value in ['ON', 'OFF'] else none }}",
                    'optimistic': False,
                    'availability': [{'topic': self.online_topic}, {'topic': availability}],
                    'availability_mode': 'all',
                    'device': {'identifiers': [f'onvif_fov_{key}'], 'name': name,
                               'manufacturer': 'Dahua / IMOU'},
                }
                self.client.publish(switch_discovery, json.dumps(switch, ensure_ascii=False), qos=1, retain=True)
            else:
                self.commands.pop(switch_command, None)
                self.client.publish(switch_discovery, '', qos=1, retain=True)
            for action, verb, state in ((on_action, 'Activar', 'ON'), (off_action, 'Desactivar', 'OFF')):
                unique_id = f'onvif_fov_{key}_{action}'
                discovery = f'homeassistant/button/{unique_id}/config'
                command = f'{base}/{action}/set'
                if supported:
                    self.commands[command] = {b'PRESS': (name, action, state_topic, state)}
                    payload = {
                        'name': f'{name} {label} {verb}',
                        'unique_id': unique_id,
                        'command_topic': command,
                        'payload_press': 'PRESS',
                        'availability': [{'topic': self.online_topic}, {'topic': availability}],
                        'availability_mode': 'all',
                        'device': {'identifiers': [f'onvif_fov_{key}'], 'name': name,
                                   'manufacturer': 'Dahua / IMOU'},
                    }
                    self.client.publish(discovery, json.dumps(payload, ensure_ascii=False), qos=1, retain=True)
                else:
                    self.commands.pop(command, None)
                    self.client.publish(discovery, '', qos=1, retain=True)
        self.client.publish(availability, 'online', qos=1, retain=True)

    async def poll(self):
        if self.client.is_connected():
            self.client.publish(self.online_topic, 'online', qos=1, retain=True)
        for name in self.cameras:
            try:
                result = await self.request(name, '/calibration/native/rpc', {
                    'calls': [{'method': 'CoaxialControlIO.getCaps', 'params': {'channel': 0}}],
                })
                reply = result['results'][0]
                caps = (reply.get('params') or {}).get('caps')
                if not reply.get('result') or not isinstance(caps, dict):
                    raise ValueError('Capacidades no disponibles')
                self.publish_camera(name, caps)
                unknown = [key for key, value in caps.items() if key not in CONTROLS and value in (True, 1, '1')]
                if unknown:
                    logger.info('[%s] Capacidades sin control identificado: %s', name, ', '.join(unknown))
            except (httpx.HTTPError, ValueError, KeyError, IndexError, OSError):
                self.client.publish(f'onvif_fov_proxy/{self.camera_key(name)}/availability', 'offline', qos=1, retain=True)
                logger.warning('[%s] MQTT: no se pudieron consultar las capacidades', name)
        for topic, state in self.states.copy().items():
            self.client.publish(topic, state, qos=1, retain=True)

    async def run(self):
        self.client.connect_async(self.config['host'], self.config.get('port', 1883), keepalive=60)
        self.client.loop_start()
        try:
            while True:
                await self.refresh.wait()
                self.refresh.clear()
                await self.poll()
                try:
                    await asyncio.wait_for(self.refresh.wait(), timeout=60)
                except TimeoutError:
                    self.refresh.set()
        finally:
            if self.client.is_connected():
                message = self.client.publish(self.online_topic, 'offline', qos=1, retain=True)
                await asyncio.to_thread(message.wait_for_publish, 2)
            self.client.disconnect()
            self.client.loop_stop()
