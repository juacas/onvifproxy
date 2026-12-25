import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import httpx

from app import onvif_fov_proxy as proxy


SOAP = proxy.SOAP_NS
PTZ = proxy.PTZ_NS
SCHEMA = proxy.SCHEMA_NS


class PositionFeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def perform(self, positions, *, fail_stop=0, stop_fault=False, feedback=True,
                      measured_scale=True, hang_move=False):
        calls, velocities = [], []
        states = iter(positions)
        last = positions[-1]
        failures = fail_stop

        async def upstream(client, name, url, method, content, headers):
            nonlocal last, failures
            operation = proxy.get_soap_operation(content)
            calls.append(operation)
            if operation == "GetStatus":
                last = next(states, last)
                move_status = f'<tt:MoveStatus><tt:PanTilt>{last[2]}</tt:PanTilt></tt:MoveStatus>' if len(last) > 2 else ''
                payload = (f'<t:PTZStatus><tt:Position><tt:PanTilt x="{last[0]}" y="{last[1]}"/>'
                           f'</tt:Position>{move_status}</t:PTZStatus>')
            elif operation == "ContinuousMove":
                pan = ET.fromstring(content).find(f".//{{{SCHEMA}}}PanTilt")
                velocities.append((float(pan.get("x")), float(pan.get("y"))))
                if hang_move:
                    import asyncio
                    await asyncio.Event().wait()
                payload = ""
            else:
                if operation == "Stop" and failures:
                    failures -= 1
                    raise httpx.ConnectError("temporary failure")
                payload = ""
            body = ('<s:Fault/>' if operation == "Stop" and stop_fault
                    else f'<t:{operation}Response>{payload}</t:{operation}Response>')
            return httpx.Response(200, request=httpx.Request(method, url), content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                f'<s:Body>{body}</s:Body></s:Envelope>'
            ))

        cfg = {"ip": "camera", "proxy_port": 8210, "sequential_axes": True,
               "position_feedback": feedback,
               "fov_absolute": {"pan_units_per_fov": -1, "tilt_units_per_fov": 1},
               "position_feedback_scale": {"pan_units_per_fov": -1, "tilt_units_per_fov": 1}}
        if not measured_scale:
            cfg.pop("position_feedback_scale")
        app = proxy.create_camera_app("test", cfg)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await client.post("/calibration/move", json={"username": "u", "password": "p",
                                             "profile": "p", "x": 0.4, "y": 0, "snapshots": False})
        return response, calls, velocities

    async def test_measured_overshoot_is_corrected_in_bounded_steps(self):
        positions = [(0, 0)] + [(-0.45, 0)] * 3 + [(-0.30, 0)] * 3 + [(-0.20, 0)] * 3
        response, calls, velocities = await self.perform(positions)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(velocities, [(0.8, 0), (-0.8, 0), (-0.8, 0)])
        self.assertEqual(calls.count("Stop"), 3)

    async def test_successful_target_is_not_corrected(self):
        response, calls, velocities = await self.perform([(0, 0)] + [(-0.2, 0)] * 3)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(velocities, [(0.8, 0)])
        self.assertEqual(calls.count("Stop"), 1)

    async def test_unstable_position_does_not_trigger_correction(self):
        positions = [(0, 0)] + [(-0.3 - i * 0.01, 0) for i in range(12)]
        response, calls, velocities = await self.perform(positions)
        self.assertEqual(response.status_code, 409)
        self.assertIn("no se estabilizó", response.json()["detail"])
        self.assertEqual(velocities, [(0.8, 0)])

    async def test_correction_stops_when_error_does_not_improve(self):
        response, calls, velocities = await self.perform(
            [(0, 0)] + [(-0.45, 0)] * 3 + [(-0.48, 0)] * 3)
        self.assertEqual(response.status_code, 409)
        self.assertIn("no redujo", response.json()["detail"])
        self.assertEqual(velocities, [(0.8, 0), (-0.8, 0)])
        self.assertEqual(calls.count("Stop"), 2)

    async def test_stop_failure_is_retried_and_no_correction_is_sent(self):
        response, calls, velocities = await self.perform([(0, 0)], stop_fault=True)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(calls, ["GetStatus", "ContinuousMove", "Stop", "Stop"])
        self.assertEqual(velocities, [(0.8, 0)])

    async def test_stop_connection_failure_can_recover(self):
        response, calls, velocities = await self.perform([(0, 0)] + [(-0.2, 0)] * 3, fail_stop=1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(calls.count("Stop"), 2)
        self.assertEqual(velocities, [(0.8, 0)])

    async def test_approximate_scale_uses_larger_tolerance(self):
        response, calls, velocities = await self.perform([(0, 0)] + [(-0.35, 0)] * 3, measured_scale=False)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(velocities, [(0.8, 0)])

    async def test_moving_after_stop_triggers_another_stop_before_checking(self):
        positions = [(0, 0, "IDLE"), (-0.2, 0, "MOVING")] + [(-0.2, 0, "IDLE")] * 3
        response, calls, velocities = await self.perform(positions)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(calls.count("Stop"), 2)
        self.assertEqual(velocities, [(0.8, 0)])

    async def test_unanswered_move_sends_stop_without_correcting(self):
        response, calls, velocities = await self.perform([(0, 0)], hang_move=True)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(calls, ["GetStatus", "ContinuousMove", "Stop"])
        self.assertEqual(velocities, [(0.8, 0)])

    async def test_forwarded_ws_security_requires_password_for_feedback(self):
        calls = []

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            calls.append(operation)
            return httpx.Response(200, request=httpx.Request(method, url), content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                f'<t:{operation}Response/></s:Body></s:Envelope>'
            ))

        body = ET.fromstring(
            f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Body>'
            '<t:RelativeMove><t:ProfileToken>p</t:ProfileToken><t:Translation>'
            '<tt:PanTilt x="0.4" y="0"/></t:Translation></t:RelativeMove></s:Body></s:Envelope>')
        header = ET.Element(f"{{{SOAP}}}Header")
        header.append(proxy.username_security("u", "p"))
        body.insert(0, header)
        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8210,
                                      "fov_absolute": {"pan_units_per_fov": 1, "tilt_units_per_fov": 1}})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await client.post("/onvif/service", content=ET.tostring(body))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, ["ContinuousMove", "Stop"])
