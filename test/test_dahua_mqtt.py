import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.dahua_mqtt import DahuaMQTT


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.published = []
        self.subscribed = []

    def will_set(self, *args, **kwargs):
        pass

    def username_pw_set(self, *args, **kwargs):
        pass

    def publish(self, topic, payload, **kwargs):
        self.published.append((topic, payload, kwargs))

    def subscribe(self, topic, **kwargs):
        self.subscribed.append(topic)

    def is_connected(self):
        return True


class MQTTDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_refreshes_after_one_minute(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {}, {}, {})
            bridge.client.connect_async = Mock()
            bridge.client.loop_start = Mock()
            bridge.client.is_connected = Mock(return_value=False)
            bridge.client.disconnect = Mock()
            bridge.client.loop_stop = Mock()
            bridge.poll = AsyncMock()
            bridge.refresh.set()

            async def stop_after_wait(coro, timeout):
                coro.close()
                self.assertEqual(timeout, 60)
                raise asyncio.CancelledError

            with patch('app.dahua_mqtt.asyncio.wait_for', side_effect=stop_after_wait):
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.run()
            bridge.poll.assert_awaited_once()

    async def test_poll_reannounces_availability_discovery_and_last_state(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlLight': 1})
            target = bridge.commands[next(topic for topic in bridge.commands if topic.endswith('/light/set'))][b'ON']
            bridge.request = AsyncMock(return_value={})
            await bridge.execute(*target)
            bridge.request = AsyncMock(return_value={'results': [{'result': True, 'params': {'caps': {'SupportControlLight': 1}}}]})
            bridge.client.published.clear()
            await bridge.poll()
            published = bridge.client.published
            self.assertIn((bridge.online_topic, 'online', {'qos': 1, 'retain': True}), published)
            self.assertIn((f'onvif_fov_proxy/{bridge.camera_key("nomi")}/availability', 'online', {'qos': 1, 'retain': True}), published)
            self.assertIn((target[2], 'ON', {'qos': 1, 'retain': True}), published)
            self.assertTrue(any(topic.startswith('homeassistant/switch/') and payload for topic, payload, _ in published))

    async def test_reconnect_republishes_remembered_state(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlLight': 1})
            target = bridge.commands[next(topic for topic in bridge.commands if topic.endswith('/light/set'))][b'ON']
            bridge.request = AsyncMock(return_value={})
            await bridge.execute(*target)
            bridge.client.published.clear()
            reason = Mock(is_failure=False)
            bridge.on_connect(bridge.client, None, None, reason, None)
            self.assertIn((target[2], 'ON', {'qos': 1, 'retain': True}), bridge.client.published)
            self.assertEqual(bridge.states[target[2]], 'ON')

    async def test_publish_supported_buttons_and_remove_unsupported(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlLight': 1, 'SupportControlSpeaker': 0})
            created = [(topic, json.loads(payload)) for topic, payload, options in bridge.client.published
                       if topic.startswith('homeassistant/button/') and payload]
            self.assertEqual(len(created), 2)
            self.assertTrue(all('nomi' in body['name'] for _, body in created))
            self.assertEqual({body['payload_press'] for _, body in created}, {'PRESS'})
            self.assertTrue(all(options['retain'] for topic, payload, options in bridge.client.published))
            self.assertEqual(len(bridge.commands), 3)
            switch = next(json.loads(payload) for topic, payload, _ in bridge.client.published
                          if topic.startswith('homeassistant/switch/') and payload)
            self.assertFalse(switch['optimistic'])
            self.assertTrue(switch['state_topic'].endswith('/light/state'))
            bridge.publish_camera('nomi', {'SupportControlLight': 0, 'SupportControlSpeaker': 1})
            actions = {target[1] for mapping in bridge.commands.values() for target in mapping.values()}
            self.assertEqual(actions, {'alarm_on', 'alarm_off'})

    async def test_fullcolor_capability_has_separate_controls(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlFullcolorLight': 1})
            switch = next(json.loads(payload) for topic, payload, _ in bridge.client.published
                          if topic.startswith('homeassistant/switch/') and payload)
            self.assertEqual(switch['name'], 'nomi FullcolorLight')
            actions = bridge.commands[switch['command_topic']]
            self.assertEqual(actions[b'ON'][1], 'fullcolor_on')
            self.assertEqual(actions[b'OFF'][1], 'fullcolor_off')

    async def test_switch_state_changes_only_after_accepted_command(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlLight': 1})
            switch_topic = next(topic for topic in bridge.commands if topic.endswith('/light/set'))
            target = bridge.commands[switch_topic][b'ON']
            bridge.request = AsyncMock(return_value={})
            await bridge.execute(*target)
            self.assertIn((target[2], 'ON', {'qos': 1, 'retain': True}), bridge.client.published)
            count = len(bridge.client.published)
            bridge.request = AsyncMock(side_effect=ValueError('falló'))
            await bridge.execute('nomi', 'light_off', target[2], 'OFF')
            self.assertEqual(len(bridge.client.published), count)

    async def test_retained_commands_are_not_executed(self):
        with patch('app.dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlLight': 1})
            topic = next(iter(bridge.commands))
            class Message:
                retain = True
                payload = b'PRESS'
            message = Message()
            message.topic = topic
            with patch('app.dahua_mqtt.asyncio.run_coroutine_threadsafe') as run:
                bridge.on_message(None, None, message)
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
