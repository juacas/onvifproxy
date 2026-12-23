import asyncio
import unittest

import httpx

from app.healthcheck import check_proxy
from app.onvif_fov_proxy import check_camera_connectivity, create_camera_app


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_endpoint_and_expected_camera(self):
        app = create_camera_app("c210", {"ip": "camera", "proxy_port": 8210})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            self.assertTrue(await check_proxy(client, "c210", {"proxy_port": 8210}))
            self.assertFalse(await check_proxy(client, "other", {"proxy_port": 8210}))

    async def test_camera_tcp_connectivity(self):
        async def close_connection(reader, writer):
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(close_connection, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            self.assertTrue(await check_camera_connectivity("test", {"ip": "127.0.0.1", "onvif_port": port}))
        finally:
            server.close()
            await server.wait_closed()
        self.assertFalse(await check_camera_connectivity("test", {"ip": "127.0.0.1", "onvif_port": port}))

    async def test_unavailable_proxy_fails(self):
        async def unavailable(request):
            raise httpx.ConnectError("unavailable", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
            self.assertFalse(await check_proxy(client, "c210", {"proxy_port": 8210}))
