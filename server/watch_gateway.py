"""Read-only gateway for the existing LiveTalking preview stream."""
import os

from aiohttp import ClientSession, ClientTimeout, web


HTML = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>小雅 · 直播预览</title>
<style>
body{margin:0;background:#16181c;color:#fff;text-align:center;font:16px system-ui,sans-serif}
main{padding:12px}h1{font-size:18px;margin:0 0 8px}video{display:block;margin:auto;max-width:100%;max-height:calc(100dvh - 110px);width:auto;height:auto;background:#000}button{margin:10px;padding:6px 16px;color:#16181c;background:#fff;border-radius:6px;border:0;cursor:pointer}p{margin:4px}
</style>
<main><h1>小雅 · 直播预览</h1><video id="video" playsinline muted controls></video>
<button id="sound" type="button">开启声音</button><p id="status" role="status"></p></main>
<script src="https://cdn.jsdelivr.net/npm/flv.js@1.6.2/dist/flv.min.js"></script>
<script>
const v=document.getElementById('video'), b=document.getElementById('sound'), s=document.getElementById('status');
b.onclick=()=>{v.muted=false; v.play().then(()=>{b.hidden=true; s.textContent='';}).catch(()=>{s.textContent='请点击播放器中的播放按钮。';});};
if(window.flvjs && flvjs.isSupported()){
 const player=flvjs.createPlayer({type:'flv',isLive:true,hasAudio:true,hasVideo:true,url:'/flv/live/stream'}, {enableStashBuffer:false,lazyLoad:false});
 player.attachMediaElement(v); player.load();
 player.on(flvjs.Events.ERROR,()=>{s.textContent='直播流暂时不可用，请刷新重试。';});
 v.play().catch(()=>{s.textContent='请点击播放或开启声音。';});
}else{s.textContent='播放器未加载或浏览器不支持，请使用最新版 Chrome 或 Edge。';}
</script></html>'''


async def player(_request):
    return web.Response(text=HTML, content_type='text/html', headers={'Cache-Control': 'no-store'})


async def stream(request):
    async with request.app['stream_client'].get('http://127.0.0.1:8186/flv/live/stream') as upstream:
        if upstream.status != 200:
            raise web.HTTPServiceUnavailable(text='Preview stream not ready')
        response = web.StreamResponse(headers={
            'Content-Type': 'video/x-flv', 'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no',
        })
        await response.prepare(request)
        try:
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
        except (ConnectionResetError, BrokenPipeError):
            pass
        return response


async def client_context(app):
    async with ClientSession(timeout=ClientTimeout(total=None, connect=8, sock_read=15)) as client:
        app['stream_client'] = client
        yield


if __name__ == '__main__':
    app = web.Application()
    app.cleanup_ctx.append(client_context)
    app.router.add_get('/', player)
    app.router.add_get('/flv/live/stream', stream, allow_head=False)
    web.run_app(app, host=os.environ['LIVE_WATCH_BIND'], port=8186, access_log=None)
