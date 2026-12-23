"""Check that every configured camera proxy is serving HTTP locally."""

import asyncio
import sys

import httpx

from app.onvif_fov_proxy import load_config


async def check_proxy(client, name, cfg):
    try:
        response = await client.get(f"http://127.0.0.1:{cfg['proxy_port']}/health")
        response.raise_for_status()
        data = response.json()
        if data != {"status": "ok", "camera": name}:
            raise ValueError("unexpected health response")
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        print(f"{name}: proxy health check failed: {exc}", file=sys.stderr)
        return False
    return True


async def main():
    cameras = load_config()
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
        results = await asyncio.gather(*(check_proxy(client, name, cfg) for name, cfg in cameras.items()))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
