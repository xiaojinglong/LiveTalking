"""Transparent gateway exposing the full local test console on the Pod address.

The console is intentionally reachable without a browser login dialog: the WorkBuddy
preview panel cannot answer an HTTP Basic prompt. Access is limited to this test Pod.
"""
import asyncio
import os

from aiohttp import ClientSession, ClientTimeout, web

UPSTREAM = 'http://127.0.0.1:8186'


async def proxy(request):
    streaming = request.path.startswith('/flv/') or request.path == '/speak-events'
    timeout = ClientTimeout(total=None, connect=8, sock_read=None if streaming else 30)
    headers = {}
    content_type = request.headers.get('Content-Type')
    if content_type:
        headers['Content-Type'] = content_type
    body = await request.read() if request.method in ('POST', 'PUT', 'PATCH') else None
    try:
        upstream = await request.app['client'].request(
            request.method, UPSTREAM + request.path_qs, data=body,
            headers=headers, timeout=timeout)
    except Exception:
        raise web.HTTPServiceUnavailable(text='Test console is not ready yet')

    response = web.StreamResponse(status=upstream.status, headers={
        'Content-Type': upstream.headers.get('Content-Type', 'application/octet-stream'),
        'Cache-Control': 'no-store',
        'X-Accel-Buffering': 'no',
        'X-Content-Type-Options': 'nosniff',
    })
    await response.prepare(request)
    try:
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
        pass
    return response


async def client_context(app):
    async with ClientSession() as client:
        app['client'] = client
        yield


if __name__ == '__main__':
    app = web.Application()
    app.cleanup_ctx.append(client_context)
    app.router.add_route('*', '/{path:.*}', proxy)
    web.run_app(app, host=os.environ['LIVE_WATCH_BIND'], port=8186, access_log=None)
