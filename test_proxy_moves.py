import asyncio
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import httpx

import onvif_fov_proxy as proxy


SOAP = "http://www.w3.org/2003/05/soap-envelope"
PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA = "http://www.onvif.org/ver10/schema"
RELATIVE_MOVE = f"""<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">
<s:Body><t:RelativeMove><t:ProfileToken>profile_1</t:ProfileToken>
<t:Translation><tt:PanTilt x="-0.1" y="-0.5"/></t:Translation>
</t:RelativeMove></s:Body></s:Envelope>"""


class ProxyMoveTests(unittest.IsolatedAsyncioTestCase):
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
                         {"x": "0.0", "y": "-0.8"})
        self.assertEqual(requests[2][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "-0.8", "y": "0.0"})
        self.assertEqual(delays, [0.45, 0.13])

    async def test_default_diagonal_preserved(self):
        response, requests, delays = await self.perform_move(False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([request[0] for request in requests], ["ContinuousMove", "Stop"])
        self.assertEqual(requests[0][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "-0.231", "y": "-0.8"})
        self.assertEqual(delays, [0.45])

    async def test_failed_move_stops_and_does_not_report_success(self):
        response, requests, delays = await self.perform_move(True, "ContinuousMove")
        self.assertEqual(response.status_code, 500)
        self.assertEqual([request[0] for request in requests], ["ContinuousMove", "Stop"])
        self.assertEqual(delays, [])

    async def perform_limited_request(self, body, positions, limits=None, sequential=True,
                                      bodies=None, scale=None, failed_operation=None, durations=None,
                                      motion_config=None):
        requests = []
        positions = iter(positions)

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
                else:
                    payload = f"<t:{operation}Response/>"
                xml = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                       f'<s:Body>{payload}</s:Body></s:Envelope>')
                return httpx.Response(200, content=xml, request=httpx.Request(method, url))

        config = {
            "ip": "fake-camera", "proxy_port": 8211, "sequential_axes": sequential,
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
                 patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                response = await client.post("/onvif/service", content=body)
                if durations is not None:
                    durations.extend(call.args[0] for call in sleep.call_args_list)
        return response, requests

    async def test_c210_saturates_each_axis_before_timed_movement(self):
        bounds = {"pan_min": -0.021084, "pan_max": 0.391615,
                  "tilt_min": -1.0, "tilt_max": -0.742643}
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, -0.8)], limits=bounds, bodies=bodies, durations=durations)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
        self.assertAlmostEqual(durations[0], 0.2 * 0.9)
        self.assertAlmostEqual(durations[1], 0.021084 * 1.6)
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.0", "y": "-0.8"})
        self.assertEqual(bodies[3].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "-0.8", "y": "0.0"})

    async def test_limited_move_uses_configured_times_and_speed(self):
        bodies, durations = [], []
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, 0)], bodies=bodies, durations=durations,
            motion_config={"pan_seconds": 1.7, "tilt_seconds": 1.7, "speed": 0.8})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
        self.assertAlmostEqual(durations[0], 0.85)
        self.assertAlmostEqual(durations[1], 0.17)
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.0", "y": "-0.8"})
        self.assertEqual(bodies[3].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "-0.8", "y": "0.0"})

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
        self.assertAlmostEqual(pan, -0.2, places=3)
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
        self.assertAlmostEqual(durations[0], 0.0625 * 0.9)
        self.assertAlmostEqual(durations[1], 0.05 * 1.6)
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").get("y"), "0.8")
        self.assertEqual(bodies[3].find(f".//{{{SCHEMA}}}PanTilt").get("x"), "0.8")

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
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetStatus"])
        bodies, durations = [], []
        inward = RELATIVE_MOVE.replace('x="-0.1" y="-0.5"', 'x="0.1" y="0"')
        response, requests = await self.perform_limited_request(
            inward, [(-1, -1)], limits=bounds, bodies=bodies, durations=durations)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])
        self.assertEqual(bodies[1].find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "0.8", "y": "0.0"})
        self.assertAlmostEqual(durations[0], 0.16)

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

    async def test_both_fixed_axes_reject_motion(self):
        response, requests = await self.perform_limited_request(
            RELATIVE_MOVE, [(0, 0)],
            limits={"pan_min": 0, "pan_max": 0, "tilt_min": 0, "tilt_max": 0},
        )
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("ContinuousMove", requests)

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
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetStatus"])

    async def test_fov_does_not_move_if_position_check_hangs(self):
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, ["hang"])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetStatus"])

    async def test_fov_stops_and_does_not_report_success_for_move_fault(self):
        response, requests = await self.perform_limited_request(RELATIVE_MOVE, [(0, 0)], failed_operation="ContinuousMove")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(requests, ["GetStatus", "ContinuousMove", "Stop"])

    async def test_moves_that_cannot_be_bounded_are_rejected(self):
        for operation, position in (("ContinuousMove", ""), ("GotoPreset", "")):
            body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                    f'<s:Body><t:{operation}>{position}</t:{operation}></s:Body></s:Envelope>')
            response, requests = await self.perform_limited_request(body, [])
            self.assertEqual(response.status_code, 502)
            self.assertEqual(requests, [])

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
