import asyncio
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

import app.onvif_fov_proxy as proxy


SOAP = "http://www.w3.org/2003/05/soap-envelope"
PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA = "http://www.onvif.org/ver10/schema"
RELATIVE_MOVE = f"""<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">
<s:Body><t:RelativeMove><t:ProfileToken>profile_1</t:ProfileToken>
<t:Translation><tt:PanTilt x="-0.1" y="-0.5"/></t:Translation>
</t:RelativeMove></s:Body></s:Envelope>"""
GOTO_PRESET = f"""<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">
<s:Body><t:GotoPreset><t:ProfileToken>profile&amp;1</t:ProfileToken>
<t:PresetToken>RelativeMove&amp;home</t:PresetToken>
<t:Speed><tt:PanTilt x="0.5" y="0.5"/></t:Speed>
</t:GotoPreset></s:Body></s:Envelope>"""
CONTINUOUS_MOVE = f"""<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">
<s:Body><t:ContinuousMove><t:ProfileToken>profile&amp;1</t:ProfileToken>
<t:Velocity><tt:PanTilt x="1" y="1"/></t:Velocity><t:Timeout>PT0.05S</t:Timeout>
</t:ContinuousMove></s:Body></s:Envelope>"""


class ProxyMoveTests(unittest.IsolatedAsyncioTestCase):
    async def test_unreachable_status_recovers_when_camera_returns(self):
        calls = 0

        async def upstream(client, name, url, method, content, headers):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise httpx.ConnectError("unavailable")
            xml = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                   '<s:Body><t:GetStatusResponse><t:PTZStatus><tt:MoveStatus>'
                   '<tt:PanTilt>IDLE</tt:PanTilt></tt:MoveStatus>'
                   '</t:PTZStatus></t:GetStatusResponse></s:Body></s:Envelope>')
            return httpx.Response(200, request=httpx.Request(method, url), content=xml)

        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8210})
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                '<t:GetStatus><t:ProfileToken>profile_1</t:ProfileToken></t:GetStatus>'
                '</s:Body></s:Envelope>')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                unavailable = await client.post("/onvif/service", content=body)
                recovered = await client.post("/onvif/service", content=body)
        self.assertEqual(unavailable.status_code, 200)
        self.assertEqual(ET.fromstring(unavailable.content).findtext(
            f".//{{{SCHEMA}}}MoveStatus/{{{SCHEMA}}}PanTilt"), "MOVING")
        self.assertEqual(ET.fromstring(recovered.content).findtext(
            f".//{{{SCHEMA}}}MoveStatus/{{{SCHEMA}}}PanTilt"), "IDLE")

    async def test_unreferenced_status_omits_pan_tilt_and_preserves_zoom(self):
        async def upstream(client, name, url, method, content, headers):
            xml = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                   '<s:Body><t:GetStatusResponse><t:PTZStatus><tt:Position>'
                   '<tt:PanTilt x="0.4" y="0.2"/><tt:Zoom x="0.3"/>'
                   '</tt:Position><tt:MoveStatus><tt:PanTilt>IDLE</tt:PanTilt>'
                   '</tt:MoveStatus></t:PTZStatus></t:GetStatusResponse></s:Body></s:Envelope>')
            return httpx.Response(200, request=httpx.Request(method, url), content=xml)

        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8210,
                                               "position_reference_preset": "home"})
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                '<t:GetStatus><t:ProfileToken>profile_1</t:ProfileToken></t:GetStatus>'
                '</s:Body></s:Envelope>')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream):
                response = await client.post("/onvif/service", content=body)
        self.assertEqual(response.status_code, 200)
        root = ET.fromstring(response.content)
        self.assertIsNone(root.find(f".//{{{SCHEMA}}}Position/{{{SCHEMA}}}PanTilt"))
        self.assertEqual(root.find(f".//{{{SCHEMA}}}Position/{{{SCHEMA}}}Zoom").get("x"), "0.3")
        self.assertEqual(root.findtext(f".//{{{SCHEMA}}}MoveStatus/{{{SCHEMA}}}PanTilt"), "IDLE")

    async def test_move_response_latency_is_subtracted_from_pulse(self):
        real_sleep = asyncio.sleep

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            if operation == "ContinuousMove":
                await real_sleep(0.08)
            body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                    f'<t:{operation}Response/></s:Body></s:Envelope>')
            return httpx.Response(200, request=httpx.Request(method, url), content=body)

        cfg = {"ip": "camera", "proxy_port": 8210, "pan_seconds": 1.2}
        app = proxy.create_camera_app("test", cfg)
        body = RELATIVE_MOVE.replace('x="-0.1" y="-0.5"', 'x="0.2" y="0"')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                response = await client.post("/onvif/service", content=body)
        self.assertEqual(response.status_code, 200)
        sleep.assert_awaited_once()
        self.assertLess(sleep.call_args.args[0], 0.06)

    def test_expired_pulse_has_no_remaining_wait(self):
        self.assertEqual(proxy.remaining_move_time(10, 0.05, 10.1), 0)

    async def perform_move(self, sequential, failed_operation=None):
        requests = []

        class FakeUpstream:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def request(self, method, url, content, headers):
                operation = proxy.get_soap_operation(content)
                requests.append((operation, ET.fromstring(content)))
                body = f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body><t:{operation}Response/></s:Body></s:Envelope>'
                return httpx.Response(
                    500 if operation == failed_operation else 200,
                    content=body,
                    request=httpx.Request(method, url),
                )

        config = {
            "ip": "fake-camera", "proxy_port": 8211, "pan_seconds": 1.3,
            "tilt_seconds": 0.9, "speed": 0.8, "sequential_axes": sequential,
        }
        app = proxy.create_camera_app("test", config)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", FakeUpstream), \
                 patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
                 patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                response = await client.post("/onvif/service", content=RELATIVE_MOVE)
        return response, requests, [call.args[0] for call in sleep.call_args_list]

    async def test_sequential_axes_stop_between_steps(self):
        response, requests, delays = await self.perform_move(True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([request[0] for request in requests], [
            "ContinuousMove", "Stop", "ContinuousMove", "Stop",
        ])
        self.assertEqual(requests[0][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "-0.8", "y": "0.0"})
        self.assertEqual(requests[2][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "0.0", "y": "-0.8"})
        self.assertEqual(delays, [0.065, 0.225])

    async def test_default_diagonal_preserved(self):
        response, requests, delays = await self.perform_move(False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([request[0] for request in requests], ["ContinuousMove", "Stop"])
        self.assertEqual(requests[0][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "-0.231", "y": "-0.8"})
        self.assertEqual(delays, [0.225])

    async def test_forwarded_fov_authenticates_original_token_and_renews_each_command(self):
        body = ET.fromstring(RELATIVE_MOVE)
        header = ET.Element(f"{{{SOAP}}}Header")
        header.append(proxy.username_security("camera-user", "secret"))
        body.insert(0, header)
        nonce_path = f".//{{{proxy.WSSE}}}Nonce"
        original_nonce = body.findtext(nonce_path)
        calls = []
        reject_original = False

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            nonce = ET.fromstring(content).findtext(nonce_path)
            self.assertIsNotNone(nonce)
            self.assertIn(f'action="{PTZ}/{operation}"', headers["content-type"])
            accepted = not (reject_original and operation == "GetStatus") and nonce not in {
                nonce for _, nonce in calls
            }
            calls.append((operation, nonce))
            payload = f"<t:{operation}Response/>" if accepted else "<s:Fault/>"
            return httpx.Response(200, content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>{payload}</s:Body></s:Envelope>'
            ), request=httpx.Request(method, url))

        with TemporaryDirectory() as directory:
            path = Path(directory) / "secrets.yaml"
            path.write_text('cameras:\n  test:\n    onvif_password: "secret"\n', encoding="utf-8")
            passwords = proxy.load_onvif_passwords(path)
        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "sequential_axes": True,
        }, onvif_password=passwords["test"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await client.post("/onvif/service", content=ET.tostring(body))
                completed = calls[:]
                calls.clear()
                reject_original = True
                rejected = await client.post("/onvif/service", content=ET.tostring(body))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([operation for operation, _ in completed], [
            "GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop",
        ])
        self.assertEqual(completed[0][1], original_nonce)
        self.assertEqual(len({nonce for _, nonce in completed}), len(completed))
        self.assertEqual(rejected.status_code, 502)
        self.assertEqual(calls, [("GetStatus", original_nonce)])

    async def test_failed_relative_move_stops_and_acknowledges_request(self):
        response, requests, delays = await self.perform_move(True, "ContinuousMove")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertEqual([request[0] for request in requests], ["ContinuousMove", "Stop"])
        self.assertEqual(delays, [])

    async def test_forwarded_status_connection_failure_retries_before_move(self):
        body = ET.fromstring(RELATIVE_MOVE)
        header = ET.Element(f"{{{SOAP}}}Header")
        header.append(proxy.username_security("camera-user", "secret"))
        body.insert(0, header)
        calls = []

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            calls.append(operation)
            if calls == ["GetStatus"]:
                raise httpx.ConnectError("temporary DNS failure")
            return httpx.Response(200, content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                f'<t:{operation}Response/></s:Body></s:Envelope>'
            ), request=httpx.Request(method, url))

        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8211},
                                      onvif_password="secret")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await client.post("/onvif/service", content=ET.tostring(body))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, ["GetStatus", "GetStatus", "ContinuousMove", "Stop"])

    async def perform_limited_request(self, body, positions, limits=None, sequential=True,
                                      bodies=None, scale=None, failed_operation=None, durations=None,
                                      motion_config=None, presets="", stop_during=None, hang_operation=None):
        requests = []
        positions = iter(positions)
        stop_ready, stop_received = asyncio.Event(), asyncio.Event()

        class FakeUpstream:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def request(self, method, url, content, headers):
                operation = proxy.get_soap_operation(content)
                requests.append(operation)
                if operation == stop_during:
                    stop_ready.set()
                    await stop_received.wait()
                if operation == "Stop":
                    stop_received.set()
                if operation == hang_operation:
                    await asyncio.Event().wait()
                if bodies is not None:
                    bodies.append(ET.fromstring(content))
                if operation == "GetStatus":
                    position = next(positions)
                    if position is None:
                        raise httpx.ConnectError("unavailable")
                    if position == "hang":
                        await asyncio.Event().wait()
                    payload = (f'<t:GetStatusResponse><t:PTZStatus><tt:Position>'
                               f'<tt:PanTilt x="{position[0]}" y="{position[1]}"/>'
                               '</tt:Position></t:PTZStatus></t:GetStatusResponse>')
                elif operation == failed_operation:
                    payload = "<s:Fault/>"
                elif operation == "GetPresets":
                    payload = f"<t:GetPresetsResponse>{presets}</t:GetPresetsResponse>"
                else:
                    payload = f"<t:{operation}Response/>"
                xml = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                       f'<s:Body>{payload}</s:Body></s:Envelope>')
                return httpx.Response(200, content=xml, request=httpx.Request(method, url))

        config = {
            "ip": "fake-camera", "proxy_port": 8211, "sequential_axes": sequential,
            "position_feedback": False,
            "ptz_limits": limits if limits is not None else {
                "pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5,
            },
            "fov_absolute": scale if scale is not None else {
                "pan_units_per_fov": 1.0, "tilt_units_per_fov": 1.0,
            },
        }
        config.update(motion_config or {})
        app = proxy.create_camera_app("test", config)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", FakeUpstream), \
                 patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
                 patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                if stop_during:
                    move = asyncio.create_task(client.post("/onvif/service", content=body))
                    try:
                        await asyncio.wait_for(stop_ready.wait(), timeout=1)
                        stop_body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                                     '<t:Stop><t:ProfileToken>profile&amp;1</t:ProfileToken></t:Stop>'
                                     '</s:Body></s:Envelope>')
                        stopped = await client.post("/onvif/service", content=stop_body)
                        self.assertEqual(stopped.status_code, 200)
                        response = await move
                    finally:
                        if not move.done():
                            move.cancel()
                else:
                    response = await client.post("/onvif/service", content=body)
                if durations is not None:
                    durations.extend(call.args[0] for call in sleep.call_args_list)
        return response, requests

    async def test_relative_move_too_small_after_limiting_is_acknowledged_without_motion(self):
        for sequential in (True, False):
            with self.subTest(sequential=sequential):
                response, requests = await self.perform_limited_request(
                    RELATIVE_MOVE, [(-0.499, -0.499)], sequential=sequential)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
                self.assertEqual(requests, ["GetStatus"])

    async def test_c210_saturates_each_axis_before_timed_movement(self):
        bounds = {"pan_min": -0.021084, "pan_max": 0.391615,
                  "tilt_min": -1.0, "tilt_max": -0.742643}
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, -0.8)], limits=bounds, bodies=bodies, durations=durations)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
        self.assertAlmostEqual(durations[0], 0.021084 * 1.6)
        self.assertAlmostEqual(durations[1], 0.2 * 0.9)
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "-0.8", "y": "0.0"})
        self.assertEqual(bodies[3].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.0", "y": "-0.8"})

    async def test_normalized_relative_endpoints_are_half_fov(self):
        body = RELATIVE_MOVE.replace('x="-0.1" y="-0.5"', 'x="1" y="-1"')
        durations = []
        response, _ = await self.perform_limited_request(body, [(0, 0)], durations=durations)
        self.assertEqual(response.status_code, 200)
        self.assertAlmostEqual(durations[0], 0.5 * 1.6)
        self.assertAlmostEqual(durations[1], 0.5 * 0.9)

    async def test_relative_translation_outside_range_is_rejected(self):
        body = RELATIVE_MOVE.replace('x="-0.1"', 'x="1.1"')
        response, requests = await self.perform_limited_request(body, [])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, [])

    async def test_limited_move_uses_configured_times_and_speed(self):
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, 0)], bodies=bodies, durations=durations,
            motion_config={"pan_seconds": 1.7, "tilt_seconds": 1.7, "speed": 0.8})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
        self.assertAlmostEqual(durations[0], 0.085)
        self.assertAlmostEqual(durations[1], 0.425)
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "-0.8", "y": "0.0"})
        self.assertEqual(bodies[3].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.0", "y": "-0.8"})

    async def test_fov_conversion_and_per_axis_saturation(self):
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, -0.40016)], bodies=bodies, durations=durations, sequential=False,
            scale={"pan_units_per_fov": 2.0, "tilt_units_per_fov": 0.8})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])
        velocity = bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib
        pan = durations[0] * float(velocity["x"]) / (0.8 * 1.6) * 2.0
        tilt = -0.40016 + durations[0] * float(velocity["y"]) / (0.8 * 0.9) * 0.8
        self.assertAlmostEqual(pan, -0.1, places=3)
        self.assertAlmostEqual(tilt, -0.5)
        self.assertGreaterEqual(tilt, -0.5)

    async def test_positive_displacements_saturate_at_upper_bounds(self):
        body = RELATIVE_MOVE.replace('x="-0.1" y="-0.5"', 'x="0.5" y="0.5"')
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            body, [(0.4, 0.45)], bodies=bodies, durations=durations,
            scale={"pan_units_per_fov": 2.0, "tilt_units_per_fov": 0.8})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
        self.assertAlmostEqual(durations[0], 0.05 * 1.6)
        self.assertAlmostEqual(durations[1], 0.0625 * 0.9)
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").get("x"), "0.8")
        self.assertEqual(bodies[3].find(f".//{{{SCHEMA}}}PanTilt").get("y"), "0.8")

    async def test_reversed_position_direction_clamps_towards_lower_bound(self):
        body = RELATIVE_MOVE.replace('x="-0.1" y="-0.5"', 'x="0.5" y="0"')
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            body, [(-0.4, 0)], bodies=bodies, durations=durations,
            scale={
                "pan_units_per_fov": -1.0, "tilt_units_per_fov": 1.0,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])
        self.assertAlmostEqual(durations[0], 0.16)
        velocity = bodies[1].find(f".//{{{SCHEMA}}}PanTilt")
        self.assertEqual(float(velocity.get("x")), 0.8)
        self.assertEqual(float(velocity.get("y")), 0)

    async def test_outside_limits_only_allows_motion_towards_area(self):
        bounds = {"pan_min": -0.021084, "pan_max": 0.391615,
                  "tilt_min": -1.0, "tilt_max": -0.742643}
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, [(-1, -1)], limits=bounds)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertEqual(requests, ["GetStatus"])
        bodies, durations = [], []
        inward = RELATIVE_MOVE.replace('x="-0.1" y="-0.5"', 'x="0.1" y="0"')
        response, requests = await self.perform_limited_request(
            inward, [(-1, -1)], limits=bounds, bodies=bodies, durations=durations)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.8", "y": "0.0"})
        self.assertAlmostEqual(durations[0], 0.08)

    async def test_limited_fov_escapes_profile_token(self):
        body = RELATIVE_MOVE.replace("profile_1", "profile&amp;1")
        bodies = []
        response, requests = await self.perform_limited_request(body, [(0, 0)], bodies=bodies)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
        for root in bodies:
            self.assertEqual(root.find(f".//{{{PTZ}}}ProfileToken").text, "profile&1")

    async def test_fixed_axis_allows_other_axis(self):
        for sequential in (True, False):
            bodies = []
            response, requests = await self.perform_limited_request(
                RELATIVE_MOVE, [(0, 0)],
                limits={"pan_min": -0.5, "pan_max": 0.5, "tilt_min": 0, "tilt_max": 0},
                sequential=sequential, bodies=bodies,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])
            velocity = bodies[1].find(f".//{{{SCHEMA}}}PanTilt")
            self.assertLess(float(velocity.get("x")), 0)
            self.assertEqual(float(velocity.get("y")), 0)

    async def test_both_fixed_axes_acknowledge_without_motion(self):
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, 0)],
            limits={"pan_min": 0, "pan_max": 0, "tilt_min": 0, "tilt_max": 0},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertNotIn("ContinuousMove", requests)

    async def test_relative_move_at_limits_is_acknowledged_without_motion(self):
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, [(-0.5, -0.5)])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertEqual(requests, ["GetStatus"])

    async def test_fov_rejects_missing_or_invalid_calibration(self):
        for scale in ({}, {"pan_units_per_fov": 0, "tilt_units_per_fov": 1},
                      {"pan_units_per_fov": float("nan"), "tilt_units_per_fov": 1}):
            response, requests = await self.perform_limited_request(RELATIVE_MOVE, [], scale=scale)
            self.assertEqual(response.status_code, 502)
            self.assertEqual(requests, [])

    async def test_fov_rejects_nonfinite_and_signed_requests(self):
        nonfinite = RELATIVE_MOVE.replace('x="-0.1"', 'x="NaN"')
        signed = RELATIVE_MOVE.replace(
            "<s:Body>", '<s:Header><ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#"/>'
            "</s:Header><s:Body>")
        for body in (nonfinite, signed):
            response, requests = await self.perform_limited_request(body, [])
            self.assertEqual(response.status_code, 502)
            self.assertEqual(requests, [])

    async def test_fov_does_not_move_if_position_unavailable(self):
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, [None])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertEqual(requests, ["GetStatus", "GetStatus"])

    async def test_fov_does_not_move_if_position_check_hangs(self):
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, ["hang"])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetStatus"])

    async def test_runtime_suppression_acknowledges_timed_out_position_without_motion(self):
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, ["hang"], motion_config={"suppress_onvif_runtime_errors": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertEqual(requests, ["GetStatus"])

    async def test_runtime_suppression_handles_stop_failure_but_not_discovery_failure(self):
        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8210,
                                               "suppress_onvif_runtime_errors": True})
        def soap(operation):
            return (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                    f'<t:{operation}><t:ProfileToken>profile_1</t:ProfileToken></t:{operation}>'
                    '</s:Body></s:Envelope>')
        with patch.object(proxy, "request_upstream", side_effect=httpx.ConnectError("offline")), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
                stop = await client.post("/onvif/service", content=soap("Stop"))
                profiles = await client.post("/onvif/service", content=soap("GetProfiles"))
        self.assertEqual(stop.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(stop.content), "StopResponse")
        self.assertEqual(profiles.status_code, 502)

    async def test_runtime_suppression_acknowledges_camera_soap_fault(self):
        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8210,
                                               "suppress_onvif_runtime_errors": True})
        fault = f'<s:Envelope xmlns:s="{SOAP}"><s:Body><s:Fault/></s:Body></s:Envelope>'
        async def upstream(client, name, url, method, content, headers):
            return httpx.Response(500, request=httpx.Request(method, url), content=fault)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream):
                response = await client.post("/onvif/service", content=GOTO_PRESET)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "GotoPresetResponse")

    async def test_fov_stops_and_acknowledges_move_fault(self):
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, [(0, 0)], failed_operation="ContinuousMove")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.get_soap_operation(response.content), "RelativeMoveResponse")
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])

    async def test_moves_that_cannot_be_bounded_are_rejected(self):
        for operation in ("GotoHomePosition", "GeoMove"):
            body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                    f'<s:Body><t:{operation}/></s:Body></s:Envelope>')
            response, requests = await self.perform_limited_request(body, [])
            self.assertEqual(response.status_code, 502)
            self.assertEqual(requests, [])

    async def test_manual_move_caps_speed_and_leaves_fixed_tilt_stationary(self):
        bounds = {"pan_min": -0.05, "pan_max": 0.25, "tilt_min": -1, "tilt_max": -1}
        scale = {"pan_units_per_fov": -0.7, "tilt_units_per_fov": 2.9}
        bodies = []
        response, requests = await self.perform_limited_request(
            CONTINUOUS_MOVE, [(0.2, -1)], limits=bounds, scale=scale, bodies=bodies)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(proxy.get_soap_operation(response.content), "ContinuousMoveResponse")
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.8", "y": "0.0"})
        for root in bodies:
            self.assertEqual(root.findtext(f".//{{{PTZ}}}ProfileToken"), "profile&1")

    async def test_manual_move_is_noop_at_limit_and_stop_cancels_pending_move(self):
        body = CONTINUOUS_MOVE.replace('y="1"', 'y="0"')
        response, requests = await self.perform_limited_request(body, [(0.5, 0)])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus"])

        for stage, expected in (
            ("GetStatus", ["GetStatus", "Stop"]),
            ("ContinuousMove", ["GetStatus", "ContinuousMove", "Stop", "Stop"]),
        ):
            with self.subTest(stage=stage):
                response, requests = await self.perform_limited_request(body, [(0, 0)], stop_during=stage)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(requests, expected)

    def test_manual_pulse_shortens_duration_using_direction_and_position(self):
        bounds = {"pan_min": -0.05, "pan_max": 0.25, "tilt_min": -1, "tilt_max": -1}
        scale = {"pan_units_per_fov": -0.7, "tilt_units_per_fov": 2.9}
        vx, vy, duration = proxy.manual_pulse((0.2, 1), 0.25, (0, -1), bounds, scale, {"pan_seconds": 1.1})
        self.assertEqual((vx, vy), (0.2, 0))
        self.assertAlmostEqual(duration, 0.05 * 1.1 / 0.7)

    async def test_manual_pulse_sends_stop_even_without_move_confirmation(self):
        response, requests = await self.perform_limited_request(
            CONTINUOUS_MOVE, [(0, 0)], hang_operation="ContinuousMove")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])

    async def test_preset_inside_limits_is_forwarded_with_original_speed_and_tokens(self):
        presets = ('<t:Preset token="RelativeMove&amp;home"><tt:PTZPosition>'
                   '<tt:PanTilt x="0.5" y="-0.5"/></tt:PTZPosition></t:Preset>')
        bodies = []
        response, requests = await self.perform_limited_request(GOTO_PRESET, [], bodies=bodies, presets=presets)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetPresets", "GotoPreset"])
        self.assertEqual(bodies[0].find(f".//{{{PTZ}}}ProfileToken").text, "profile&1")
        self.assertEqual(ET.tostring(bodies[1]), ET.tostring(ET.fromstring(GOTO_PRESET)))

    async def test_preset_is_rejected_if_its_destination_cannot_be_verified(self):
        for position in ("", '<tt:PanTilt x="0.51" y="0"/>',
                         '<tt:PanTilt x="nan" y="0"/>',
                         '<tt:PanTilt x="0" y="0" space="urn:other"/>'):
            with self.subTest(position=position):
                presets = ('<t:Preset token="RelativeMove&amp;home">'
                           f"<tt:PTZPosition>{position}</tt:PTZPosition></t:Preset>")
                response, requests = await self.perform_limited_request(GOTO_PRESET, [], presets=presets)
                self.assertEqual(response.status_code, 502)
                self.assertEqual(requests, ["GetPresets"])
        response, requests = await self.perform_limited_request(GOTO_PRESET, [], failed_operation="GetPresets")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetPresets"])

    async def test_absolute_move_outside_limits_is_clamped(self):
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                '<s:Body><t:AbsoluteMove><t:Position><tt:PanTilt x="0.8" y="-0.9"/></t:Position>'
                '</t:AbsoluteMove></s:Body></s:Envelope>')
        bodies = []
        response, requests = await self.perform_limited_request(body, [], bodies=bodies)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["AbsoluteMove"])
        self.assertEqual(bodies[0].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.5", "y": "-0.5"})

    async def test_signed_absolute_move_cannot_be_clamped(self):
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}" '
                'xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><s:Header><ds:Signature/></s:Header>'
                '<s:Body><t:AbsoluteMove><t:Position><tt:PanTilt x="0.8" y="0"/></t:Position>'
                '</t:AbsoluteMove></s:Body></s:Envelope>')
        response, requests = await self.perform_limited_request(body, [])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, [])

    async def test_absolute_move_inside_limits_is_forwarded(self):
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                '<s:Body><t:AbsoluteMove><t:Position><tt:PanTilt x="0.5" y="-0.5"/></t:Position>'
                '</t:AbsoluteMove></s:Body></s:Envelope>')
        response, requests = await self.perform_limited_request(body, [])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["AbsoluteMove"])


if __name__ == "__main__":
    unittest.main()
