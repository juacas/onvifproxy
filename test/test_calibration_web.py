import asyncio
import math
import socket
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import app.onvif_fov_proxy as proxy


SOAP = "http://www.w3.org/2003/05/soap-envelope"
DEVICE = "http://www.onvif.org/ver10/device/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"
PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
SCHEMA = "http://www.onvif.org/ver10/schema"
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.call_headers = []
        self.fail_operation = None
        self.status_position = '<tt:Position><tt:PanTilt x="0.240951" y="1.000000"/></tt:Position>'
        self.status_positions = None
        self.status_fail_on_calls = set()
        self.status_wait = None
        self.status_started = None
        test = self

        class FakeUpstream:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers):
                test.calls.append(("snapshot", url))
                content = b"before" if sum(x[0] == "snapshot" for x in test.calls) == 1 else b"after"
                return httpx.Response(200, content=content, headers={"content-type": "image/jpeg"},
                                      request=httpx.Request("GET", url))

            async def request(self, method, url, content, headers):
                operation = proxy.get_soap_operation(content)
                test.calls.append((operation, ET.fromstring(content)))
                test.call_headers.append(headers)
                if operation == test.fail_operation:
                    body = f'<s:Envelope xmlns:s="{SOAP}"><s:Body><s:Fault/></s:Body></s:Envelope>'
                elif operation == "GetStatus":
                    status_call = sum(call[0] == "GetStatus" for call in test.calls)
                    if status_call in test.status_fail_on_calls:
                        raise httpx.ConnectError("simulated connection failure", request=httpx.Request(method, url))
                    if test.status_wait is not None:
                        test.status_started.set()
                        await test.status_wait.wait()
                    if test.status_positions is None:
                        position = test.status_position
                    elif len(test.status_positions) == 1:
                        position = test.status_positions[0]
                    else:
                        position = test.status_positions.pop(0)
                    body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                            f'<s:Body><t:GetStatusResponse><t:PTZStatus>{position}</t:PTZStatus>'
                            '</t:GetStatusResponse></s:Body></s:Envelope>')
                else:
                    body = f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body><t:{operation}Response/></s:Body></s:Envelope>'
                return httpx.Response(200, content=body, request=httpx.Request(method, url))

        self.fake = FakeUpstream
        self.app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "snapshot_url": "http://frigate/api/test/latest.jpg",
            "pan_seconds": 1.3, "tilt_seconds": 0.9, "speed": 0.8, "sequential_axes": True,
        })
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url="http://proxy:8211",
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_cross_origin_is_rejected(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            cross_origin = await self.client.get("/calibration/snapshot", headers={
                "Origin": "http://evil.example",
            })
        self.assertEqual(cross_origin.status_code, 403)
        self.assertEqual(self.calls, [])

    async def test_canvas_renderer_is_served_locally(self):
        response = await self.client.get("/calibration/ptz-overlay.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("javascript", response.headers["content-type"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("class PTZOverlayRenderer", response.text)

    async def test_snapshot_and_fov_before_after(self):
        headers = {"Origin": "http://proxy:8211"}
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/move", headers=headers, json={
                "username": "cam-user", "password": "cam-secret", "profile": "p&1", "x": -0.1, "y": -0.5,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([call[0] for call in self.calls], [
            "snapshot", "ContinuousMove", "Stop", "ContinuousMove", "Stop", "snapshot",
        ])
        self.assertEqual(response.json()["before"], "data:image/jpeg;base64,YmVmb3Jl")
        self.assertEqual(response.json()["after"], "data:image/jpeg;base64,YWZ0ZXI=")
        root = self.calls[1][1]
        self.assertEqual(root.find(f".//{{{PTZ}}}ProfileToken").text, "p&1")
        self.assertEqual(root.find(f".//{{{WSSE}}}Username").text, "cam-user")
        self.assertNotIn("cam-secret", ET.tostring(root, encoding="unicode"))
        self.assertEqual(root.find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "-0.8", "y": "0.0"})
        commands = [call for call in self.calls if call[0] != "snapshot"]
        nonces = [body.findtext(f".//{{{WSSE}}}Nonce") for _, body in commands]
        self.assertNotIn(None, nonces)
        self.assertEqual(len(set(nonces)), len(commands))
        for (operation, _), headers in zip(commands, self.call_headers, strict=True):
            self.assertIn(f'action="{PTZ}/{operation}"', headers["content-type"])

    async def test_invalid_fov_does_not_move(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            response = await self.client.post("/calibration/move", json={
                "username": "u", "password": "p", "profile": "p", "x": 1.01, "y": 0,
            })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.calls, [])

    async def test_live_calibration_move_skips_snapshots(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake), patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/move", json={
                "username": "u", "password": "p", "x": 0.1, "y": 0, "snapshots": False,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("before", response.json())
        self.assertNotIn("after", response.json())
        self.assertEqual([operation for operation, _ in self.calls], ["ContinuousMove", "Stop"])

    async def test_frigate_mode_checks_limits_and_uses_manual_velocity(self):
        bounds = {"pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.3, "tilt_max": 0.3}
        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "ptz_limits": bounds,
            "fov_absolute": {"pan_units_per_fov": -1, "tilt_units_per_fov": 1},
        })
        self.status_position = '<tt:Position><tt:PanTilt x="-0.5" y="0"/></tt:Position>'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                for x in (1, -1):
                    response = await client.post("/calibration/manual-move", json={
                        "username": "u", "password": "p", "profile": "p&1", "x": x, "y": 0,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), {"moved": x < 0})
        self.assertEqual([operation for operation, _ in self.calls],
                         ["GetStatus", "GetStatus", "ContinuousMove", "Stop"])
        root = self.calls[2][1]
        self.assertEqual(root.find(f".//{{{SCHEMA}}}PanTilt").attrib, {"x": "-0.5", "y": "0.0"})
        self.assertEqual(root.findtext(f".//{{{PTZ}}}ProfileToken"), "p&1")

    async def test_measure_fov_uses_configured_pulse_and_reports_displacement(self):
        config = {
            "ip": "fake-camera", "proxy_port": 8211, "pan_seconds": 1.7,
            "tilt_seconds": 1.7, "speed": 0.8, "sequential_axes": True,
            "ptz_limits": {"pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5},
        }
        app = proxy.create_camera_app("test", config)
        def position(pan, tilt):
            return f'<tt:Position><tt:PanTilt x="{pan}" y="{tilt}"/></tt:Position>'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            for axis, direction, before, after in (
                ("pan", 1, (0.1, 0), (0.12, 0)),
                ("tilt", -1, (0.12, 0), (0.12, -0.03)),
            ):
                self.calls.clear()
                self.call_headers.clear()
                self.status_positions = [position(*before)] * 3 + [position(*after)] * 3
                with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                     patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
                     patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                    response = await client.post("/calibration/measure-fov", json={
                        "username": "u", "password": "p", "profile": "p&1",
                        "axis": axis, "direction": direction, "confirm_unbounded": True,
                    })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual([call[0] for call in self.calls], [
                    "GetStatus", "GetStatus", "GetStatus", "ContinuousMove", "Stop",
                    "GetStatus", "GetStatus", "GetStatus",
                ])
                result = response.json()
                index = 0 if axis == "pan" else 1
                self.assertAlmostEqual(result["delta"], after[index] - before[index])
                self.assertAlmostEqual(result["units_per_fov"], abs(after[index] - before[index]) / 0.1)
                self.assertAlmostEqual(result["duration"], 0.17)
                self.assertAlmostEqual(sleep.call_args_list[2].args[0], 0.17)
                velocity = self.calls[3][1].find(f".//{{{SCHEMA}}}PanTilt")
                self.assertEqual(float(velocity.get("x")), 0.8 * direction if axis == "pan" else 0)
                self.assertEqual(float(velocity.get("y")), 0.8 * direction if axis == "tilt" else 0)
                self.assertEqual(self.calls[3][1].find(f".//{{{PTZ}}}ProfileToken").text, "p&1")
                move_nonce = self.calls[3][1].find(f".//{{{WSSE}}}Nonce").text
                stop_nonce = self.calls[4][1].find(f".//{{{WSSE}}}Nonce").text
                self.assertNotEqual(move_nonce, stop_nonce)
                self.assertIn(f"{PTZ}/ContinuousMove", self.call_headers[3]["content-type"])
                self.assertIn(f"{PTZ}/Stop", self.call_headers[4]["content-type"])
                self.assertNotIn("fov_absolute", config)

    async def test_measure_fov_accepts_reversed_increment_and_non_generic_space(self):
        space = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionSpace"

        def position(pan):
            return (f'<tt:Position><tt:PanTilt x="{pan}" y="-1.000000" '
                    f'space="{space}"/></tt:Position>')

        self.status_positions = [position("0.115324")] * 3 + [position("0.075862")] * 3
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan",
                "direction": 1, "confirm_unbounded": True,
            })

        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertAlmostEqual(result["delta"], -0.039462)
        self.assertAlmostEqual(result["units_per_fov"], -0.39462)
        velocity = next(call[1].find(f".//{{{SCHEMA}}}PanTilt")
                        for call in self.calls if call[0] == "ContinuousMove")
        self.assertEqual(float(velocity.get("x")), 0.8)

    async def test_measure_fov_requires_explicit_confirmation_and_valid_input(self):
        for values in (
            {"axis": "pan", "direction": 1},
            {"axis": "pan", "direction": True, "confirm_unbounded": True},
            {"axis": "zoom", "direction": 1, "confirm_unbounded": True},
            {"axis": "pan", "direction": 1, "confirm_unbounded": True, "ignore_move_status": "true"},
        ):
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                response = await self.client.post("/calibration/measure-fov", json={
                    "username": "u", "password": "p", **values,
                })
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.calls, [])

    async def test_measure_fov_rejects_moving_camera_before_pulse(self):
        self.status_position += '<tt:MoveStatus><tt:PanTilt>MOVING</tt:PanTilt></tt:MoveStatus>'
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan",
                "direction": 1, "confirm_unbounded": True,
            })
        self.assertEqual(response.status_code, 409)
        self.assertIn("no se envió ningún pulso", response.json()["detail"].lower())
        self.assertIn("MoveStatus MOVING", response.json()["detail"])
        self.assertEqual([call[0] for call in self.calls], ["GetStatus"])

    async def test_measure_fov_can_override_unreliable_status_when_positions_are_stable(self):
        for state in ("MOVING", "UNKNOWN"):
            self.calls.clear()
            def position(pan):
                return (f'<tt:Position><tt:PanTilt x="{pan}" y="0"/></tt:Position>'
                        f'<tt:MoveStatus><tt:PanTilt>{state}</tt:PanTilt></tt:MoveStatus>')
            self.status_positions = [position(0.1)] * 3 + [position(0.12)] * 3
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await self.client.post("/calibration/measure-fov", json={
                    "username": "u", "password": "p", "axis": "pan", "direction": 1,
                    "confirm_unbounded": True, "ignore_move_status": True,
                })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertAlmostEqual(response.json()["units_per_fov"], 0.2)
            self.assertEqual(response.json()["after"]["move_status"]["pan_tilt"], state)

    async def test_override_does_not_allow_unstable_positions(self):
        def position(pan):
            return (f'<tt:Position><tt:PanTilt x="{pan}" y="0"/></tt:Position>'
                    '<tt:MoveStatus><tt:PanTilt>MOVING</tt:PanTilt></tt:MoveStatus>')
        self.status_positions = [position(0.1), position(0.105), position(0.1)]
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan", "direction": 1,
                "confirm_unbounded": True, "ignore_move_status": True,
            })
        self.assertEqual(response.status_code, 409)
        self.assertIn("no es estable", response.json()["detail"])
        self.assertNotIn("ContinuousMove", [call[0] for call in self.calls])

    async def test_measure_fov_surfaces_stop_failure(self):
        self.fail_operation = "Stop"
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan",
                "direction": 1, "confirm_unbounded": True,
            })
        self.assertEqual(response.status_code, 502)
        self.assertIn("pudo moverse", response.json()["detail"])
        self.assertEqual([call[0] for call in self.calls], [
            "GetStatus", "GetStatus", "GetStatus", "ContinuousMove", "Stop", "Stop",
        ])

    async def test_measure_fov_rejects_unstable_or_zero_displacement(self):
        def position(pan):
            return f'<tt:Position><tt:PanTilt x="{pan}" y="0"/></tt:Position>'
        for after in ((0.1,) * 17, (0.12, 0.13) * 9):
            self.calls.clear()
            self.status_positions = [position(0.1)] * 3 + [position(value) for value in after]
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await self.client.post("/calibration/measure-fov", json={
                    "username": "u", "password": "p", "axis": "pan",
                    "direction": 1, "confirm_unbounded": True,
                })
            self.assertEqual(response.status_code, 502)
            self.assertIn("pudo moverse", response.json()["detail"])
            self.assertIn("Stop", [call[0] for call in self.calls])

    async def test_measure_fov_waits_for_delayed_position_and_stationary_status(self):
        def position(pan, state):
            return (f'<tt:Position><tt:PanTilt x="{pan}" y="0"/></tt:Position>'
                    f'<tt:MoveStatus><tt:PanTilt>{state}</tt:PanTilt></tt:MoveStatus>')
        self.status_positions = (
            [position(0.1, "IDLE")] * 7
            + [position(0.11, "MOVING"), position(0.12, "IDLE")] * 2
            + [position(0.12, "IDLE")] * 2
        )
        self.status_fail_on_calls = {4, 5}
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan",
                "direction": 1, "confirm_unbounded": True,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertAlmostEqual(response.json()["delta"], 0.02)
        self.assertEqual(sum(call[0] == "ContinuousMove" for call in self.calls), 1)
        self.assertEqual(sum(call[0] == "Stop" for call in self.calls), 1)

    async def test_measure_fov_reports_unchanged_position_after_wait(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan",
                "direction": 1, "confirm_unbounded": True,
            })
        self.assertEqual(response.status_code, 502)
        self.assertIn("No se observó un desplazamiento estable", response.json()["detail"])
        self.assertIn("última posición", response.json()["detail"])
        self.assertEqual(sum(call[0] == "GetStatus" for call in self.calls), 20)

    async def test_measurement_rejects_concurrent_forwarded_movements(self):
        self.status_wait = asyncio.Event()
        self.status_started = asyncio.Event()
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            measuring = asyncio.create_task(self.client.post("/calibration/measure-fov", json={
                "username": "u", "password": "p", "axis": "pan",
                "direction": 1, "confirm_unbounded": True,
            }))
            try:
                await asyncio.wait_for(self.status_started.wait(), timeout=1)
                for operation in ("ContinuousMove", "AbsoluteMove"):
                    body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                            f'<t:{operation}/></s:Body></s:Envelope>')
                    response = await self.client.post("/onvif/service", content=body)
                    self.assertEqual(response.status_code, 502)
                    self.assertNotIn(operation, [call[0] for call in self.calls])
                stop = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                        '<t:Stop/></s:Body></s:Envelope>')
                response = await self.client.post("/onvif/service", content=stop)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Stop", [call[0] for call in self.calls])
            finally:
                self.status_wait.set()
                result = await measuring
            self.assertEqual(result.status_code, 409)
            self.assertNotIn("ContinuousMove", [call[0] for call in self.calls])

    async def test_fov_saturates_one_axis_and_moves_the_other(self):
        self.status_position = '<tt:Position><tt:PanTilt x="0" y="-0.5"/></tt:Position>'
        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "snapshot_url": "http://frigate/api/test/latest.jpg",
            "pan_seconds": 1.3, "tilt_seconds": 0.9, "speed": 0.8, "sequential_axes": True,
            "position_feedback": False,
            "ptz_limits": {"pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5},
            "fov_absolute": {"pan_units_per_fov": 1.0, "tilt_units_per_fov": 1.0},
        })
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                response = await client.post("/calibration/move", json={
                    "username": "u", "password": "p", "profile": "p", "x": -0.1, "y": -0.5,
                })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["limited_axes"], ["tilt"])
        moves = [root for operation, root in self.calls if operation == "ContinuousMove"]
        self.assertEqual(len(moves), 1)
        velocity = moves[0].find(f".//{{{SCHEMA}}}PanTilt")
        self.assertEqual(float(velocity.get("x")), -0.8)
        self.assertEqual(float(velocity.get("y")), 0)
        self.assertFalse(response.json()["may_still_move"])
        self.assertEqual(response.json()["before"], "data:image/jpeg;base64,YmVmb3Jl")
        self.assertEqual(response.json()["after"], "data:image/jpeg;base64,YWZ0ZXI=")

    async def test_full_range_fov_matches_frigate(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
             patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
            response = await self.client.post("/calibration/move", json={
                "username": "u", "password": "p", "profile": "p", "x": -0.92, "y": -0.54,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([call[0] for call in self.calls], [
            "snapshot", "ContinuousMove", "Stop", "ContinuousMove", "Stop", "snapshot",
        ])
        self.assertEqual(self.calls[1][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "-0.8", "y": "0.0"})
        self.assertEqual(self.calls[3][1].find(f".//{{{SCHEMA}}}PanTilt").attrib,
                         {"x": "0.0", "y": "-0.8"})
        self.assertEqual((response.json()["x"], response.json()["y"]), (-0.92, -0.54))
        self.assertAlmostEqual(sleep.call_args_list[0].args[0], 0.598)
        self.assertAlmostEqual(sleep.call_args_list[1].args[0], 0.243)

    async def test_calibration_and_onvif_use_same_relative_coordinates(self):
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Body>'
                '<t:RelativeMove><t:ProfileToken>p</t:ProfileToken><t:Translation>'
                '<tt:PanTilt x="-0.996" y="0.014"/></t:Translation></t:RelativeMove>'
                '</s:Body></s:Envelope>')
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
             patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
            calibration = await self.client.post("/calibration/move", json={
                "username": "u", "password": "p", "profile": "p",
                "x": -0.996, "y": 0.014, "snapshots": False,
            })
            first_durations = [call.args[0] for call in sleep.call_args_list]
            first_operations = [call[0] for call in self.calls]
            sleep.reset_mock()
            self.calls.clear()
            onvif = await self.client.post("/onvif/service", content=body)
            second_durations = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(calibration.status_code, 200, calibration.text)
        self.assertEqual(onvif.status_code, 200, onvif.text)
        self.assertEqual(first_operations, [call[0] for call in self.calls])
        self.assertEqual(first_durations, second_durations)
        self.assertAlmostEqual(first_durations[0], 0.498 * 1.3)

    async def test_spherical_calibration_uses_native_tilt_and_sequential_moves(self):
        self.status_position = '<tt:Position><tt:PanTilt x="0" y="0"/></tt:Position>'
        config = {"ip": "camera", "proxy_port": 8211, "pan_seconds": 2.0, "tilt_seconds": 2.0,
                  "position_feedback": False,
                  "ptz_model": "spherical", "ptz_limits": {
                      "pan_min": -1, "pan_max": 1, "tilt_min": -1, "tilt_max": 1},
                  "fov_absolute": {"pan_units_per_fov": 0.1, "tilt_units_per_fov": 0.1},
                  "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 90,
                                    "tilt_zero_position": 0, "tilt_degrees_per_unit": 90,
                                    "settle_seconds": 0}}
        app = proxy.create_camera_app("test", config, onvif_password="p")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
                 patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                result = await client.post("/calibration/move", json={"username": "u", "password": "p",
                                           "x": 1, "y": 0.5, "snapshots": False})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual([x[0] for x in self.calls],
                                 ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
                expected_pan = math.atan(1) / (math.pi / 2) * 2
                expected_tilt = math.atan2(0.5, math.sqrt(2)) / (math.pi / 2) * 2
                self.assertAlmostEqual(sleep.call_args_list[0].args[0], expected_pan)
                self.assertAlmostEqual(sleep.call_args_list[1].args[0], expected_tilt)
                sleep.reset_mock()
                self.calls.clear()
                envelope = ET.fromstring(
                    f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Body>'
                    '<t:RelativeMove><t:ProfileToken>profile_1</t:ProfileToken><t:Translation>'
                    '<tt:PanTilt x="1" y="0.5"/></t:Translation></t:RelativeMove>'
                    '</s:Body></s:Envelope>'
                )
                header = ET.Element(f"{{{SOAP}}}Header")
                header.append(proxy.username_security("u", "p"))
                envelope.insert(0, header)
                onvif = await client.post("/onvif/service", content=ET.tostring(envelope))
                self.assertEqual(onvif.status_code, 200, onvif.text)
                self.assertEqual([x[0] for x in self.calls],
                                 ["GetStatus", "ContinuousMove", "Stop", "ContinuousMove", "Stop"])
                self.assertAlmostEqual(sleep.call_args_list[0].args[0], expected_pan)
                self.assertAlmostEqual(sleep.call_args_list[1].args[0], expected_tilt)
                status = await client.post("/calibration/status", json={"username": "u", "password": "p"})
                self.assertEqual(status.status_code, 200)
                self.assertEqual(status.json()["spherical_grid"]["tilt_degrees"], 0)
                self.assertTrue(status.json()["spherical_grid"]["lines"])
                intrinsics = status.json()["spherical_grid"]["intrinsics"]
                self.assertAlmostEqual(intrinsics["fx"], 0.5)
                self.assertAlmostEqual(intrinsics["fy"], 0.5)
                self.assertEqual(status.json()["spherical_grid"]["motion_position_source"], "native")

    async def test_spherical_without_limits_rejects_movement(self):
        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8211,
                                     "ptz_model": "spherical", "spherical_ptz": {
                                         "hfov_degrees": 90, "vfov_degrees": 90,
                                         "tilt_zero_position": 0, "tilt_degrees_per_unit": 90}})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                result = await client.post("/calibration/move", json={"username": "u", "password": "p",
                                           "x": 1, "y": 0, "snapshots": False})
        self.assertEqual(result.status_code, 409)
        self.assertFalse(self.calls)

    async def test_spherical_grid_is_available_with_basic_motion(self):
        self.status_position = '<tt:Position><tt:PanTilt x="0" y="0"/></tt:Position>'
        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8211,
                                     "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 60,
                                                       "tilt_zero_position": 0, "tilt_degrees_per_unit": 90}})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            projection = await client.get("/calibration/projection")
            self.assertEqual(projection.json(), {"spherical": True, "ptz_model": "basic"})
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                result = await client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["spherical_grid"]["lines"])

    async def test_grid_uses_proxy_native_position_even_with_old_estimated_setting(self):
        self.status_position = '<tt:Position><tt:PanTilt x="0.2" y="0.3"/></tt:Position>'
        config = {"ip": "camera", "proxy_port": 8210,
                  "spherical_ptz": {"hfov_degrees": 80, "vfov_degrees": 70,
                                    "tilt_zero_position": 1, "tilt_degrees_per_unit": -30,
                                    "grid_position_source": "estimated", "grid_tilt_zero_position": 0.8,
                                    "grid_tilt_degrees_per_unit": 60}}
        app = proxy.create_camera_app("test", config)
        account = {"username": "u", "password": "p"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy, "save_camera_grid_calibration") as save:
                status = (await client.post("/calibration/status", json=account)).json()
                grid = status["spherical_grid"]
                self.assertEqual((status["pan"], status["tilt"]), (0.2, 0.3))
                self.assertEqual((grid["pan_position"], grid["tilt_position"]), (0.2, 0.3))
                self.assertEqual(grid["position_source"], "native")
                self.assertEqual(grid["tilt_zero_position"], 1)
                self.assertAlmostEqual(grid["tilt_degrees"], 21)
                soap = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                        '<t:GetStatus><t:ProfileToken>profile_1</t:ProfileToken></t:GetStatus>'
                        '</s:Body></s:Envelope>')
                proxied = await client.post("/onvif/service", content=soap)
                self.assertEqual(proxied.status_code, 200)
                vector = ET.fromstring(proxied.content).find(f".//{{{SCHEMA}}}Position/{{{SCHEMA}}}PanTilt")
                self.assertEqual((float(vector.get("x")), float(vector.get("y"))),
                                 (grid["pan_position"], grid["tilt_position"]))
                mark = await client.post("/calibration/grid/horizon", json=account)
                self.assertEqual(mark.status_code, 200, mark.text)
                self.assertEqual(mark.json()["position_source"], "native")
                self.assertEqual(save.call_args.args[1], {"grid_reference_preset": None,
                                 "grid_tilt_zero_position": 0.3, "grid_tilt_scale_mode": "fixed",
                                 "grid_tilt_degrees_per_unit": -30})
                grid = (await client.post("/calibration/status", json=account)).json()["spherical_grid"]
                self.assertAlmostEqual(grid["tilt_degrees"], 0)

    def test_config_allows_legacy_estimated_grid_with_native_proxy_position(self):
        content = '''cameras:
  test:
    ip: camera
    proxy_port: 8210
    spherical_ptz:
      hfov_degrees: 80
      vfov_degrees: 70
      tilt_zero_position: 1
      tilt_degrees_per_unit: -30
      grid_position_source: estimated
      grid_tilt_zero_position: 0.8
      grid_tilt_degrees_per_unit: 60
'''
        self.assertIn("test", proxy.validate_config_document(content))

    async def test_grid_tracks_native_pan_and_tilt_and_reuses_geometry_for_pan(self):
        self.status_positions = [
            '<tt:Position><tt:PanTilt x="0" y="0"/></tt:Position>',
            '<tt:Position><tt:PanTilt x="0.25" y="0"/></tt:Position>',
            '<tt:Position><tt:PanTilt x="0.25" y="0.1"/></tt:Position>',
        ]
        app = proxy.create_camera_app("test", {"ip": "camera", "proxy_port": 8211,
                                     "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 60,
                                                       "tilt_zero_position": 0, "tilt_degrees_per_unit": 90}})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy, "spherical_grid", wraps=proxy.spherical_grid) as calculate:
                grids = [(await client.post("/calibration/status", json={"username": "u", "password": "p"})).json()["spherical_grid"]
                         for _ in range(3)]
        self.assertEqual([grid["pan_position"] for grid in grids], [0, 0.25, 0.25])
        self.assertEqual([grid["tilt_degrees"] for grid in grids], [0, 0, 9])
        self.assertEqual(grids[0]["lines"], grids[1]["lines"])
        self.assertNotEqual(grids[1]["lines"], grids[2]["lines"])
        self.assertEqual(calculate.call_count, 2)

    async def test_grid_tracks_calibrated_pan_and_native_horizon(self):
        self.status_positions = [
            '<tt:Position><tt:PanTilt x="0" y="1"/></tt:Position>',
            '<tt:Position><tt:PanTilt x="0.025" y="1"/></tt:Position>',
            '<tt:Position><tt:PanTilt x="0.025" y="0.9"/></tt:Position>',
        ]
        app = proxy.create_camera_app("test", {
            "ip": "camera", "proxy_port": 8211,
            "fov_absolute": {"pan_units_per_fov": 0.25, "tilt_units_per_fov": 0.25},
            "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 60,
                              "tilt_zero_position": 1, "tilt_degrees_per_unit": -90},
        })
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                grids = [(await client.post("/calibration/status", json={"username": "u", "password": "p"})).json()["spherical_grid"]
                         for _ in range(3)]
        self.assertEqual(grids[0]["tilt_degrees"], 0)
        self.assertEqual(grids[0]["tilt_zero_position"], 1)
        self.assertEqual(grids[0]["position_source"], "native")
        self.assertTrue(grids[1]["pan_tracks"])
        self.assertNotEqual(grids[0]["lines"], grids[1]["lines"])
        self.assertAlmostEqual(grids[2]["tilt_degrees"], 9)
        horizon = next(line for line in grids[2]["lines"] if line["kind"] == "elevation" and line["angle"] == 0)
        self.assertTrue(all(y > 0.5 for x, y in horizon["points"] if 0.45 <= x <= 0.55))

    async def test_mark_horizon_uses_estimated_position_when_native_tilt_is_fixed(self):
        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            payload = {
                "GetPresets": '<t:Preset token="ref"><tt:Name>pos1</tt:Name></t:Preset>',
                "GetStatus": '<t:PTZStatus><tt:Position><tt:PanTilt x="0" y="1"/></tt:Position></t:PTZStatus>',
            }.get(operation, "")
            return httpx.Response(200, request=httpx.Request(method, url), content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Body>'
                f'<t:{operation}Response>{payload}</t:{operation}Response></s:Body></s:Envelope>'
            ))

        config = {"ip": "camera", "proxy_port": 8211, "position_reference_preset": "pos1",
                  "tilt_seconds": 1.6, "sequential_axes": True,
                  "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 60,
                                    "tilt_zero_position": 1, "tilt_degrees_per_unit": -90}}
        app = proxy.create_camera_app("test", config)
        account = {"username": "u", "password": "p", "profile": "p1"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy, "save_camera_grid_calibration") as save, \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                unknown = await client.post("/calibration/grid/horizon", json=account)
                self.assertEqual(unknown.status_code, 409)
                recall = await client.post("/calibration/onvif", json={**account, "operation": "GotoPreset", "preset_token": "ref"})
                self.assertIsNone(recall.json()["error"])
                move = {**account, "x": 0, "y": 0.4, "snapshots": False}
                self.assertEqual((await client.post("/calibration/move", json=move)).status_code, 200)
                marked = await client.post("/calibration/grid/horizon", json=account)
                self.assertEqual(marked.status_code, 200, marked.text)
                self.assertAlmostEqual(marked.json()["position"], 0.2)
                saved = save.call_args.args[1]
                self.assertEqual(saved["grid_reference_preset"], "pos1")
                self.assertNotIn("grid_position_source", saved)
                self.assertEqual(saved["grid_tilt_scale_mode"], "fov")
                self.assertEqual(saved["grid_tilt_degrees_per_unit"], 60)
                level = (await client.post("/calibration/status", json=account)).json()["spherical_grid"]
                self.assertAlmostEqual(level["tilt_degrees"], 0)
                self.assertEqual(level["tilt_scale_mode"], "fov")
                self.assertEqual(level["tilt_degrees_per_unit"], 60)
                self.assertEqual((await client.post("/calibration/move", json=move)).status_code, 200)
                raised = (await client.post("/calibration/status", json=account)).json()["spherical_grid"]
                self.assertAlmostEqual(raised["tilt_degrees"], 12)
                self.assertNotEqual(level["lines"], raised["lines"])
                self.assertEqual(config["spherical_ptz"]["tilt_zero_position"], 1)

    async def test_save_grid_horizon_preserves_existing_spherical_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cameras.yaml"
            path.write_text("cameras:\n  test:\n    spherical_ptz:\n      tilt_zero_position: 1.0 # native horizon\n", encoding="utf-8")
            with patch.object(proxy, "CONFIG_PATH", str(path)):
                proxy.save_camera_grid_calibration("test", {"grid_reference_preset": "pos1", "grid_tilt_zero_position": 0.2})
            content = path.read_text(encoding="utf-8")
            self.assertIn("# native horizon", content)
            settings = proxy.yaml.safe_load(content)["cameras"]["test"]["spherical_ptz"]
            self.assertEqual(settings["tilt_zero_position"], 1)
            self.assertEqual(settings["grid_tilt_zero_position"], 0.2)
            self.assertNotIn("grid_position_source", settings)

    async def test_spherical_pan_is_clamped_to_configured_limit(self):
        self.status_position = '<tt:Position><tt:PanTilt x="0.49" y="0"/></tt:Position>'
        config = {"ip": "camera", "proxy_port": 8211, "pan_seconds": 2.0,
                  "position_feedback": False,
                  "ptz_model": "spherical", "ptz_limits": {
                      "pan_min": -0.5, "pan_max": 0.5, "tilt_min": -1, "tilt_max": 1},
                  "fov_absolute": {"pan_units_per_fov": 0.1, "tilt_units_per_fov": 0.1},
                  "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 90,
                                    "tilt_zero_position": 0, "tilt_degrees_per_unit": 90,
                                    "settle_seconds": 0}}
        app = proxy.create_camera_app("test", config)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake), \
                 patch.object(proxy, "remaining_move_time", side_effect=lambda start, duration, now: duration), \
                 patch.object(proxy.asyncio, "sleep", return_value=None) as sleep:
                response = await client.post("/calibration/move", json={"username": "u", "password": "p",
                                             "x": 1, "y": 0, "snapshots": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["limited_axes"], ["pan"])
        self.assertAlmostEqual(sleep.call_args_list[0].args[0], 0.2)

    async def test_read_camera_position(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            response = await self.client.post("/calibration/status", json={
                "username": "u", "password": "p", "profile": "p&1",
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "pan": 0.240951, "tilt": 1.0, "move_status": {"pan_tilt": None, "zoom": None},
            "effective_move_status": {"pan_tilt": "IDLE", "zoom": "IDLE"},
        })
        self.assertEqual(self.calls[0][0], "GetStatus")
        self.assertEqual(self.calls[0][1].find(f".//{{{PTZ}}}ProfileToken").text, "p&1")

    async def test_profiles_use_advertised_media_path_on_configured_camera(self):
        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            self.calls.append((operation, url))
            if url.endswith("/onvif/device_service"):
                return httpx.Response(404)
            if operation == "GetCapabilities":
                body = (f'<d:GetCapabilitiesResponse xmlns:d="{DEVICE}"><d:Capabilities>'
                        '<tt:Media><tt:XAddr>http://reported-camera:9999/media/custom?channel=1</tt:XAddr>'
                        '</tt:Media></d:Capabilities></d:GetCapabilitiesResponse>')
            else:
                body = (f'<m:GetProfilesResponse xmlns:m="{MEDIA}">'
                        '<m:Profiles token="p&amp;1"><tt:Name>Principal</tt:Name>'
                        '<tt:PTZConfiguration token="ptz1"/></m:Profiles>'
                        '<m:Profiles token="sub"><tt:Name>Secundario</tt:Name></m:Profiles>'
                        '</m:GetProfilesResponse>')
            return httpx.Response(200, content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:tt="{SCHEMA}"><s:Body>{body}</s:Body></s:Envelope>'
            ))

        with patch.object(proxy, "request_upstream", side_effect=upstream):
            response = await self.client.post("/calibration/profiles", json={"username": "u", "password": "p"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"profiles": [
            {"token": "p&1", "name": "Principal", "ptz": True},
            {"token": "sub", "name": "Secundario", "ptz": False},
        ]})
        self.assertEqual(self.calls, [
            ("GetCapabilities", "http://fake-camera:2020/onvif/device_service"),
            ("GetCapabilities", "http://fake-camera:2020/onvif/service"),
            ("GetProfiles", "http://fake-camera:2020/media/custom?channel=1"),
        ])

    async def test_proxy_returns_ptz_profiles_and_spaces_in_schema_order(self):
        relative = f"<tt:URI>{proxy.FOV_TRANSLATION_SPACE}</tt:URI>"
        responses = {
            "GetProfiles": (f'<trt:GetProfilesResponse xmlns:trt="{MEDIA}"><trt:Profiles token="p">'
                            '<tt:PTZConfiguration token="cfg"><tt:Name>PTZ</tt:Name><tt:NodeToken>n</tt:NodeToken>'
                            '<tt:DefaultContinuousPanTiltVelocitySpace>continuous</tt:DefaultContinuousPanTiltVelocitySpace>'
                            '<tt:DefaultRelativePanTiltTranslationSpace>relative</tt:DefaultRelativePanTiltTranslationSpace>'
                            '</tt:PTZConfiguration></trt:Profiles></trt:GetProfilesResponse>'),
            "GetConfigurationOptions": (
                f'<t:GetConfigurationOptionsResponse xmlns:t="{PTZ}"><t:PTZConfigurationOptions><tt:Spaces>'
                '<tt:AbsoluteZoomPositionSpace/><tt:AbsolutePanTiltPositionSpace/>'
                f'<tt:RelativePanTiltTranslationSpace>{relative}</tt:RelativePanTiltTranslationSpace>'
                '</tt:Spaces></t:PTZConfigurationOptions></t:GetConfigurationOptionsResponse>'
            ),
        }
        for operation, namespace, parent, expected in (
            ("GetProfiles", MEDIA, "PTZConfiguration",
             ["Name", "NodeToken", "DefaultRelativePanTiltTranslationSpace", "DefaultContinuousPanTiltVelocitySpace"]),
            ("GetConfigurationOptions", PTZ, "Spaces",
             ["AbsolutePanTiltPositionSpace", "AbsoluteZoomPositionSpace", "RelativePanTiltTranslationSpace"]),
        ):
            with self.subTest(operation=operation):
                envelope = f'<s:Envelope xmlns:s="{SOAP}" xmlns:tt="{SCHEMA}"><s:Body>'
                reply = envelope + responses[operation] + "</s:Body></s:Envelope>"
                request = envelope + f'<q:{operation} xmlns:q="{namespace}"/></s:Body></s:Envelope>'
                upstream = AsyncMock(return_value=httpx.Response(200, content=reply))
                with patch.object(proxy, "request_upstream", upstream):
                    response = await self.client.post("/onvif/service", content=request)
                self.assertEqual(response.status_code, 200, response.text)
                children = ET.fromstring(response.content).find(f".//{{{SCHEMA}}}{parent}")
                self.assertEqual([node.tag.rsplit("}", 1)[-1] for node in children], expected)
                if operation == "GetConfigurationOptions":
                    self.assertEqual(response.text.count(proxy.FOV_TRANSLATION_SPACE), 1)

        without_fov = responses["GetConfigurationOptions"].replace(
            f"<tt:RelativePanTiltTranslationSpace>{relative}</tt:RelativePanTiltTranslationSpace>", "",
        ).replace("tt:", "schema:").replace("xmlns:tt=", "xmlns:schema=")
        document = f'<s:Envelope xmlns:s="{SOAP}" xmlns:schema="{SCHEMA}"><s:Body>{without_fov}</s:Body></s:Envelope>'
        fixed = ET.fromstring(proxy.normalize_ptz_response(document, "GetConfigurationOptions"))
        self.assertEqual(fixed.findtext(f".//{{{SCHEMA}}}RelativePanTiltTranslationSpace/{{{SCHEMA}}}URI"),
                         proxy.FOV_TRANSLATION_SPACE)

    async def test_estimated_position_integrates_move_and_reanchors_by_preset_name(self):
        fail_stop = False

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            payload = {
                "GetPresets": ('<t:Preset token="ref-7"><tt:Name>Referencia</tt:Name></t:Preset>'
                               '<t:Preset token="other-8"><tt:Name>Otro</tt:Name></t:Preset>'),
                "GetStatus": '<t:PTZStatus><tt:Position><tt:PanTilt x="0.8" y="0.8"/></tt:Position></t:PTZStatus>',
            }.get(operation, "")
            body = "<s:Fault/>" if fail_stop and operation == "Stop" else f"<t:{operation}Response>{payload}</t:{operation}Response>"
            return httpx.Response(200, request=httpx.Request(method, url), content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                f'<s:Body>{body}</s:Body></s:Envelope>'
            ))

        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "position_reference_preset": "Referencia",
            "pan_seconds": 1.6, "tilt_seconds": 1.6, "speed": 0.8, "sequential_axes": True,
            "spherical_ptz": {"hfov_degrees": 90, "vfov_degrees": 60,
                              "tilt_zero_position": 0, "tilt_degrees_per_unit": 60,
                              "position_source": "estimated"},
        })
        account = {"username": "u", "password": "p", "profile": "p1"}

        def soap(operation, args=""):
            return (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Body>'
                    f'<t:{operation}><t:ProfileToken>p1</t:ProfileToken>{args}</t:{operation}>'
                    '</s:Body></s:Envelope>')

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream):
                initial = await client.post("/calibration/status", json=account)
                self.assertIsNone(initial.json()["pan"])
                self.assertEqual(initial.json()["reference_preset"], "Referencia")
                recall = await client.post("/calibration/onvif", json={
                    **account, "operation": "GotoPreset", "preset_token": "ref-7",
                })
                self.assertIsNone(recall.json()["error"])
                with patch.object(proxy.asyncio, "sleep", return_value=None):
                    moved = await client.post("/calibration/move", json={
                        **account, "x": 0.4, "y": -0.25, "snapshots": False,
                    })
                self.assertEqual(moved.status_code, 200, moved.text)
                status = await client.post("/onvif/service", content=soap("GetStatus"))
                coords = ET.fromstring(status.content).find(f".//{{{SCHEMA}}}Position/{{{SCHEMA}}}PanTilt")
                self.assertEqual(coords.get("space"), proxy.ESTIMATED_POSITION_SPACE)
                self.assertAlmostEqual(float(coords.get("x")), 0.2)
                self.assertAlmostEqual(float(coords.get("y")), -0.125)
                native = await client.post("/onvif/service", content=soap(
                    "ContinuousMove", '<t:Velocity><tt:PanTilt x="0.8" y="0"/></t:Velocity><t:Timeout>PT0.01S</t:Timeout>',
                ))
                self.assertEqual(native.status_code, 200)
                await asyncio.sleep(0.03)
                await client.post("/onvif/service", content=soap("Stop"))
                status = (await client.post("/calibration/status", json=account)).json()
                self.assertAlmostEqual(status["pan"], 0.20625)
                self.assertAlmostEqual(status["tilt"], -0.125)
                self.assertEqual(status["spherical_grid"]["position_source"], "estimated")
                self.assertAlmostEqual(status["spherical_grid"]["tilt_degrees"], -7.5)
                other = await client.post("/onvif/service", content=soap("GotoPreset", "<t:PresetToken>other-8</t:PresetToken>"))
                self.assertEqual(other.status_code, 200)
                unknown = await client.post("/calibration/status", json=account)
                self.assertIsNone(unknown.json()["pan"])
                self.assertIn("spherical_grid_error", unknown.json())
                anchored = await client.post("/onvif/service", content=soap("GotoPreset", "<t:PresetToken>ref-7</t:PresetToken>"))
                self.assertEqual(anchored.status_code, 200)
                status = (await client.post("/calibration/status", json=account)).json()
                self.assertEqual((status["pan"], status["tilt"]), (0.0, 0.0))
                fail_stop = True
                with patch.object(proxy.asyncio, "sleep", return_value=None):
                    failed = await client.post("/calibration/move", json={
                        **account, "x": 0.2, "y": 0, "snapshots": False,
                    })
                self.assertEqual(failed.status_code, 502)
                self.assertIsNone((await client.post("/calibration/status", json=account)).json()["pan"])

    async def test_startup_initializes_reference_after_camera_stops(self):
        calls = []
        states = iter(('MOVING', 'IDLE'))

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            root = ET.fromstring(content)
            calls.append((operation, root))
            if operation == 'GetCapabilities':
                payload = '<t:Capabilities><tt:Media><tt:XAddr>http://fake-camera/onvif/media</tt:XAddr></tt:Media></t:Capabilities>'
                namespace = DEVICE
            elif operation == 'GetProfiles':
                payload = '<t:Profiles token="p&amp;1"><tt:PTZConfiguration/></t:Profiles>'
                namespace = MEDIA
            elif operation == 'GetPresets':
                payload = '<t:Preset token="ref&amp;1"><tt:Name>Referencia</tt:Name></t:Preset>'
                namespace = PTZ
            elif operation == 'GetStatus':
                payload = f'<t:PTZStatus><tt:MoveStatus><tt:PanTilt>{next(states)}</tt:PanTilt></tt:MoveStatus></t:PTZStatus>'
                namespace = PTZ
            else:
                payload, namespace = '', PTZ
            return httpx.Response(200, request=httpx.Request(method, url), content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{namespace}" xmlns:tt="{SCHEMA}">'
                f'<s:Body><t:{operation}Response>{payload}</t:{operation}Response></s:Body></s:Envelope>'
            ))

        app = proxy.create_camera_app('test', {
            'ip': 'fake-camera', 'proxy_port': 8211, 'position_reference_preset': 'Referencia',
        })
        with patch.object(proxy, 'request_upstream', side_effect=upstream), \
             patch.object(proxy.asyncio, 'sleep', return_value=None):
            await app.state.initialize_position_reference('user', 'password')
            self.assertEqual([operation for operation, _ in calls], [
                'GetCapabilities', 'GetProfiles', 'GetPresets', 'GotoPreset', 'GetStatus', 'GetStatus',
            ])
            self.assertEqual(calls[3][1].findtext(f'.//{{{PTZ}}}ProfileToken'), 'p&1')
            self.assertEqual(calls[3][1].findtext(f'.//{{{PTZ}}}PresetToken'), 'ref&1')
            states = iter(('IDLE',))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://proxy') as client:
                status = await client.post('/calibration/status', json={'username': 'user', 'password': 'password'})
            self.assertEqual((status.json()['pan'], status.json()['tilt']), (0.0, 0.0))

    async def test_startup_reference_failure_leaves_position_unknown(self):
        app = proxy.create_camera_app('test', {
            'ip': 'fake-camera', 'proxy_port': 8211, 'position_reference_preset': 'Referencia',
        })
        with patch.object(proxy, 'request_upstream', side_effect=httpx.ConnectError('offline')), \
             self.assertLogs('onvif-fov-proxy', level='WARNING') as logs:
            await app.state.initialize_position_reference('user', 'password')
        self.assertIn('No se pudo inicializar el preset Referencia', '\n'.join(logs.output))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://proxy') as client:
            with patch.object(proxy.httpx, 'AsyncClient', self.fake):
                response = await client.post('/calibration/status', json={'username': 'user', 'password': 'password'})
        self.assertIsNone(response.json()['pan'])

    async def test_absolute_estimate_recalls_reference_before_first_move(self):
        calls = []
        can_recall = False
        move_states = iter(())

        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            calls.append((operation, ET.fromstring(content)))
            if operation == "GetStatus":
                state = next(move_states, "IDLE")
                payload = f"<t:PTZStatus><tt:MoveStatus><tt:PanTilt>{state}</tt:PanTilt></tt:MoveStatus></t:PTZStatus>"
            elif operation == "GetPresets":
                payload = '<t:Preset token="ref&amp;1"><tt:Name>Referencia</tt:Name></t:Preset>'
            else:
                payload = ""
            body = (f"<t:{operation}Response>{payload}</t:{operation}Response>"
                    if operation != "GotoPreset" or can_recall else "<s:Fault/>")
            return httpx.Response(200, request=httpx.Request(method, url), content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                f'<s:Body>{body}</s:Body></s:Envelope>'
            ))

        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "position_reference_preset": "Referencia",
            "pan_seconds": 1.6, "tilt_seconds": 1.6, "speed": 0.8, "sequential_axes": True,
        }, onvif_password="p")
        account = {"username": "u", "password": "p", "profile": "p1"}

        def absolute_request():
            root = ET.fromstring(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Header/><s:Body>'
                '<t:AbsoluteMove><t:ProfileToken>p1</t:ProfileToken><t:Position>'
                f'<tt:PanTilt x="0.5" y="-0.25" space="{proxy.ESTIMATED_POSITION_SPACE}"/></t:Position>'
                '</t:AbsoluteMove></s:Body></s:Envelope>',
            )
            root.find(f"{{{SOAP}}}Header").append(proxy.username_security("u", "p"))
            return ET.tostring(root)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy:8211") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream), \
                 patch.object(proxy.asyncio, "sleep", return_value=None):
                rejected = await client.post("/onvif/service", content=absolute_request())
                self.assertEqual(rejected.status_code, 502)
                self.assertEqual([operation for operation, _ in calls], ["GetStatus", "GetPresets", "GotoPreset"])

                calls.clear()
                can_recall = True
                move_states = iter(("IDLE", "MOVING", "IDLE"))
                accepted = await client.post("/onvif/service", content=absolute_request())
                self.assertEqual(accepted.status_code, 200, accepted.text)
                self.assertEqual(proxy.get_soap_operation(accepted.content), "AbsoluteMoveResponse")
                self.assertEqual([operation for operation, _ in calls], [
                    "GetStatus", "GetPresets", "GotoPreset", "GetStatus", "GetStatus",
                    "ContinuousMove", "Stop", "ContinuousMove", "Stop",
                ])
                self.assertEqual(calls[2][1].findtext(f".//{{{PTZ}}}PresetToken"), "ref&1")
                nonces = [body.findtext(f".//{{{WSSE}}}Nonce") for _, body in calls]
                self.assertNotIn(None, nonces)
                self.assertEqual(len(set(nonces)), len(nonces))
                status = (await client.post("/calibration/status", json=account)).json()
                self.assertAlmostEqual(status["pan"], 0.5)
                self.assertAlmostEqual(status["tilt"], -0.25)

                debug = await client.post("/calibration/onvif", json={
                    **account, "operation": "AbsoluteMove", "pan": 0.25, "tilt": -0.25,
                })
                self.assertIsNone(debug.json()["error"])
                self.assertEqual([entry["operation"] for entry in debug.json()["exchanges"]], ["ContinuousMove", "Stop"])
                status = (await client.post("/calibration/status", json=account)).json()
                self.assertAlmostEqual(status["pan"], 0.25)

    async def test_onvif_debug_preserves_fault_and_redacts_security(self):
        fault = (f'<s:Envelope xmlns:s="{SOAP}"><s:Body><s:Fault><s:Code><s:Value>s:Sender</s:Value>'
                 '<s:Subcode><s:Value>ter:NotAuthorized</s:Value></s:Subcode></s:Code>'
                 '<s:Detail><Username>echoed-user</Username></s:Detail></s:Fault></s:Body></s:Envelope>')
        upstream = AsyncMock(return_value=httpx.Response(
            400, content=fault, headers={"content-type": "application/soap+xml"},
        ))
        account = {"username": "cam-user", "password": "cam-secret", "profile": "p&1"}
        with patch.object(proxy, "request_upstream", upstream):
            response = await self.client.post("/calibration/onvif", json={**account, "operation": "GetStatus"})
            rejected = await self.client.post("/calibration/onvif", json={**account, "operation": "ContinuousMove"})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(upstream.await_count, 1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        trace = response.json()
        self.assertIn("credenciales", trace["error"])
        exchange, = trace["exchanges"]
        self.assertEqual(exchange["status"], 400)
        self.assertEqual(exchange["url"], "http://fake-camera:2020/onvif/service")
        self.assertIn("p&amp;1", exchange["request"])
        self.assertIn("ter:NotAuthorized", exchange["response"])
        self.assertIn("[REDACTED]", exchange["request"])
        self.assertNotIn("cam-user", response.text)
        self.assertNotIn("cam-secret", response.text)
        self.assertNotIn("echoed-user", response.text)
        raw_request = ET.fromstring(upstream.await_args.args[4])
        nonce = raw_request.findtext(f".//{{{WSSE}}}Nonce")
        digest = raw_request.findtext(f".//{{{WSSE}}}Password")
        self.assertNotIn(nonce, response.text)
        self.assertNotIn(digest, response.text)

    async def test_onvif_debug_sends_native_moves_and_displays_camera_response(self):
        account = {"username": "u", "password": "p", "profile": "p&1", "pan": -0.5, "tilt": 0.25}
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            for operation, vector in (("AbsoluteMove", "Position"), ("RelativeMove", "Translation")):
                with self.subTest(operation=operation):
                    response = await self.client.post("/calibration/onvif", json={**account, "operation": operation})
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    self.assertIsNone(result["error"])
                    exchange, = result["exchanges"]
                    self.assertEqual(exchange["status"], 200)
                    self.assertIn(f"{operation}Response", exchange["response"])
                    request = ET.fromstring(exchange["request"])
                    self.assertEqual(request.findtext(f".//{{{PTZ}}}ProfileToken"), "p&1")
                    self.assertEqual(request.find(f".//{{{PTZ}}}{vector}/{{{SCHEMA}}}PanTilt").attrib,
                                     {"x": "-0.5", "y": "0.25"})
        self.assertEqual([operation for operation, _ in self.calls], ["AbsoluteMove", "RelativeMove"])
        relative_space = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace"
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            explicit = await self.client.post("/calibration/onvif", json={
                **account, "operation": "RelativeMove", "space": relative_space,
            })
        self.assertIsNone(explicit.json()["error"])
        translation = self.calls[-1][1].find(f".//{{{PTZ}}}Translation/{{{SCHEMA}}}PanTilt")
        self.assertEqual(translation.get("space"), relative_space)

        self.fail_operation = "AbsoluteMove"
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            rejected = await self.client.post("/calibration/onvif", json={**account, "operation": "AbsoluteMove"})
        self.assertIn("SOAP Fault", rejected.json()["error"])
        self.assertIn("<s:Fault", rejected.json()["exchanges"][0]["response"])

    async def test_onvif_debug_moves_respect_limits_and_validate_coordinates(self):
        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211,
            "ptz_limits": {"pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.8, "tilt_max": 0.8},
        })
        account = {"username": "u", "password": "p", "profile": "p", "pan": 0.9, "tilt": 0.25}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                absolute = await client.post("/calibration/onvif", json={**account, "operation": "AbsoluteMove"})
                relative = await client.post("/calibration/onvif", json={**account, "operation": "RelativeMove"})
                invalid = await client.post("/calibration/onvif", json={**account, "operation": "AbsoluteMove", "pan": True})
        self.assertIsNone(absolute.json()["error"])
        target = self.calls[0][1].find(f".//{{{PTZ}}}Position/{{{SCHEMA}}}PanTilt")
        self.assertEqual(target.attrib, {"x": "0.5", "y": "0.25", "space": proxy.PAN_TILT_POSITION_SPACE})
        self.assertIn("límites PTZ", relative.json()["error"])
        self.assertEqual(relative.json()["exchanges"], [])
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual([operation for operation, _ in self.calls], ["AbsoluteMove"])

    async def test_onvif_debug_lists_and_recalls_camera_presets_within_limits(self):
        async def upstream(client, name, url, method, content, headers):
            operation = proxy.get_soap_operation(content)
            self.calls.append((operation, ET.fromstring(content)))
            presets = ""
            if operation == "GetPresets":
                presets = ('<t:Preset token="p&amp;1"><tt:Name>Entrada</tt:Name>'
                           '<tt:PTZPosition><tt:PanTilt x="0.2" y="0.3"/></tt:PTZPosition></t:Preset>'
                           '<t:Preset token="far"><tt:Name>Exterior</tt:Name>'
                           '<tt:PTZPosition><tt:PanTilt x="0.9" y="0"/></tt:PTZPosition></t:Preset>')
            return httpx.Response(200, content=(
                f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}">'
                f'<s:Body><t:{operation}Response>{presets}</t:{operation}Response></s:Body></s:Envelope>'
            ))

        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "proxy_port": 8211, "ptz_path": "/onvif/ptz_service",
            "ptz_limits": {"pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5},
        })
        account = {"username": "u", "password": "p", "profile": "profile1"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy:8211") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream):
                listed = await client.post("/calibration/onvif", json={**account, "operation": "GetPresets"})
                accepted = await client.post("/calibration/onvif", json={
                    **account, "operation": "GotoPreset", "preset_token": "p&1",
                })
                rejected = await client.post("/calibration/onvif", json={
                    **account, "operation": "GotoPreset", "preset_token": "far",
                })
        self.assertEqual(listed.json()["presets"], [
            {"token": "p&1", "name": "Entrada"}, {"token": "far", "name": "Exterior"},
        ])
        self.assertIsNone(accepted.json()["error"])
        self.assertEqual([item["operation"] for item in accepted.json()["exchanges"]], ["GetPresets", "GotoPreset"])
        self.assertIn("fuera de los límites PTZ", rejected.json()["error"])
        self.assertEqual([operation for operation, _ in self.calls],
                         ["GetPresets", "GetPresets", "GotoPreset", "GetPresets"])
        move = self.calls[2][1]
        self.assertEqual(move.findtext(f".//{{{PTZ}}}PresetToken"), "p&1")
        self.assertEqual(move.findtext(f".//{{{PTZ}}}ProfileToken"), "profile1")

    async def test_status_retries_only_transport_errors_with_fresh_security(self):
        self.status_fail_on_calls = {1, 2}
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.calls), 3)
        nonces = [call[1].find(f".//{{{WSSE}}}Nonce").text for call in self.calls]
        self.assertEqual(len(set(nonces)), 3)

        self.calls.clear()
        self.status_fail_on_calls = {1, 2, 3}
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(len(self.calls), 3)

        self.calls.clear()
        self.status_fail_on_calls.clear()
        self.fail_operation = "GetStatus"
        with patch.object(proxy.httpx, "AsyncClient", self.fake), \
             patch.object(proxy.asyncio, "sleep", return_value=None):
            response = await self.client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(len(self.calls), 1)

    async def test_read_camera_reports_raw_move_status(self):
        self.status_position += ('<tt:MoveStatus><tt:PanTilt>MOVING</tt:PanTilt>'
                                 '<tt:Zoom>UNKNOWN</tt:Zoom></tt:MoveStatus>')
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            response = await self.client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["move_status"], {"pan_tilt": "MOVING", "zoom": "UNKNOWN"})
        self.assertEqual(response.json()["effective_move_status"], {"pan_tilt": "MOVING", "zoom": "IDLE"})

    async def test_missing_position_is_error(self):
        self.status_position = ""
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            response = await self.client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual(response.status_code, 502)
        self.assertIn("posición", response.json()["detail"])

    async def test_save_and_disable_limits_preserves_other_configuration(self):
        contents = ('cameras:\n  test:\n    ip: "fake-camera" # keep comment\n'
                    '  other:\n    ip: "other-camera"\n')
        limits = {"pan_min": -0.5, "pan_max": 0.6, "tilt_min": -0.2, "tilt_max": 0.8}
        config = {"ip": "fake-camera", "proxy_port": 8211}
        app = proxy.create_camera_app("test", config)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cameras.yaml"
            path.write_text(contents, encoding="utf-8")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://proxy:8211") as client:
                with patch.object(proxy, "CONFIG_PATH", str(path)), patch.object(proxy.httpx, "AsyncClient", self.fake):
                    response = await client.post("/calibration/limits", json={
                        "username": "u", "password": "p", "limits": limits,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(config["ptz_limits"], limits)
                    saved = path.read_text(encoding="utf-8")
                    self.assertIn('# keep comment', saved)
                    self.assertEqual(proxy.yaml.safe_load(saved)["cameras"]["other"]["ip"], "other-camera")
                    loaded = await client.get("/calibration/limits")
                    self.assertEqual(loaded.json()["limits"], limits)
                    for bounds in (
                        {"pan_min": 0.2, "pan_max": 0.2, "tilt_min": -0.2, "tilt_max": 0.8},
                        {"pan_min": -0.5, "pan_max": 0.6, "tilt_min": 0.1, "tilt_max": 0.1},
                        {"pan_min": 0.2, "pan_max": 0.2, "tilt_min": 0.1, "tilt_max": 0.1},
                    ):
                        response = await client.post("/calibration/limits", json={
                            "username": "u", "password": "p", "limits": bounds,
                        })
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(config["ptz_limits"], bounds)
                        self.assertEqual(proxy.yaml.safe_load(path.read_text())["cameras"]["test"]["ptz_limits"], bounds)
                    disabled = await client.post("/calibration/limits/disable", json={"username": "u", "password": "p"})
            self.assertEqual(disabled.status_code, 200, disabled.text)
            self.assertNotIn("ptz_limits", config)
            self.assertNotIn("ptz_limits", proxy.yaml.safe_load(path.read_text())["cameras"]["test"])

    async def test_limits_reject_invalid_bounds_and_write_failure(self):
        for limits in ({"pan_min": 0.5, "pan_max": 0, "tilt_min": -1, "tilt_max": 1},
                       {"pan_min": -1, "pan_max": 1, "tilt_min": -1, "tilt_max": True}):
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                response = await self.client.post("/calibration/limits", json={"username": "u", "password": "p", "limits": limits})
            self.assertEqual(response.status_code, 400)
        with patch.object(proxy.httpx, "AsyncClient", self.fake), patch.object(proxy, "save_camera_limits", side_effect=OSError("read-only")):
            response = await self.client.post("/calibration/limits", json={
                "username": "u", "password": "p",
                "limits": {"pan_min": -1, "pan_max": 1, "tilt_min": -1, "tilt_max": 1},
            })
        self.assertEqual(response.status_code, 503)
        self.assertIsNone((await self.client.get("/calibration/limits")).json()["limits"])

    async def test_save_fov_scales_persists_and_activates(self):
        config = {"ip": "fake-camera", "proxy_port": 8211}
        app = proxy.create_camera_app("test", config)
        scales = {"pan_units_per_fov": 0.3, "tilt_units_per_fov": 0.2}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cameras.yaml"
            path.write_text('cameras:\n  test:\n    ip: "fake-camera" # keep\n', encoding="utf-8")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://proxy:8211") as client:
                with patch.object(proxy, "CONFIG_PATH", str(path)), patch.object(proxy.httpx, "AsyncClient", self.fake):
                    loaded = await client.get("/calibration/fov-absolute")
                    self.assertEqual(loaded.status_code, 200)
                    self.assertIsNone(loaded.json()["fov_absolute"])
                    self.assertEqual(self.calls, [])
                    response = await client.post("/calibration/fov-absolute", json={
                        "username": "u", "password": "p", "fov_absolute": scales,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(config["fov_absolute"], scales)
                    saved = path.read_text(encoding="utf-8")
                    self.assertIn("# keep", saved)
                    self.assertEqual(proxy.yaml.safe_load(saved)["cameras"]["test"]["fov_absolute"], scales)
                    scales = {"pan_units_per_fov": -0.3, "tilt_units_per_fov": 0.2}
                    response = await client.post("/calibration/fov-absolute", json={
                        "username": "u", "password": "p", "fov_absolute": scales,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(config["fov_absolute"], scales)
                    saved = path.read_text(encoding="utf-8")
                    self.assertEqual(proxy.yaml.safe_load(saved)["cameras"]["test"]["fov_absolute"], scales)
                    loaded = await client.get("/calibration/fov-absolute")
                    self.assertEqual(loaded.status_code, 200)
                    self.assertEqual(loaded.json()["fov_absolute"], scales)
                    precise = {"pan_units_per_fov": -0.2, "tilt_units_per_fov": 0.1}
                    both = await client.post("/calibration/fov-absolute", json={
                        "username": "u", "password": "p", "fov_absolute": scales,
                        "position_feedback_scale": precise,
                    })
                    self.assertEqual(both.status_code, 200, both.text)
                    self.assertEqual(config["position_feedback_scale"], precise)
                    self.assertEqual(proxy.yaml.safe_load(path.read_text())["cameras"]["test"]["position_feedback_scale"], precise)
                    cleared = await client.post("/calibration/fov-absolute", json={
                        "username": "u", "password": "p", "fov_absolute": scales,
                    })
                    self.assertEqual(cleared.status_code, 200, cleared.text)
                    self.assertNotIn("position_feedback_scale", config)
                    invalid = await client.post("/calibration/fov-absolute", json={
                        "username": "u", "password": "p",
                        "fov_absolute": {"pan_units_per_fov": 0, "tilt_units_per_fov": 1},
                    })
                    self.assertEqual(invalid.status_code, 400)
                    with patch.object(proxy, "save_camera_setting", side_effect=OSError("read-only")):
                        failed = await client.post("/calibration/fov-absolute", json={
                            "username": "u", "password": "p",
                            "fov_absolute": {
                                "pan_units_per_fov": 0.4, "tilt_units_per_fov": 0.5,
                            },
                        })
                    self.assertEqual(failed.status_code, 503)
                    self.assertEqual(config["fov_absolute"], scales)

    async def test_fov_with_limits_requires_scales(self):
        app = proxy.create_camera_app("test", {
            "ip": "fake-camera", "snapshot_url": "http://frigate/api/test/latest.jpg",
            "ptz_limits": {"pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5},
        })
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                response = await client.post("/calibration/move", json={
                    "username": "u", "password": "p", "x": -0.1, "y": -0.5,
                })
        self.assertEqual(response.status_code, 409)
        self.assertIn("medición rápida", response.json()["detail"])
        self.assertEqual([call[0] for call in self.calls], ["snapshot"])

    async def test_limited_camera_keeps_reported_move_status(self):
        self.status_position += '<tt:MoveStatus><tt:PanTilt>MOVING</tt:PanTilt></tt:MoveStatus>'
        app = proxy.create_camera_app("test", {"ip": "fake-camera", "proxy_port": 8211, "ptz_limits": {
            "pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5,
        }})
        body = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>'
                '<t:GetStatus><t:ProfileToken>p</t:ProfileToken></t:GetStatus>'
                '</s:Body></s:Envelope>')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                response = await client.post("/onvif/service", content=body)
        self.assertEqual(response.status_code, 200)
        status = ET.fromstring(response.content).find(f".//{{{SCHEMA}}}MoveStatus/{{{SCHEMA}}}PanTilt")
        self.assertEqual(status.text, "MOVING")

    async def test_unknown_move_status_is_estimated_with_limits_enabled(self):
        config = {"ip": "fake-camera", "proxy_port": 8211, "ptz_limits": {
            "pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.5, "tilt_max": 0.5,
        }}
        lock = asyncio.Lock()
        app = proxy.create_camera_app("test", config, camera_locks={"test": lock})
        profile = "<t:ProfileToken>profile_1</t:ProfileToken>"
        envelope = f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}"><s:Body>{{}}</s:Body></s:Envelope>'
        status_request = envelope.format(f"<t:GetStatus>{profile}</t:GetStatus>")
        stop_request = envelope.format(f"<t:Stop>{profile}<t:PanTilt>true</t:PanTilt></t:Stop>")
        native_unknown = '<tt:MoveStatus><tt:PanTilt>UNKNOWN</tt:PanTilt></tt:MoveStatus>'
        self.status_position += native_unknown
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            async def status():
                response = await client.post("/onvif/service", content=status_request)
                self.assertEqual(response.status_code, 200, response.text)
                return ET.fromstring(response.content)

            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                initial = await status()
                async with lock:
                    busy = await status()
                self.status_position = '<tt:Position><tt:PanTilt x="0.3" y="1"/></tt:Position>' + native_unknown
                changed = await status()
                self.assertEqual(proxy.parse_position(changed), (0.3, 1))
                stopped = await client.post("/onvif/service", content=stop_request)
                self.assertEqual(stopped.status_code, 200)
                resting = await status()
                calibration = await client.post("/calibration/status", json={"username": "u", "password": "p"})
        self.assertEqual([proxy.parse_camera_move_status(root)["pan_tilt"] for root in
                          (initial, busy, changed, resting)], ["IDLE", "MOVING", "MOVING", "IDLE"])
        self.assertEqual(calibration.json()["move_status"], {"pan_tilt": "UNKNOWN", "zoom": None})
        self.assertEqual(calibration.json()["effective_move_status"], {"pan_tilt": "IDLE", "zoom": "IDLE"})

    async def test_absolute_move_outside_limits_is_clamped(self):
        app = proxy.create_camera_app("test", {"ip": "camera", "ptz_limits": {
            "pan_min": -0.5, "pan_max": 0.5, "tilt_min": -0.2, "tilt_max": 0.2,
        }})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                response = await client.post("/calibration/absolute", json={
                    "username": "u", "password": "p", "pan": 0.6, "tilt": 0,
                })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["limited_axes"], ["pan"])
        target = self.calls[0][1].find(f".//{{{PTZ}}}Position/{{{SCHEMA}}}PanTilt")
        self.assertEqual(target.attrib, {"x": "0.5", "y": "0"})

    async def test_move_absolute_sends_position(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            response = await self.client.post("/calibration/absolute", json={
                "username": "u", "password": "p", "profile": "p", "pan": -1, "tilt": 0.25,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("podría seguir moviéndose", response.json()["message"])
        self.assertEqual(self.calls[0][0], "AbsoluteMove")
        target = self.calls[0][1].find(f".//{{{PTZ}}}Position/{{{SCHEMA}}}PanTilt")
        self.assertEqual(target.attrib, {"x": "-1", "y": "0.25"})

    async def test_saved_limit_presets_send_coordinates_from_camera_yaml(self):
        bounds = {"pan_min": -0.05, "pan_max": 0.21, "tilt_min": -0.35, "tilt_max": 0.4}
        corners = {"bottom_left": {"pan": 0.21, "tilt": -0.35}, "top_right": {"pan": -0.05, "tilt": 0.4}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cameras.yaml"
            path.write_text(proxy.yaml.safe_dump({"cameras": {"test": {
                "ip": "fake-camera", "proxy_port": 8211, "ptz_limits": bounds,
                "fov_absolute": {"pan_units_per_fov": -0.7, "tilt_units_per_fov": 2.9},
            }}}))
            with patch.object(proxy, "CONFIG_PATH", str(path)):
                app = proxy.create_camera_app("test", proxy.load_config()["test"])

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            saved = await client.get("/calibration/limits")
            self.assertEqual(saved.json()["limits"], bounds)
            self.assertEqual(saved.json()["presets"], corners)
            with patch.object(proxy.httpx, "AsyncClient", self.fake):
                for preset, point in corners.items():
                    response = await client.post("/calibration/absolute", json={
                        "username": "u", "password": "p", "profile": "p&1", "limit_preset": preset,
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    self.assertEqual((result["pan"], result["tilt"]), (point["pan"], point["tilt"]))
                    self.assertEqual(result["limited_axes"], [])
        self.assertEqual([operation for operation, _ in self.calls], ["AbsoluteMove", "AbsoluteMove"])
        for (_, root), point in zip(self.calls, corners.values()):
            target = root.find(f".//{{{PTZ}}}Position/{{{SCHEMA}}}PanTilt")
            self.assertEqual(target.attrib, {"x": str(point["pan"]), "y": str(point["tilt"])})
            self.assertEqual(root.find(f".//{{{PTZ}}}ProfileToken").text, "p&1")

    def test_limit_corner_presets_invert_tilt_independently_of_pan(self):
        limits = {"pan_min": -0.5, "pan_max": 0.2, "tilt_min": -0.3, "tilt_max": 0.4}
        config = {"fov_absolute": {"pan_units_per_fov": 1, "tilt_units_per_fov": -1}}
        self.assertEqual(proxy.limit_corner_presets(limits, config), {
            "bottom_left": {"pan": -0.5, "tilt": 0.4}, "top_right": {"pan": 0.2, "tilt": -0.3},
        })

    async def test_limit_preset_requires_saved_limits_and_known_name(self):
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            for preset, expected_status in (("min", 409), ("unknown", 400)):
                response = await self.client.post("/calibration/absolute", json={
                    "username": "u", "password": "p", "limit_preset": preset,
                })
                self.assertEqual(response.status_code, expected_status)
        self.assertEqual(self.calls, [])

    async def test_absolute_fault_and_invalid_coordinates(self):
        self.fail_operation = "AbsoluteMove"
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            failed = await self.client.post("/calibration/absolute", json={
                "username": "u", "password": "p", "pan": 0.5, "tilt": -1,
            })
            invalid = await self.client.post("/calibration/absolute", json={
                "username": "u", "password": "p", "pan": 1.1, "tilt": 0,
            })
        self.assertEqual(failed.status_code, 502)
        self.assertIn("SOAP Fault", failed.json()["detail"])
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(len(self.calls), 1)

    async def test_yaml_editor_validates_saves_and_applies_configured_tilt_range(self):
        original = """# Keep this comment
cameras:
  active:
    ip: fake-camera
    proxy_port: 8211
    ptz_limits: {pan_min: -0.5, pan_max: 0.5, tilt_min: -1, tilt_max: -1}
    fov_absolute: {pan_units_per_fov: 1.0, tilt_units_per_fov: 1.0}
  other:
    ip: other-camera
    proxy_port: 8210
"""
        edited = original.replace("tilt_min: -1, tilt_max: -1", "tilt_min: -0.4, tilt_max: 0.6")
        cameras = proxy.yaml.safe_load(original)["cameras"]
        locks = {name: asyncio.Lock() for name in cameras}
        app = proxy.create_camera_app("active", cameras["active"], running_cameras=cameras, camera_locks=locks)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy:8211") as client:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "cameras.yaml"
                path.write_text(original, encoding="utf-8")
                with patch.object(proxy, "CONFIG_PATH", str(path)):
                    loaded = (await client.get("/calibration/config")).json()
                    self.assertEqual(loaded["yaml"], original)
                    checked = await client.post("/calibration/config/validate", json={"yaml": edited})
                    self.assertEqual(checked.status_code, 200, checked.text)
                    invalid = await client.put("/calibration/config", json={
                        "yaml": edited.replace("tilt_max: 0.6", "tilt_max: -0.8"), "revision": loaded["revision"],
                    })
                    self.assertEqual(invalid.status_code, 400, invalid.text)
                    self.assertEqual(path.read_text(encoding="utf-8"), original)
                    async with locks["other"]:
                        busy = await client.put("/calibration/config", json={"yaml": edited, "revision": loaded["revision"]})
                    self.assertEqual(busy.status_code, 409)
                    saved = await client.put("/calibration/config", json={"yaml": edited, "revision": loaded["revision"]})
                    self.assertEqual(saved.status_code, 200, saved.text)
                    self.assertFalse(saved.json()["restart_required"])
                    self.assertEqual(path.read_text(encoding="utf-8"), edited)
                    stale = await client.put("/calibration/config", json={"yaml": original, "revision": loaded["revision"]})
                    self.assertEqual(stale.status_code, 409)
                    limits = (await client.get("/calibration/limits")).json()["limits"]
                    self.assertEqual((limits["tilt_min"], limits["tilt_max"]), (-0.4, 0.6))
                    with patch.object(proxy.httpx, "AsyncClient", self.fake):
                        move = await client.post("/calibration/absolute", json={
                            "username": "u", "password": "p", "pan": 0, "tilt": 0.9,
                        })
                    self.assertEqual(move.status_code, 200, move.text)
                    self.assertEqual(move.json()["tilt"], 0.6)
                    self.status_position = '<tt:Position><tt:PanTilt x="0" y="0"/></tt:Position>'
                    manual = (f'<s:Envelope xmlns:s="{SOAP}" xmlns:t="{PTZ}" xmlns:tt="{SCHEMA}"><s:Body>'
                              '<t:ContinuousMove><t:ProfileToken>p</t:ProfileToken><t:Velocity>'
                              '<tt:PanTilt x="0" y="1"/></t:Velocity><t:Timeout>PT0.1S</t:Timeout>'
                              '</t:ContinuousMove></s:Body></s:Envelope>')
                    with patch.object(proxy.httpx, "AsyncClient", self.fake):
                        moved = await client.post("/onvif/service", content=manual)
                    self.assertEqual(moved.status_code, 200, moved.text)
                    self.assertEqual([operation for operation, _ in self.calls[-3:]],
                                     ["GetStatus", "ContinuousMove", "Stop"])

    async def test_page_and_snapshot(self):
        page = await self.client.get("/calibration")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Calibración PTZ", page.text)
        self.assertIn("Medición rápida de escalas FOV", page.text)
        self.assertIn('id="saved-fov-scales"', page.text)
        self.assertIn("Probar BottomLeft", page.text)
        self.assertIn("Probar TopRight", page.text)
        self.assertIn("Editar cameras.yaml", page.text)
        self.assertIn('role="tab"', page.text)
        self.assertIn('<select id="profile"', page.text)
        self.assertIn('id="onvif-tab"', page.text)
        self.assertIn('id="frigate-mode"', page.text)
        self.assertNotIn('id="before"', page.text)
        self.assertNotIn('id="after"', page.text)
        self.assertNotIn("calibración óptica", page.text.lower())
        self.assertNotIn("/calibration/optical", {route.path for route in self.app.routes})
        with patch.object(proxy.httpx, "AsyncClient", self.fake):
            image = await self.client.get("/calibration/snapshot")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.content, b"before")

    async def test_favicon_is_not_forwarded_to_camera(self):
        response = await self.client.get("/favicon.ico")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.calls, [])

    async def test_video_configuration_selects_mse_and_validates_url(self):
        url = "wss://frigate.example/live/mse/api/ws?src=nomi"
        for configured, expected_status, expected_url in (
            (None, 200, None), (url, 200, url),
            ("https://frigate.example/live", 503, None),
            ("wss://user:password@frigate.example/live", 503, None),
        ):
            app = proxy.create_camera_app("test", {"ip": "camera", "go2rtc_mse_url": configured})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://proxy:8211") as client:
                response = await client.get("/calibration/video")
                self.assertEqual(response.status_code, expected_status)
                if expected_status == 200:
                    self.assertEqual(response.json(), {"mse_url": expected_url})
                rejected = await client.get("/calibration/video", headers={"Origin": "http://other.example"})
                self.assertEqual(rejected.status_code, 403)

    async def test_webrtc_signaling_uses_configured_stream(self):
        app = proxy.create_camera_app("test", {
            "ip": "camera", "go2rtc_url": "http://frigate:1984", "go2rtc_stream": "c210",
            "go2rtc_webrtc_host": "192.168.1.10", "go2rtc_webrtc_port": 8555,
        })
        response = httpx.Response(200, json={"type": "answer", "sdp": "answer-sdp", "extra": "ignored"},
                                  request=httpx.Request("POST", "http://frigate:1984/api/webrtc"))
        upstream = AsyncMock()
        upstream.__aenter__.return_value = upstream
        upstream.post.return_value = response
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", return_value=upstream):
                result = await client.post("/calibration/webrtc", json={"type": "offer", "sdp": "offer-sdp"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {
            "type": "answer", "sdp": "answer-sdp",
            "candidate": "candidate:lan 1 udp 2130706431 192.168.1.10 8555 typ host",
        })
        upstream.post.assert_awaited_once_with(
            "http://frigate:1984/api/webrtc", params={"src": "c210"},
            json={"type": "offer", "sdp": "offer-sdp"},
        )

    async def test_webrtc_resolves_hostname_to_numeric_ice_candidate(self):
        app = proxy.create_camera_app("test", {
            "ip": "camera", "go2rtc_url": "http://frigate:1984", "go2rtc_stream": "c210",
            "go2rtc_webrtc_host": "frigate.local",
        })
        response = httpx.Response(200, json={"type": "answer", "sdp": "answer-sdp"},
                                  request=httpx.Request("POST", "http://frigate:1984/api/webrtc"))
        upstream = AsyncMock()
        upstream.__aenter__.return_value = upstream
        upstream.post.return_value = response
        addresses = [
            (socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("fd00::253", 8555, 0, 0)),
            (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("10.0.0.253", 8555)),
        ]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", return_value=upstream), \
                 patch.object(socket, "getaddrinfo", return_value=addresses) as resolve:
                result = await client.post("/calibration/webrtc", json={"type": "offer", "sdp": "offer-sdp"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["candidate"], "candidate:lan 1 udp 2130706431 10.0.0.253 8555 typ host")
        self.assertEqual(resolve.call_args.args[:2], ("frigate.local", 8555))
        upstream.post.assert_awaited_once()

    async def test_webrtc_rejects_bad_requests_and_configuration(self):
        for data in ({"type": "answer", "sdp": "x"}, {"type": "offer", "sdp": ""},
                     {"type": "offer", "sdp": "x" * 65537}):
            response = await self.client.post("/calibration/webrtc", json=data)
            self.assertEqual(response.status_code, 400)
        response = await self.client.post("/calibration/webrtc", json={"type": "offer", "sdp": "x"})
        self.assertEqual(response.status_code, 503)
        response = await self.client.post("/calibration/webrtc", json={"type": "offer", "sdp": "x"},
                                          headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status_code, 403)
        for host, port in (("unresolvable.example", 8555), ("192.168.1.10", 0), ("192.168.1.10", True)):
            app = proxy.create_camera_app("test", {
                "ip": "camera", "go2rtc_url": "http://frigate:1984", "go2rtc_stream": "c210",
                "go2rtc_webrtc_host": host, "go2rtc_webrtc_port": port,
            })
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://proxy:8211") as client:
                with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("unresolvable")):
                    response = await client.post("/calibration/webrtc", json={"type": "offer", "sdp": "x"})
            self.assertEqual(response.status_code, 503)

    async def test_webrtc_upstream_error_is_reported(self):
        app = proxy.create_camera_app("test", {
            "ip": "camera", "go2rtc_url": "http://frigate:1984", "go2rtc_stream": "c210",
        })
        upstream = AsyncMock()
        upstream.__aenter__.return_value = upstream
        upstream.post.return_value = httpx.Response(
            404, text="stream not found", request=httpx.Request("POST", "http://frigate:1984/api/webrtc"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://proxy:8211") as client:
            with patch.object(proxy.httpx, "AsyncClient", return_value=upstream):
                response = await client.post("/calibration/webrtc", json={"type": "offer", "sdp": "x"})
        self.assertEqual(response.status_code, 502)
        self.assertIn("go2rtc", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
