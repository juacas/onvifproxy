import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from dahua_mqtt import DahuaMQTT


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


class MQTTDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_supported_buttons_and_remove_unsupported(self):
        with patch('dahua_mqtt.mqtt.Client', FakeClient):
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
        with patch('dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlFullcolorLight': 1})
            switch = next(json.loads(payload) for topic, payload, _ in bridge.client.published
                          if topic.startswith('homeassistant/switch/') and payload)
            self.assertEqual(switch['name'], 'nomi FullcolorLight')
            actions = bridge.commands[switch['command_topic']]
            self.assertEqual(actions[b'ON'][1], 'fullcolor_on')
            self.assertEqual(actions[b'OFF'][1], 'fullcolor_off')

    async def test_switch_state_changes_only_after_accepted_command(self):
        with patch('dahua_mqtt.mqtt.Client', FakeClient):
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
        with patch('dahua_mqtt.mqtt.Client', FakeClient):
            bridge = DahuaMQTT({'host': 'broker'}, {'nomi': {'camera_model': 'imou'}}, {'nomi': object()}, {})
            bridge.publish_camera('nomi', {'SupportControlLight': 1})
            topic = next(iter(bridge.commands))
            class Message:
                retain = True
                payload = b'PRESS'
            message = Message()
            message.topic = topic
            with patch('dahua_mqtt.asyncio.run_coroutine_threadsafe') as run:
                bridge.on_message(None, None, message)
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
