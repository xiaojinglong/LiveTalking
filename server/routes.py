###############################################################################
#  服务器路由 — 统一异常处理的 API 路由
###############################################################################

import json
import asyncio
import os
import re
import threading
from aiohttp import web

from utils.logger import logger


# ─── 路由工具函数 ──────────────────────────────────────────────────────────

def json_ok(data=None):
    """返回成功 JSON 响应"""
    body = {"code": 0, "msg": "ok"}
    if data is not None:
        body["data"] = data
    return web.Response(
        content_type="application/json",
        text=json.dumps(body),
    )


def json_error(msg: str, code: int = -1):
    """返回错误 JSON 响应"""
    return web.Response(
        content_type="application/json",
        text=json.dumps({"code": code, "msg": str(msg)}),
    )


from server.session_manager import session_manager
from server.avatar_routes import setup_avatar_routes

def get_session(request, sessionid: str):
    """从 app 中获取 session 实例"""
    return session_manager.get_session(sessionid)


# 音频上传解码/重采样是 CPU 密集操作，放到默认线程池执行，避免阻塞事件循环
# （WebRTC 信令与所有会话共用该 loop）；同一会话串行、跨会话并行
_humanaudio_lock_guard = threading.Lock()


def _get_humanaudio_lock(avatar_session):
    """同一会话的上传需要串行（分块入队不能交错），不同会话之间可以并行"""
    lock = getattr(avatar_session, '_humanaudio_lock', None)
    if lock is None:
        with _humanaudio_lock_guard:
            lock = getattr(avatar_session, '_humanaudio_lock', None)
            if lock is None:
                lock = threading.Lock()
                avatar_session._humanaudio_lock = lock
    return lock


def _put_audio_file_serialized(avatar_session, filebytes, datainfo):
    with _get_humanaudio_lock(avatar_session):
        avatar_session.put_audio_file(filebytes, datainfo)


# ─── 路由处理函数 ──────────────────────────────────────────────────────────

async def human(request):
    """文本输入（echo/chat 模式），支持 voice/emotion 参数"""
    try:
        params: dict = await request.json()

        sessionid: str = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")

        request_id = params.get('request_id')
        if request_id is not None and (not isinstance(request_id, str) or not 0 < len(request_id) <= 80):
            return json_error('invalid request_id')

        if params.get('type') == 'product_action':
            action = params.get('product_action')
            if not request_id or action not in ('lift', 'lower') or params.get('interrupt'):
                return json_error('invalid product action request')
            if not getattr(avatar_session, 'product_bounds', None):
                return json_error('no verified product action configured')
            avatar_session.asr.put_silent_marker({'product_action': action, 'request_id': request_id})
            return json_ok()

        if params.get('interrupt'):
            avatar_session.flush_talk()

        datainfo = {'request_id': request_id} if request_id else {}
        if params.get('tts'):  # tts 参数透传（voice, emotion 等）
            datainfo['tts'] = params.get('tts')

        if params['type'] == 'echo':
            avatar_session.put_msg_txt(params['text'], datainfo)
        elif params['type'] == 'chat':
            llm_response = request.app.get("llm_response")
            if llm_response:
                asyncio.get_event_loop().run_in_executor(
                    None, llm_response, params['text'], avatar_session, datainfo
                )

        return json_ok()
    except Exception as e:
        logger.exception('human route exception:')
        return json_error(str(e))


async def interrupt_talk(request):
    """打断当前说话"""
    try:
        params = await request.json()
        sessionid = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        avatar_session.flush_talk()
        return json_ok()
    except Exception as e:
        logger.exception('interrupt_talk exception:')
        return json_error(str(e))


async def humanaudio(request):
    """上传音频文件"""
    try:
        form = await request.post()
        sessionid = str(form.get('sessionid', ''))
        fileobj = form["file"]
        filebytes = fileobj.file.read()

        datainfo = {}

        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        # 解码/重采样耗时与音频时长相关，放到默认线程池执行，避免阻塞事件循环；
        # 同一会话串行、跨会话并行
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _put_audio_file_serialized, avatar_session, filebytes, datainfo)
        return json_ok()
    except Exception as e:
        logger.exception('humanaudio exception:')
        return json_error(str(e))


async def set_audiotype(request):
    """设置自定义状态（动作编排）"""
    try:
        params = await request.json()
        sessionid = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        avatar_session.set_custom_state(params['audiotype'])
        return json_ok()
    except Exception as e:
        logger.exception('set_audiotype exception:')
        return json_error(str(e))


async def record(request):
    """录制控制"""
    try:
        params = await request.json()
        sessionid = params.get('sessionid', '')
        avatar_session = get_session(request, sessionid)
        if avatar_session is None:
            return json_error("session not found")
        if params['type'] == 'start_record':
            avatar_session.start_recording()
        elif params['type'] == 'end_record':
            avatar_session.stop_recording()
        return json_ok()
    except Exception as e:
        logger.exception('record exception:')
        return json_error(str(e))


async def is_speaking(request):
    """查询是否正在说话"""
    params = await request.json()
    sessionid = params.get('sessionid', '')
    avatar_session = get_session(request, sessionid)
    if avatar_session is None:
        return json_error("session not found")
    return json_ok(data=avatar_session.is_speaking())

async def sse_handler(request):
    """SSE 事件流，推送服务器状态更新到客户端"""
    sessionid = request.query.get('sessionid', '')
    avatar_session = session_manager.get_session(sessionid)
    if avatar_session is None:
        return json_error("session not found")

    response = web.StreamResponse(
        status=200,
        reason='OK',
        headers={
            'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'Access-Control-Allow-Origin': '*',
        }
    )
    await response.prepare(request)

    import queue
    msgqueue = queue.Queue()
    avatar_session.add_msgqueue(msgqueue)

    try:
        await response.write(b'event: ready\ndata: {}\n\n')
        while True:
            # 会话被动态 stop / 重建后，quit_event 会置位；必须结束旧 SSE，
            # 让编排端重连到新会话的事件队列，避免永远收不到 status:end。
            quit_evt = getattr(avatar_session, 'quit_event', None)
            if quit_evt is not None and quit_evt.is_set():
                break
            try:
                msg = msgqueue.get_nowait()
                await response.write(f"data: {msg}\n\n".encode('utf-8'))
            except queue.Empty:
                await asyncio.sleep(0.01)
    except (asyncio.CancelledError, ConnectionResetError):
        logger.info('SSE connection closed for session: %s', sessionid)
    finally:
        if msgqueue in avatar_session.msgqueues:
            avatar_session.msgqueues.remove(msgqueue)

    return response


async def admin_config(request):
    """Admin: 获取全局配置参数"""
    try:
        opt = request.app.get("opt")
        if opt:
            return json_ok(data={"config": vars(opt)})
        return json_error("Config not found")
    except Exception as e:
        logger.exception('admin_config exception:')
        return json_error(str(e))


async def admin_sessions(request):
    """Admin: 获取活跃的会话及其配置"""
    try:
        sessions_info = []
        for sid, avatar_session in session_manager.sessions.items():
            if avatar_session:
                s_opt = getattr(avatar_session, 'opt', None)
                s_data = {
                    "sessionid": sid,
                    "speaking": avatar_session.is_speaking() if hasattr(avatar_session, 'is_speaking') else False,
                    "recording": getattr(avatar_session, 'recording', False),
                }
                if s_opt:
                    s_data.update({
                        "model": getattr(s_opt, "model", ""),
                        "avatar_id": getattr(s_opt, "avatar_id", ""),
                        "REF_FILE": getattr(s_opt, "REF_FILE", ""),
                        "transport": getattr(s_opt, "transport", ""),
                        "batch_size": getattr(s_opt, "batch_size", 0),
                        "customopt": getattr(s_opt, "customopt", []),
                    })
                sessions_info.append(s_data)
        return json_ok(data={"sessions": sessions_info})
    except Exception as e:
        logger.exception('admin_sessions exception:')
        return json_error(str(e))


def _check_local_token(request) -> bool:
    """控制面仅允许本机调用；若配置 LIVE_GATEWAY_TOKEN 则必须携带 X-Gateway-Token。"""
    if request.remote not in ('127.0.0.1', '::1'):
        return False
    token = os.environ.get('LIVE_GATEWAY_TOKEN', '')
    if token and request.headers.get('X-Gateway-Token') != token:
        return False
    return True


async def shop_control(request):
    """动态增删店铺会话（本机控制面，不暴露公网）。

    GET  /api/live/shops                     -> 活跃店铺列表
    POST /api/live/shops {"action":"start","shop_id":"shop_d","params":{...}}
    POST /api/live/shops {"action":"stop","shop_id":"shop_d"}
    """
    if not _check_local_token(request):
        return json_error('forbidden', 403)
    rtc_manager = request.app.get('rtc_manager')
    if rtc_manager is None:
        return json_error('rtc_manager unavailable')
    if request.method == 'GET':
        return json_ok(data={'shops': list(session_manager.sessions)})
    try:
        body = await request.json()
        action = body.get('action')
        shop_id = body.get('shop_id', '')
        if action == 'list':
            return json_ok(data={'shops': list(session_manager.sessions)})
        if not isinstance(shop_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', shop_id):
            return json_error('invalid shop_id')
        if action == 'start':
            if session_manager.has_session(shop_id):
                return json_ok(data={'shop_id': shop_id, 'status': 'already_running'})
            from server.shop_config import load_shop_configs
            params = dict(load_shop_configs().get(shop_id, {}))
            extra = body.get('params')
            if isinstance(extra, dict):
                params.update(extra)
            tpl = body.get('push_url') or os.environ.get('LIVE_PUSH_URL_TEMPLATE') or 'http://127.0.0.1:8890/live/{shop_id}/whip'
            push_url = tpl.replace('{shop_id}', shop_id)
            await rtc_manager.handle_rtcpush(push_url, shop_id, params=params)
            return json_ok(data={'shop_id': shop_id, 'status': 'started', 'push_url': push_url})
        if action == 'update':
            avatar_session = session_manager.get_session(shop_id)
            if avatar_session is None:
                return json_error('session not found')
            extra = body.get('params')
            if isinstance(extra, dict) and 'refaudio' in extra:
                if not isinstance(extra['refaudio'], str) or not 1 <= len(extra['refaudio']) <= 80:
                    return json_error('invalid refaudio')
                avatar_session.opt.REF_FILE = extra['refaudio']
            return json_ok(data={'shop_id': shop_id, 'status': 'updated',
                                 'REF_FILE': getattr(avatar_session.opt, 'REF_FILE', '')})
        if action == 'stop':
            await rtc_manager.stop_push(shop_id)
            return json_ok(data={'shop_id': shop_id, 'status': 'stopped'})
        return json_error('invalid action')
    except Exception as e:
        logger.exception('shop_control exception:')
        return json_error(str(e))


# ─── 路由注册 ──────────────────────────────────────────────────────────────

async def index(request):
    """默认首页重定向"""
    opt = request.app.get("opt")
    pagename = 'index.html'
    if opt and opt.transport == 'rtmp':
        pagename = 'rtmpapi.html'
    elif opt and opt.transport == 'rtcpush':
        pagename = 'rtcpushapi.html'
    raise web.HTTPFound(f'/{pagename}')


def setup_routes(app):
    """注册所有路由到 aiohttp app"""
    app.router.add_get("/", index)
    app.router.add_post("/human", human)
    app.router.add_post("/humanaudio", humanaudio)
    app.router.add_post("/set_audiotype", set_audiotype)
    app.router.add_post("/record", record)
    app.router.add_post("/interrupt_talk", interrupt_talk)
    app.router.add_post("/is_speaking", is_speaking)
    app.router.add_get("/api/admin/config", admin_config)
    app.router.add_get("/api/admin/sessions", admin_sessions)
    app.router.add_get('/api/live/shops', shop_control)
    app.router.add_post('/api/live/shops', shop_control)
    app.router.add_get('/sse', sse_handler)

    # ── Local ASR endpoint (SenseVoice/FunASR) ── Issue #604 ──
    try:
        from server.asr_server import asr_websocket_handler, is_funasr_available
        if is_funasr_available():
            app.router.add_get("/api/asr", asr_websocket_handler)
            logger.info("[ASR] Local SenseVoice ASR endpoint enabled at /api/asr")
        else:
            logger.info("[ASR] funasr not installed — local ASR endpoint disabled "
                        "(pip install funasr modelscope)")
    except Exception as e:
        logger.warning(f"[ASR] Failed to register ASR endpoint: {e}")

    # 注册 avatar 生成 / 形象管理路由
    setup_avatar_routes(app)

    app.router.add_static('/', path='web')
