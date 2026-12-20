import copy
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.onvif_fov_proxy import create_camera_app


class FakeCamera:
    apply_writes = False

    def __init__(self, *args):
        self.table = [{'Enable': True, 'Sensitivity': 'High'}]

    def call(self, method, params=None):
        if method == 'configManager.getConfig':
            return {'table': copy.deepcopy(self.table)}
        if method == 'configManager.setConfig' and self.apply_writes:
            self.table = copy.deepcopy(params['table'])
        return {}

    def close(self):
        pass


class NativeConfigTests(unittest.TestCase):
    def test_write_must_be_confirmed_by_readback(self):
        config = {'camera_model': 'imou', 'ip': 'camera', 'proxy_port': 8000}
        payload = {
            'username': 'admin', 'password': 'test',
            'changes': {'SmartMotionDetect': {
                'original': [{'Enable': True, 'Sensitivity': 'High'}],
                'value': [{'Enable': False, 'Sensitivity': 'High'}],
            }},
        }
        with patch('app.dahua_camera.DVRIP', FakeCamera):
            with TestClient(create_camera_app('cam', config)) as client:
                FakeCamera.apply_writes = False
                response = client.post('/calibration/native/config', json=payload)
                self.assertEqual(response.status_code, 502)
                self.assertIn('[0].Enable', response.json()['detail'])
                FakeCamera.apply_writes = True
                response = client.post('/calibration/native/config', json=payload)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['applied'], ['SmartMotionDetect'])
        FakeCamera.apply_writes = False


if __name__ == '__main__':
    unittest.main()

class NativeLightTests(unittest.TestCase):
    def test_direct_light_control(self):
        class LightCamera:
            calls = []

            def __init__(self, *args):
                pass

            def call(self, method, params=None):
                self.calls.append((method, copy.deepcopy(params)))
                if method == 'CoaxialControlIO.getCaps':
                    return {'caps': {'SupportControlLight': 1}}
                return {}

            def close(self):
                pass

        config = {'camera_model': 'imou', 'ip': 'camera', 'proxy_port': 8000}
        with patch('app.dahua_camera.DVRIP', LightCamera):
            with TestClient(create_camera_app('cam', config)) as client:
                for operation, io in [('light_on', 1), ('light_off', 2)]:
                    response = client.post('/calibration/native/operation', json={
                        'username': 'admin', 'password': 'test', 'operation': operation,
                    })
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(LightCamera.calls[-1], (
                        'CoaxialControlIO.control',
                        {'channel': 0, 'info': [{'Type': 1, 'IO': io, 'TriggerMode': 2}]},
                    ))

class HumanDetectionTests(unittest.TestCase):
    def test_human_detection_preserves_other_targets_and_checks_readback(self):
        class DetectionCamera:
            retain = True
            writes = []
            initial = [{'Enable': False, 'ObjectTypes': {'Human': True, 'Vehicle': True}, 'Sensitivity': 'High'}]

            def __init__(self, *args):
                self.table = copy.deepcopy(self.initial)

            def call(self, method, params=None):
                if method == 'configManager.getConfig':
                    return {'table': copy.deepcopy(self.table)}
                if method == 'configManager.setConfig':
                    self.writes.append(copy.deepcopy(params['table']))
                    if self.retain:
                        self.table = copy.deepcopy(params['table'])
                return {}

            def close(self):
                pass

        config = {'camera_model': 'imou', 'ip': 'camera', 'proxy_port': 8000}
        with patch('app.dahua_camera.DVRIP', DetectionCamera):
            with TestClient(create_camera_app('cam', config)) as client:
                for operation in ('human_on', 'human_off'):
                    response = client.post('/calibration/native/operation', json={
                        'username': 'admin', 'password': 'test', 'operation': operation,
                    })
                    self.assertEqual(response.status_code, 200)
                    table = DetectionCamera.writes[-1][0]
                    self.assertEqual(table['Enable'], operation == 'human_on')
                    self.assertTrue(table['ObjectTypes']['Human'])
                    self.assertTrue(table['ObjectTypes']['Vehicle'])
                DetectionCamera.retain = False
                response = client.post('/calibration/native/operation', json={
                    'username': 'admin', 'password': 'test', 'operation': 'human_on',
                })
                self.assertEqual(response.status_code, 502)
                self.assertIn('Enable', response.json()['detail'])

class FullcolorLightTests(unittest.TestCase):
    def test_fullcolor_uses_type_three_and_capability(self):
        class Camera:
            calls = []
            supported = True

            def __init__(self, *args):
                pass

            def call(self, method, params=None):
                self.calls.append((method, copy.deepcopy(params)))
                if method == 'CoaxialControlIO.getCaps':
                    return {'caps': {'SupportControlFullcolorLight': self.supported}}
                return {}

            def close(self):
                pass

        config = {'camera_model': 'imou', 'ip': 'camera', 'proxy_port': 8000}
        with patch('app.dahua_camera.DVRIP', Camera):
            with TestClient(create_camera_app('cam', config)) as client:
                for operation, io in [('fullcolor_on', 1), ('fullcolor_off', 2)]:
                    response = client.post('/calibration/native/operation', json={
                        'username': 'admin', 'password': 'test', 'operation': operation,
                    })
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(Camera.calls[-1], (
                        'CoaxialControlIO.control',
                        {'channel': 0, 'info': [{'Type': 3, 'IO': io, 'TriggerMode': 2}]},
                    ))
                Camera.supported = False
                response = client.post('/calibration/native/operation', json={
                    'username': 'admin', 'password': 'test', 'operation': 'fullcolor_on',
                })
                self.assertEqual(response.status_code, 502)
                self.assertEqual(Camera.calls[-1][0], 'CoaxialControlIO.getCaps')
