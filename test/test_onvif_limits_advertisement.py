import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import httpx

from app import onvif_fov_proxy as proxy


S, T, M, TT = proxy.SOAP_NS, proxy.PTZ_NS, proxy.MEDIA_NS, proxy.SCHEMA_NS
LIMITS = {"pan_min": -0.4, "pan_max": 0.6, "tilt_min": -0.8, "tilt_max": 0.2}


def envelope(body):
    return (f'<s:Envelope xmlns:s="{S}" xmlns:t="{T}" xmlns:m="{M}" xmlns:tt="{TT}">'
            f'<s:Body>{body}</s:Body></s:Envelope>')


def configuration(tag="t:PTZConfiguration", existing=""):
    return (f'<{tag} token="ptz"><tt:Name>PTZ</tt:Name><tt:UseCount>1</tt:UseCount>'
            f'<tt:NodeToken>node</tt:NodeToken>{existing}<tt:ZoomLimits><tt:Range/></tt:ZoomLimits>'
            f'<tt:Extension/></{tag}>')


class LimitsAdvertisementTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, operation, body, cfg=None, status=200):
        async def upstream(client, name, url, method, content, headers):
            return httpx.Response(status, content=envelope(body), request=httpx.Request(method, url))

        app = proxy.create_camera_app("camera", {"ip": "camera", "proxy_port": 8210, **(cfg or {})})
        ns = M if operation in ("GetProfile", "GetProfiles") else T
        request_body = (f'<s:Envelope xmlns:s="{S}" xmlns:q="{ns}"><s:Body>'
                        f'<q:{operation}/></s:Body></s:Envelope>')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream):
                return await client.post("/onvif/service", content=request_body)

    def assert_limits(self, config, limits=LIMITS):
        value = config.find(f'{{{TT}}}PanTiltLimits/{{{TT}}}Range')
        self.assertIsNotNone(value)
        self.assertEqual(value.findtext(f'{{{TT}}}URI'), proxy.PAN_TILT_POSITION_SPACE)
        for axis, low, high in (("XRange", "pan_min", "pan_max"), ("YRange", "tilt_min", "tilt_max")):
            self.assertEqual(float(value.findtext(f'{{{TT}}}{axis}/{{{TT}}}Min')), limits[low])
            self.assertEqual(float(value.findtext(f'{{{TT}}}{axis}/{{{TT}}}Max')), limits[high])
        names = [e.tag.rsplit('}', 1)[-1] for e in config]
        self.assertLess(names.index("PanTiltLimits"), names.index("ZoomLimits"))
        self.assertLess(names.index("ZoomLimits"), names.index("Extension"))

    async def test_configuration_responses_replace_old_limits(self):
        old = '<tt:PanTiltLimits><tt:Range><tt:URI>old</tt:URI></tt:Range></tt:PanTiltLimits>'
        for operation in ("GetConfiguration", "GetConfigurations", "GetCompatibleConfigurations"):
            with self.subTest(operation=operation):
                body = f'<t:{operation}Response>{configuration(existing=old)}</t:{operation}Response>'
                response = await self.request(operation, body, {"ptz_limits": LIMITS})
                self.assertEqual(response.status_code, 200)
                root = ET.fromstring(response.content)
                config = root.find(f'.//{{{T}}}PTZConfiguration')
                self.assertEqual(len(config.findall(f'{{{TT}}}PanTiltLimits')), 1)
                self.assert_limits(config)

    async def test_profiles_only_include_limits_for_existing_ptz_configurations(self):
        for operation, name in (("GetProfile", "Profile"), ("GetProfiles", "Profiles")):
            with self.subTest(operation=operation):
                body = (f'<m:{operation}Response><m:{name} token="p">'
                        f'{configuration("tt:PTZConfiguration")}</m:{name}>'
                        f'<m:{name} token="no-ptz"/></m:{operation}Response>')
                response = await self.request(operation, body, {"ptz_limits": LIMITS})
                root = ET.fromstring(response.content)
                profiles = root.findall(f'.//{{{M}}}{name}')
                self.assert_limits(profiles[0].find(f'{{{TT}}}PTZConfiguration'))
                self.assertEqual(len(profiles[1]), 0)

    async def test_unconfigured_and_fault_responses_are_not_rewritten(self):
        body = f'<t:GetConfigurationResponse>{configuration()}</t:GetConfigurationResponse>'
        response = await self.request("GetConfiguration", body)
        self.assertIsNone(ET.fromstring(response.content).find(f'.//{{{TT}}}PanTiltLimits'))
        fault = await self.request("GetConfiguration", '<s:Fault><s:Reason/></s:Fault>', {"ptz_limits": LIMITS})
        self.assertEqual(proxy.get_soap_operation(fault.content), "Fault")
        self.assertIsNone(ET.fromstring(fault.content).find(f'.//{{{TT}}}PanTiltLimits'))

    async def test_current_configuration_is_read_for_each_response(self):
        cfg = {"ip": "camera", "proxy_port": 8210, "ptz_limits": dict(LIMITS)}
        async def upstream(client, name, url, method, content, headers):
            body = f'<t:GetConfigurationResponse>{configuration()}</t:GetConfigurationResponse>'
            return httpx.Response(200, content=envelope(body), request=httpx.Request(method, url))

        app = proxy.create_camera_app("camera", cfg)
        request = envelope('<t:GetConfiguration/>')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            with patch.object(proxy, "request_upstream", side_effect=upstream):
                first = await client.post("/onvif/service", content=request)
                cfg["ptz_limits"] = dict(LIMITS, pan_min=-0.1)
                second = await client.post("/onvif/service", content=request)
                del cfg["ptz_limits"]
                third = await client.post("/onvif/service", content=request)
        self.assert_limits(ET.fromstring(first.content).find(f'.//{{{T}}}PTZConfiguration'))
        self.assert_limits(ET.fromstring(second.content).find(f'.//{{{T}}}PTZConfiguration'), dict(LIMITS, pan_min=-0.1))
        self.assertIsNone(ET.fromstring(third.content).find(f'.//{{{TT}}}PanTiltLimits'))
