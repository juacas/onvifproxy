import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import onvif_fov_proxy as proxy


def soap(operation):
    return (f'<s:Envelope xmlns:s="{proxy.SOAP_NS}" xmlns:t="{proxy.PTZ_NS}">'
            f'<s:Body><t:{operation}/></s:Body></s:Envelope>').encode()


class UpstreamRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_sources_dns_failure_is_retried(self):
        response = httpx.Response(200, content=soap("GetVideoSourcesResponse"))
        client = AsyncMock()
        client.request.side_effect = [httpx.ConnectError("DNS unavailable"), response]
        request = (f'<s:Envelope xmlns:s="{proxy.SOAP_NS}" '
                   'xmlns:trt="http://www.onvif.org/ver10/media/wsdl">'
                   '<s:Body><trt:GetVideoSources/></s:Body></s:Envelope>').encode()
        with patch.object(proxy.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = await proxy.request_upstream_with_retry(
                client, "camera", "http://camera/onvif/media_service", "POST", request, {})
        self.assertIs(result, response)
        self.assertEqual(client.request.await_count, 2)
        sleep.assert_awaited_once_with(0.2)

    async def test_initialization_connection_error_is_retried(self):
        response = httpx.Response(200, content=soap("GetConfigurationOptionsResponse"))
        client = AsyncMock()
        client.request.side_effect = [httpx.ConnectError("DNS unavailable"), response]
        with patch.object(proxy.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = await proxy.request_upstream_with_retry(client, "camera", "http://camera/ptz", "POST",
                                                  soap("GetConfigurationOptions"), {})
        self.assertIs(result, response)
        self.assertEqual(client.request.await_count, 2)
        sleep.assert_awaited_once_with(0.2)

    async def test_move_is_not_retried(self):
        client = AsyncMock()
        client.request.side_effect = httpx.ConnectError("unavailable")
        with self.assertRaises(httpx.ConnectError):
            await proxy.request_upstream_with_retry(client, "camera", "http://camera/ptz", "POST",
                                         soap("ContinuousMove"), {})
        self.assertEqual(client.request.await_count, 1)

    async def test_retry_is_bounded(self):
        client = AsyncMock()
        client.request.side_effect = httpx.ConnectError("unavailable")
        with patch.object(proxy.asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(httpx.ConnectError):
                await proxy.request_upstream_with_retry(client, "camera", "http://camera/ptz", "POST",
                                             soap("GetProfiles"), {})
        self.assertEqual(client.request.await_count, 2)
