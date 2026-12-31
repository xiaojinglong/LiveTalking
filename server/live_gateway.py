"""编排端对接网关：执行端唯一对外入口（带鉴权的指令/事件通道）。

职责边界：
  编排服务负责所有数据（商品、话术、脚本、形象/音色映射、Shopee 凭据、评论问答）；
  本网关只做鉴权、白名单校验、幂等、协议映射、事件回传，不产生内容决策、不落盘凭据。

监听地址由 LIVE_GATEWAY_BIND 控制（默认 127.0.0.1:8020；需要编排端直接以 HTTP 访问时设为 0.0.0.0，
并在云平台/防火墙上映射端口）。所有请求必须带 X-Gateway-Token；默认不限来源 IP，
可用 LIVE_GATEWAY_ALLOW_IPS 限制编排端出口 IP/CIDR（空格或逗号分隔）。绑定非 loopback 时 token 必须设置，禁止无鉴权暴露。

接口：
  GET  /health                  健康检查
  POST /v1/shops                start / stop / update / list
  POST /v1/command              speak / action / interrupt
  POST /v1/assets               形象/动作包同步（签名 URL + sha256）
  POST /v1/assets/build         上传原始 MP4 → 生成形象/动作包（异步任务）
  POST /v1/assets/jobs          查询素材生成任务 / 列表
  GET  /v1/assets/contact/{id}  获取带帧号的抽帧联系表
  POST /v1/clip-assets          登记/上传商品展示片段（旧契约兼容）
  POST /v1/clips                提交 clip 任务 / action=list（旧契约兼容）
  GET  /v1/clips/{job_id}       查询 clip 任务（旧契约兼容）
  GET  /v1/clips/{job_id}/video 下载 clip 成片（旧契约兼容）
  GET  /v1/clip-playbacks/{rid} 查询 play_clip 播放状态（旧契约兼容）
  GET  /v1/events               事件 SSE（可选 shop_id）
  GET  /preview[/{shop_id}]     默认测试直播页面（纯只读：只显示编排端下发的话术）
  GET  /preview/events/{sid}    测试页话术事件流（免鉴权只读白名单字段）
"""

from __future__ import annotations

import asyncio
from collections import deque
import hmac
import ipaddress
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from collections import OrderedDict
from dataclasses import dataclass, field

from aiohttp import ClientSession, ClientTimeout, web

from server import test_live_preview as preview_mod
from utils.logger import logger

SHOP_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
REQ_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
ASSET_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,60}")
# 英文 EdgeTTS 音色读中文会返回 NoAudioReceived（完全无声），测试页下发 CJK 文本时自动切公共中文音色
CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
PREVIEW_CJK_VOICE = os.environ.get("LIVE_PREVIEW_CJK_VOICE", "zh-CN-XiaoxiaoNeural")
# 测试页低延迟 FLV 上游（复用 8188 已调优的 ultrafast/zero-latency FLV 广播，端到端 <2s）
PREVIEW_FLV_URL = os.environ.get("LIVE_PREVIEW_FLV_URL", "http://127.0.0.1:8188/flv/live/stream")
PREVIEW_FLV_STATUS_URL = os.environ.get("LIVE_PREVIEW_FLV_STATUS_URL", "http://127.0.0.1:8188/flv/status")
MAX_BODY = 32 * 1024 * 1024

TOKEN = os.environ.get("LIVE_GATEWAY_TOKEN", "")
BIND_HOST = os.environ.get("LIVE_GATEWAY_BIND", "127.0.0.1").strip() or "127.0.0.1"
ALLOW_IPS_RAW = os.environ.get("LIVE_GATEWAY_ALLOW_IPS", "").strip()
ALLOW_NETS = []
for _part in ALLOW_IPS_RAW.replace(",", " ").split():
    try:
        ALLOW_NETS.append(ipaddress.ip_network(_part, strict=False))
    except ValueError:
        logger.warning("invalid LIVE_GATEWAY_ALLOW_IPS entry: %r", _part)
TRUST_PROXY = os.environ.get("LIVE_GATEWAY_TRUST_PROXY", "") == "1"
ACCESS_LOG = os.environ.get("LIVE_GATEWAY_ACCESS_LOG", "1") != "0"
LOG_FIELDS = ("action", "shop_id", "cmd", "run_id", "request_id", "sku_id",
              "asset_id", "kind", "job_id")
INTERNAL_BASE = os.environ.get("LIVE_INTERNAL_BASE", "http://127.0.0.1:8010").rstrip("/")
RELAY_CONTROL = os.environ.get("LIVE_RELAY_CONTROL", "http://127.0.0.1:8030").rstrip("/")
PUSH_URL_TPL = os.environ.get(
    "LIVE_PUSH_URL_TEMPLATE", "http://127.0.0.1:8890/live/{shop_id}/whip"
)
CALLBACK_TOKEN = os.environ.get("LIVE_CALLBACK_TOKEN", "")
VOICE_SERVICE = os.environ.get("LIVE_VOICE_SERVICE", "http://127.0.0.1:8021").rstrip("/")
PUBLIC_VOICE = os.environ.get("LIVE_PUBLIC_VOICE", "en-US-AriaNeural")
FALLBACK_PUBLIC_VOICE = os.environ.get("LIVE_FALLBACK_PUBLIC_VOICE", "1") != "0"
CLIP_MAX_BYTES = int(os.environ.get("LIVE_CLIP_MAX_BYTES", str(512 * 1024 * 1024)))
CLIP_PLAYBACK_MAX_SEC = float(os.environ.get("LIVE_CLIP_PLAYBACK_MAX_SEC", "180"))
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
PREVIEW_BASE = os.environ.get("LIVE_PREVIEW_BASE", "").strip().rstrip("/")
DEFAULT_PREVIEW_SHOP = os.environ.get("LIVE_PREVIEW_DEFAULT_SHOP", "shop_a")
# 引擎 TTS 失败时按设计不产出 status:start/end，网关必须给出明确终态，
# 避免编排端话术任务停在 CLAIMED 直到租约到期变成 UNKNOWN。
SPEAK_START_TIMEOUT = float(os.environ.get("LIVE_SPEAK_START_TIMEOUT", "25"))
SPEAK_END_TIMEOUT = float(os.environ.get("LIVE_SPEAK_END_TIMEOUT", "90"))


def ok(data=None):
    body = {"code": 0, "msg": "ok"}
    if data is not None:
        body["data"] = data
    return web.json_response(body)


# 云平台 HTTP 端口入口会把后端任意 HTTP 404 替换为平台 HTML 404 页面，
# 导致编排端拿不到 JSON 错误体。因此网关所有「资源不存在/路由不存在」统一用
# HTTP 400 + code=-1 返回 JSON，错误文案保留 not found 语义。
AVOID_404 = os.environ.get("LIVE_GATEWAY_AVOID_404", "1") != "0"


def err(msg: str, status: int = 400):
    if AVOID_404 and status == 404:
        status = 400
    return web.json_response({"code": -1, "msg": str(msg)}, status=status)


def parse_true_live(value):
    """解析 is_true_live；返回 True/False，非法值返回 None。"""
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("0", "1", "true", "false"):
        return value.strip().lower() in ("1", "true")
    return None


@dataclass
class ShopState:
    shop_id: str
    avatar: str = ""
    refaudio: str = ""
    requested_refaudio: str = ""
    voice_fallback: bool = False
    action_pack: dict | None = None
    run_id: str = ""
    current_sku: str = ""
    callback_url: str = ""
    callback_token: str = ""
    true_live: bool = False
    preview_url: str = ""
    seen: OrderedDict = field(default_factory=OrderedDict)
    rid_run: dict = field(default_factory=dict)
    started_at: float = 0

    def remember(self, request_id: str, run_id: str = "") -> bool:
        if request_id in self.seen:
            return False
        self.seen[request_id] = time.time()
        if len(self.seen) > 2000:
            self.seen.popitem(last=False)
        if run_id:
            self.rid_run[request_id] = run_id
        return True


@dataclass
class InflightSpeak:
    shop_id: str
    request_id: str
    run_id: str
    sku_id: str = ""
    text_len: int = 0
    started: bool = False
    timer: asyncio.TimerHandle | None = None


class Gateway:
    def __init__(self):
        self.shops: dict[str, ShopState] = {}
        self.event_queue: asyncio.Queue = asyncio.Queue(maxsize=4000)
        # SSE 广播订阅者：每条事件向所有连接各投一份，避免多订阅者从共享队列互相抢事件
        self.event_subscribers: set[asyncio.Queue] = set()
        self.recent_events: deque = deque(maxlen=50)
        self.watchers: dict[str, asyncio.Task] = {}
        self.client: ClientSession | None = None
        self.builder = None
        self.clips = None
        self.clip_tasks: set[asyncio.Task] = set()
        self.inflight: dict[tuple[str, str], InflightSpeak] = {}

    async def startup(self, app):
        if not TOKEN:
            raise RuntimeError("LIVE_GATEWAY_TOKEN is required")
        self.client = ClientSession()
        from server.asset_builder import AssetBuildQueue
        from server.clip_manager import ClipManager
        self.builder = AssetBuildQueue()
        await self.builder.start()
        self.clips = ClipManager()
        await self.clips.start()

    async def cleanup(self, app):
        for rec in list(self.inflight.values()):
            if rec.timer:
                rec.timer.cancel()
        self.inflight.clear()
        for t in self.watchers.values():
            t.cancel()
        for t in list(self.clip_tasks):
            t.cancel()
        if self.builder:
            await self.builder.stop()
        if self.clips:
            await self.clips.stop()
        if self.client:
            await self.client.close()
        preview_mod.manager().stop_all()

    async def _internal(self, method: str, url: str, payload: dict | None = None, timeout: int = 20):
        headers = {"X-Gateway-Token": TOKEN}
        kwargs = {"headers": headers, "timeout": ClientTimeout(total=timeout)}
        if payload is not None:
            kwargs["json"] = payload
        async with self.client.request(method, url, **kwargs) as resp:
            raw = await resp.text()
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"raw": raw[:500]}

    async def _resolve_refaudio(self, value: str) -> tuple[str, bool]:
        """解析生效音色：未注册的 voice:<id> 降级到公共音色，避免直播无声。

        返回 (effective_refaudio, fallback)。音色服务不可用时保持原值，不做猜测。
        """
        if not FALLBACK_PUBLIC_VOICE or not isinstance(value, str) or not value.startswith("voice:"):
            return value, False
        vid = value[len("voice:"):]
        try:
            code, res = await self._internal("GET", f"{VOICE_SERVICE}/v1/voices", timeout=5)
            data = res.get("data") if isinstance(res, dict) else None
            voices = data.get("voices") if isinstance(data, dict) else None
            if code != 200 or not isinstance(voices, list):
                logger.warning("voice registry unavailable, keep requested refaudio=%s", value)
                return value, False
            registered = {str(v.get("voice_id")) for v in voices if isinstance(v, dict)}
            if vid in registered:
                return value, False
        except Exception as exc:
            logger.warning("voice registry query failed (%s), keep requested refaudio=%s", exc, value)
            return value, False
        logger.warning("clone voice not registered: %s -> fallback public voice %s", value, PUBLIC_VOICE)
        return PUBLIC_VOICE, True

    def _preview_url(self, request, sid: str) -> str:
        if PREVIEW_BASE:
            base = PREVIEW_BASE
        else:
            scheme = request.scheme
            if request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https":
                scheme = "https"
            base = f"{scheme}://{request.host}"
        return f"{base}/preview/{sid}"

    async def _stop_relay(self, sid: str) -> None:
        try:
            await self._internal("POST", f"{RELAY_CONTROL}/stop", {"shop_id": sid})
        except Exception as exc:
            logger.warning("[%s] relay stop failed: %s", sid, exc)

    async def _apply_destination(self, sid: str, true_live: bool, sc, request):
        """按 is_true_live 分流：1=推 Shopee，默认=推内置测试直播页（严禁外推）。"""
        if true_live:
            preview_mod.manager().stop(sid)
            if not isinstance(sc, dict):
                return err("stream_config required when is_true_live=1")
            return await self._stream_config(sid, sc)
        await self._stop_relay(sid)
        preview_mod.manager().ensure(sid)
        return None

    async def _emit(self, event: dict):
        event.setdefault("ts", int(time.time()))
        try:
            self.event_queue.put_nowait(event)
        except asyncio.QueueFull:
            pass
        self.recent_events.append(event)
        for sub in tuple(self.event_subscribers):
            try:
                sub.put_nowait(dict(event))
            except asyncio.QueueFull:
                pass
        cb = event.get("callback_url") or (
            self.shops[event["shop_id"]].callback_url if event.get("shop_id") in self.shops else ""
        )
        if not cb:
            return
        if not cb.startswith("https://") and not (cb.startswith("http://") and os.environ.get("LIVE_ALLOW_HTTP_CALLBACK") == "1"):
            logger.warning("callback_url must be https: %s", cb[:80])
            return
        headers = {"Content-Type": "application/json"}
        cb_token = self.shops[event["shop_id"]].callback_token if event.get("shop_id") in self.shops else ""
        if cb_token:
            headers["X-Orchestrator-Token"] = cb_token
        elif CALLBACK_TOKEN:
            headers["X-Orchestrator-Token"] = CALLBACK_TOKEN
        body = {k: v for k, v in event.items() if k != "callback_url"}
        try:
            async with self.client.post(cb, json=body, headers=headers,
                                        timeout=ClientTimeout(total=8)) as resp:
                if resp.status >= 400:
                    logger.warning("callback http=%d shop=%s", resp.status, event.get("shop_id"))
        except Exception as exc:
            logger.warning("callback failed shop=%s: %s", event.get("shop_id"), exc)

    def subscribe_events(self, sid: str = "", maxsize: int = 1000) -> asyncio.Queue:
        """注册独立 SSE 订阅队列，并补齐连接瞬间最近 5 秒事件（断线重连不漏）。"""
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        now = time.time()
        for ev in tuple(self.recent_events):
            if sid and ev.get("shop_id") != sid:
                continue
            if now - float(ev.get("ts", now)) > 5:
                continue
            try:
                q.put_nowait(dict(ev))
            except asyncio.QueueFull:
                break
        self.event_subscribers.add(q)
        return q

    # ── speak 在途追踪：TTS 失败/打断时补发明确终态，避免编排端任务悬空 ────

    def _clear_inflight(self, key: tuple[str, str]) -> InflightSpeak | None:
        rec = self.inflight.pop(key, None)
        if rec and rec.timer:
            rec.timer.cancel()
            rec.timer = None
        return rec

    def _clear_shop_inflight(self, sid: str) -> list[InflightSpeak]:
        removed = []
        for key in [k for k in self.inflight if k[0] == sid]:
            rec = self._clear_inflight(key)
            if rec:
                removed.append(rec)
        return removed

    def _schedule_inflight(self, rec: InflightSpeak, delay: float, reason: str):
        if rec.timer:
            rec.timer.cancel()
        loop = asyncio.get_running_loop()
        rec.timer = loop.call_later(
            max(1.0, delay),
            lambda: asyncio.create_task(self._inflight_timeout((rec.shop_id, rec.request_id), reason)),
        )

    def _track_speak(self, sid: str, rid: str, run_id: str = "", sku: str = "", text_len: int = 0):
        key = (sid, rid)
        self._clear_inflight(key)
        st = self.shops.get(sid)
        rec = InflightSpeak(
            shop_id=sid, request_id=rid,
            run_id=run_id or (st.run_id if st else ""),
            sku_id=sku or (st.current_sku if st else ""),
            text_len=text_len,
        )
        self.inflight[key] = rec
        self._schedule_inflight(rec, SPEAK_START_TIMEOUT, "speak_start_timeout")

    def _track_engine_status(self, sid: str, rid: str, status: str):
        """引擎 status:start/end 到达后更新在途记录；end 属于正常终态。"""
        if not rid or status not in ("start", "end"):
            return
        rec = self.inflight.get((sid, rid))
        if rec is None:
            return
        if status == "end":
            self._clear_inflight((sid, rid))
            return
        if not rec.started:
            rec.started = True
            # 长话术按字符数放宽 end 等待窗口，避免误判为卡死（上限 300s）
            self._schedule_inflight(
                rec, min(300.0, max(SPEAK_END_TIMEOUT, rec.text_len / 3.0)), "speak_end_timeout"
            )

    async def _fail_inflight(self, rec: InflightSpeak, reason: str):
        st = self.shops.get(rec.shop_id)
        await self._emit({
            "event": "status", "shop_id": rec.shop_id, "run_id": rec.run_id,
            "request_id": rec.request_id,
            "sku_id": rec.sku_id or (st.current_sku if st else ""),
            "status": "failed", "reason": reason,
            "callback_url": st.callback_url if st else "",
        })

    async def _inflight_timeout(self, key: tuple[str, str], reason: str):
        if key not in self.inflight:
            return
        rec = self._clear_inflight(key)
        if rec is not None:
            logger.warning("[%s] speak %s failed: %s", rec.shop_id, rec.request_id, reason)
            await self._fail_inflight(rec, reason)

    async def _interrupt_inflight(self, sid: str):
        for rec in self._clear_shop_inflight(sid):
            await self._fail_inflight(rec, "interrupted")

    async def watch_shop(self, shop_id: str):
        """订阅 8010 的 SSE，标准化为编排事件并回传（断线自动重连）。"""
        while shop_id in self.shops:
            st = self.shops[shop_id]
            try:
                async with self.client.get(
                    f"{INTERNAL_BASE}/sse?sessionid={shop_id}",
                    headers={"X-Gateway-Token": TOKEN},
                    timeout=ClientTimeout(total=0),
                ) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"sse status {resp.status}")
                    async for line in resp.content:
                        text = line.decode("utf-8", errors="replace").strip()
                        if not text.startswith("data: "):
                            continue
                        try:
                            payload = json.loads(text[6:])
                        except Exception:
                            continue
                        if not isinstance(payload, dict):
                            continue
                        rid = str(payload.get("request_id") or "")
                        self._track_engine_status(shop_id, rid, str(payload.get("status") or ""))
                        ev = {
                            "event": "action" if "product_action" in payload or str(payload.get("status", "")).startswith("action_") else "status",
                            "shop_id": shop_id,
                            "run_id": st.rid_run.get(rid, st.run_id),
                            "sku_id": st.current_sku,
                            "callback_url": st.callback_url,
                        }
                        # 将引擎原始事件字段展平到顶层，便于编排端直接读 status/request_id
                        for k, v in payload.items():
                            if k not in ev:
                                ev[k] = v
                        ev["payload"] = payload
                        await self._emit(ev)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("[%s] SSE 断开，2s 后重连: %s", shop_id, exc)
                await asyncio.sleep(2)

    async def heartbeat(self):
        while True:
            await asyncio.sleep(10)
            if not self.shops:
                continue
            relay_up = {}
            try:
                _, data = await self._internal("GET", f"{RELAY_CONTROL}/health")
                relay_up = data.get("shops", {})
            except Exception:
                pass
            sessions = {}
            try:
                _, data = await self._internal("GET", f"{INTERNAL_BASE}/api/admin/sessions")
                sessions = {s["sessionid"]: s for s in data.get("data", {}).get("sessions", [])}
            except Exception:
                pass
            for sid, st in self.shops.items():
                await self._emit({
                    "event": "heartbeat", "shop_id": sid, "run_id": st.run_id,
                    "speaking": bool(sessions.get(sid, {}).get("speaking")),
                    "relay_up": bool(relay_up.get(sid, {}).get("relay_up")),
                    "is_true_live": st.true_live,
                    "preview_url": st.preview_url,
                    "callback_url": st.callback_url,
                })

    # ── 接口处理 ───────────────────────────────────────────────────────────

    async def check_auth(self, request):
        provided = request.headers.get("X-Gateway-Token", "")
        if not TOKEN or not hmac.compare_digest(provided, TOKEN):
            return err("forbidden: invalid token", 403)
        if ALLOW_NETS:
            remote = request.remote or ""
            if TRUST_PROXY and request.headers.get("X-Forwarded-For"):
                remote = request.headers["X-Forwarded-For"].split(",")[0].strip()
            try:
                client_ip = ipaddress.ip_address(remote)
            except ValueError:
                return err("forbidden: client ip not allowed", 403)
            if not any(client_ip in net for net in ALLOW_NETS):
                return err("forbidden: client ip not allowed", 403)
        if request.path != "/v1/assets/build" and request.content_length and request.content_length > MAX_BODY:
            return err("payload too large", 413)
        return None

    async def health(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        return ok({"ok": True, "shops": list(self.shops), "ts": int(time.time())})

    async def system_stats(self, request):
        """云平台对 ComfyUI 模板开放端口的定期健康探针（GET /system_stats）。

        返回只读固定信息，避免平台因 404 判定端口不健康而回收端口映射；
        不含业务数据、凭据或店铺运行状态。
        """
        return web.json_response({
            "system": {"comfyui_version": "executor", "python_version": "3.12"},
            "devices": [],
        })

    async def shops_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        try:
            body = await request.json()
            if not isinstance(body, dict):
                return err("invalid body")
            action = body.get("action")
            sid = str(body.get("shop_id", ""))
            if action == "list":
                return ok({k: {"avatar": v.avatar, "refaudio": v.refaudio,
                               "requested_refaudio": v.requested_refaudio,
                               "voice_fallback": v.voice_fallback,
                               "is_true_live": v.true_live,
                               "destination": "shopee" if v.true_live else "preview",
                               "preview_url": v.preview_url,
                               "run_id": v.run_id, "current_sku": v.current_sku}
                           for k, v in self.shops.items()})
            if not SHOP_ID_RE.fullmatch(sid):
                return err("invalid shop_id")
            true_live = parse_true_live(body.get("is_true_live"))
            if true_live is None:
                return err("invalid is_true_live (use 1 / 0 / true / false)")

            if action == "start":
                params = {}
                for key in ("avatar", "refaudio"):
                    if key in body and body[key] is not None:
                        params[key] = body[key]
                requested_voice = str(params.get("refaudio") or "")
                effective_voice, fallback = await self._resolve_refaudio(requested_voice)
                if effective_voice != requested_voice:
                    params["refaudio"] = effective_voice
                # 契约：action_pack 不传或为 null 均表示空手讲解；必须显式下发 null，
                # 否则 8010 会回退全局环境变量动作包，与自定义高清形象尺寸不匹配。
                params["action_pack"] = body.get("action_pack")
                push_url = body.get("push_url") or PUSH_URL_TPL.replace("{shop_id}", sid)
                # 先清掉 8010 上可能残留的同名会话：否则 /api/live/shops start 会返回
                # already_running，导致本次下发的 avatar / action_pack / refaudio 不生效。
                try:
                    await self._internal("POST", f"{INTERNAL_BASE}/api/live/shops", {
                        "action": "stop", "shop_id": sid,
                    }, timeout=30)
                except Exception:
                    pass
                try:
                    code, res = await self._internal("POST", f"{INTERNAL_BASE}/api/live/shops", {
                        "action": "start", "shop_id": sid, "params": params, "push_url": push_url,
                    }, timeout=120)
                except Exception as exc:
                    # 云平台会把 5xx 替换成 HTML 错误页；冷启动超时以 400 JSON 明确回报编排端
                    return err(f"start failed: upstream error ({exc})", 400)
                if code != 200 or res.get("code") != 0:
                    return err(f"start failed: {res}", 400 if res.get("code") == -1 else 502)
                st = ShopState(
                    shop_id=sid, avatar=str(params.get("avatar") or ""),
                    refaudio=effective_voice, requested_refaudio=requested_voice,
                    voice_fallback=fallback,
                    action_pack=params.get("action_pack"),
                    run_id=str(body.get("run_id") or ""),
                    callback_url=str(body.get("callback_url") or ""),
                    callback_token=str(body.get("callback_token") or ""),
                    true_live=true_live,
                    preview_url=self._preview_url(request, sid),
                    started_at=time.time(),
                )
                self.shops[sid] = st
                if sid not in self.watchers or self.watchers[sid].done():
                    self.watchers[sid] = asyncio.create_task(self.watch_shop(sid))
                sc = body.get("stream_config")
                r = await self._apply_destination(sid, true_live, sc, request)
                if r:
                    return r
                res_data = {"shop_id": sid, "status": "started", "push_url": push_url,
                            "refaudio": effective_voice, "voice_fallback": fallback,
                            "is_true_live": true_live,
                            "destination": "shopee" if true_live else "preview",
                            "preview_url": st.preview_url}
                if isinstance(sc, dict) and not true_live:
                    res_data["stream_config_ignored"] = True
                return ok(res_data)

            if action == "stop":
                if sid not in self.shops:
                    return err("unknown shop", 404)
                await self._internal("POST", f"{INTERNAL_BASE}/api/live/shops", {"action": "stop", "shop_id": sid})
                await self._interrupt_inflight(sid)
                await self._stop_relay(sid)
                preview_mod.manager().stop(sid)
                self.shops.pop(sid, None)
                t = self.watchers.pop(sid, None)
                if t:
                    t.cancel()
                return ok({"shop_id": sid, "status": "stopped"})

            if action == "update":
                st = self.shops.get(sid)
                if st is None:
                    return err("unknown shop", 404)
                need_rebuild = False
                params = {}
                if "avatar" in body and body["avatar"] != st.avatar:
                    params["avatar"] = body["avatar"]
                    st.avatar = str(body["avatar"])
                    need_rebuild = True
                if "refaudio" in body and body["refaudio"] != st.refaudio:
                    requested_voice = str(body["refaudio"] or "")
                    effective_voice, fallback = await self._resolve_refaudio(requested_voice)
                    params["refaudio"] = effective_voice
                    st.refaudio = effective_voice
                    st.requested_refaudio = requested_voice
                    st.voice_fallback = fallback
                if "action_pack" in body and body["action_pack"] != st.action_pack:
                    params["action_pack"] = body["action_pack"]
                    st.action_pack = body["action_pack"]
                    need_rebuild = True
                if "callback_url" in body:
                    st.callback_url = str(body["callback_url"] or "")
                if "callback_token" in body:
                    st.callback_token = str(body["callback_token"] or "")
                if "run_id" in body:
                    st.run_id = str(body["run_id"] or "")
                if need_rebuild:
                    full_params = {k: v for k, v in {
                        "avatar": st.avatar, "refaudio": st.refaudio, "action_pack": st.action_pack,
                    }.items() if v is not None or k == "action_pack"}
                    await self._internal("POST", f"{INTERNAL_BASE}/api/live/shops", {"action": "stop", "shop_id": sid})
                    await self._interrupt_inflight(sid)
                    try:
                        code, res = await self._internal("POST", f"{INTERNAL_BASE}/api/live/shops", {
                            "action": "start", "shop_id": sid, "params": full_params,
                        }, timeout=120)
                    except Exception as exc:
                        return err(f"rebuild failed: upstream error ({exc})", 400)
                    if code != 200 or res.get("code") != 0:
                        return err(f"rebuild failed: {res}", 400 if res.get("code") == -1 else 502)
                    t = self.watchers.pop(sid, None)
                    if t:
                        t.cancel()
                    self.watchers[sid] = asyncio.create_task(self.watch_shop(sid))
                elif params:
                    code, res = await self._internal("POST", f"{INTERNAL_BASE}/api/live/shops", {
                        "action": "update", "shop_id": sid, "params": params,
                    })
                    if code != 200 or res.get("code") != 0:
                        return err(f"update failed: {res}", 400 if res.get("code") == -1 else 502)
                sc = body.get("stream_config")
                sc_ignored = False
                if "is_true_live" in body and true_live != st.true_live:
                    r = await self._apply_destination(sid, true_live, sc, request)
                    if r:
                        return r
                    st.true_live = true_live
                elif true_live and isinstance(sc, dict):
                    r = await self._stream_config(sid, sc)
                    if r:
                        return r
                elif not true_live and isinstance(sc, dict):
                    sc_ignored = True
                st.preview_url = self._preview_url(request, sid)
                res_data = {"shop_id": sid, "status": "updated", "avatar": st.avatar,
                            "refaudio": st.refaudio, "voice_fallback": st.voice_fallback,
                            "is_true_live": st.true_live,
                            "destination": "shopee" if st.true_live else "preview",
                            "preview_url": st.preview_url}
                if sc_ignored:
                    res_data["stream_config_ignored"] = True
                return ok(res_data)

            return err("invalid action")
        except Exception as exc:
            logger.exception("shops endpoint error")
            return err(str(exc), 500)

    async def _stream_config(self, sid: str, sc: dict):
        required = ("session_id", "allow_status", "credential")
        for key in required:
            if key not in sc:
                return err(f"stream_config missing {key}")
        if not isinstance(sc["allow_status"], list) or not all(type(x) is int for x in sc["allow_status"]):
            return err("invalid allow_status")
        # 与 relay 使用同一套校验，编排端可立即知道凭据是否可用（错误消息不含 key）
        try:
            from server.shopee_relay import parse_destination
            parse_destination(
                sc["credential"], session_id=sc["session_id"],
                allowed_statuses=sc["allow_status"],
                allow_production=bool(sc.get("allow_production", False)),
                domain_id=sc.get("domain_id"),
            )
        except Exception as exc:
            return err(f"invalid credential: {exc}", 400)
        payload = {"shop_id": sid, "session_id": sc["session_id"],
                   "allow_status": sc["allow_status"], "domain_id": sc.get("domain_id"),
                   "allow_production": bool(sc.get("allow_production", False)),
                   "credential": sc["credential"]}
        code, res = await self._internal("POST", f"{RELAY_CONTROL}/credentials", payload)
        if code != 200 or not res.get("ok"):
            return err(f"stream_config rejected: {res}", 400)
        return None

    def _cjk_voice_fallback(self, sid: str, text: str,
                            tts_opts: dict | None = None) -> dict | None:
        """公共英文音色读中文会 NoAudioReceived（整句无声），自动切公共中文音色。

        仅作用于 en-* 公共 EdgeTTS 音色且上层未显式指定 ref_file 的场景；
        voice:* 克隆音色与编排端显式 tts 参数一律不覆盖。
        """
        if not CJK_RE.search(text):
            return tts_opts
        if tts_opts and tts_opts.get("ref_file"):
            return tts_opts
        st = self.shops.get(sid)
        voice = (st.refaudio if st else "") or ""
        if not voice.startswith("en-"):
            return tts_opts
        opts = dict(tts_opts or {})
        opts["ref_file"] = PREVIEW_CJK_VOICE
        return opts

    async def _speak_internal(self, sid: str, text: str, rid: str,
                              run_id: str = "", sku: str = "",
                              tts_opts: dict | None = None):
        """向 8010 下发一次 speak；编排端 /v1/command 与测试页共用。"""
        payload = {"sessionid": sid, "text": text, "type": "echo",
                   "request_id": rid, "interrupt": False}
        tts_opts = self._cjk_voice_fallback(sid, text, tts_opts)
        if tts_opts:
            payload["tts"] = tts_opts
        code, res = await self._internal("POST", f"{INTERNAL_BASE}/human", payload)
        if code != 200 or res.get("code") != 0:
            return err(f"speak failed: {res}", 502)
        self._track_speak(sid, rid, run_id, sku, len(text))
        return ok({"accepted": True, "request_id": rid})

    async def command(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        try:
            body = await request.json()
            sid = str(body.get("shop_id", ""))
            st = self.shops.get(sid)
            if st is None:
                # 已注册路由但尚未 start 的店铺属于业务状态冲突，不用 404（避免与路由缺失混淆）
                return err("unknown shop: call POST /v1/shops start first", 409)
            cmd = body.get("cmd") or body.get("action")
            rid = str(body.get("request_id") or "")
            run_id = str(body.get("run_id") or st.run_id)
            if not REQ_ID_RE.fullmatch(rid):
                return err("invalid request_id")
            if not st.remember(rid, run_id):
                return ok({"duplicate": True, "request_id": rid})

            if cmd == "speak":
                text = body.get("text", "")
                if not isinstance(text, str) or not 1 <= len(text) <= 1000:
                    return err("invalid text")
                sku = body.get("sku_id")
                if sku is not None:
                    if not isinstance(sku, str) or not ASSET_ID_RE.fullmatch(sku):
                        return err("invalid sku_id")
                    st.current_sku = sku
                if isinstance(body.get("tts"), dict) or body.get("interrupt"):
                    payload = {"sessionid": sid, "text": text, "type": "echo",
                               "request_id": rid, "interrupt": bool(body.get("interrupt", False))}
                    if isinstance(body.get("tts"), dict):
                        payload["tts"] = self._cjk_voice_fallback(
                            sid, text, body["tts"]) or {}
                    code, res = await self._internal("POST", f"{INTERNAL_BASE}/human", payload)
                    if code != 200 or res.get("code") != 0:
                        return err(f"speak failed: {res}", 502)
                    self._track_speak(sid, rid, run_id, sku or "", len(text))
                    return ok({"accepted": True, "request_id": rid})
                return await self._speak_internal(sid, text, rid, run_id, sku or "")

            if cmd == "action":
                action = body.get("action")
                if action not in ("lift", "lower"):
                    return err("invalid action")
                sku = body.get("sku_id")
                if sku is not None and st.current_sku and sku != st.current_sku:
                    await self._emit({
                        "event": "action", "status": "action_error", "shop_id": sid,
                        "run_id": run_id, "sku_id": sku, "request_id": rid,
                        "reason": "sku_mismatch", "callback_url": st.callback_url,
                    })
                    return err("sku mismatch: action product must match current speak", 409)
                payload = {"sessionid": sid, "type": "product_action",
                           "product_action": action, "request_id": rid}
                code, res = await self._internal("POST", f"{INTERNAL_BASE}/human", payload)
                if code != 200 or res.get("code") != 0:
                    return err(f"action failed: {res}", 502)
                return ok({"accepted": True, "request_id": rid})

            if cmd == "interrupt":
                code, res = await self._internal("POST", f"{INTERNAL_BASE}/interrupt_talk", {"sessionid": sid})
                if code != 200 or res.get("code") != 0:
                    return err(f"interrupt failed: {res}", 502)
                await self._interrupt_inflight(sid)
                return ok({"accepted": True, "request_id": rid})

            if cmd == "play_clip":
                return await self._play_clip(body, sid, st, rid, run_id)

            return err("invalid cmd")
        except Exception as exc:
            logger.exception("command endpoint error")
            return err(str(exc), 500)

    # ── 旧契约 clip 兼容接口 ──────────────────────────────────────────────

    @staticmethod
    def _reply_job(payload: dict, status: int = 200):
        """双形状返回：data 内为标准结构，顶层同步暴露 job_id/status 兼容旧客户端。"""
        body = {"code": 0, "msg": "ok", "data": payload}
        for key in ("job_id", "status", "asset_id", "request_id", "progress", "error", "video_url"):
            if key in payload:
                body[key] = payload[key]
        return web.json_response(body, status=status)

    async def _play_clip(self, body: dict, sid: str, st, rid: str, run_id: str):
        key = str(body.get("clip_id") or body.get("asset_id") or body.get("clip_asset_id")
                   or body.get("job_id") or body.get("video_url") or body.get("url") or "")
        if not key:
            return err("play_clip requires clip_id/asset_id/job_id/url")
        clips = self.clips
        asset = clips.get_asset(key)
        if asset is None:
            job = clips.get_job(key)
            if job is not None:
                if job.get("status") != "done":
                    return err(f"clip job is {job.get('status')}", 409)
                path = clips.video_path(job["job_id"])
                if path:
                    asset = clips.get_asset(job.get("asset_id") or "")
            if asset is None and (key.startswith("https://") or key.startswith("http://")):
                try:
                    asset = await clips.register_asset({
                        "asset_id": "clip_" + rid.replace(":", "_")[:40], "url": key,
                    })
                except Exception as exc:
                    return err(f"clip asset register failed: {exc}", 400)
        if asset is None:
            return err(f"clip asset not found: {key[:60]}", 404)
        duration = float(body.get("duration") or asset.get("duration") or 0)
        duration = max(0.5, min(duration, CLIP_PLAYBACK_MAX_SEC))
        # switch 会真实改动 8030 relay 的推流源，只允许在 is_true_live=1 真播会话
        # （start 时已通过 /credentials 在 relay 注册 worker）上生效；预览会话一律
        # record（测试页叠加预览），否则全局开 switch 后预览店调 /source 会因
        # "未知店铺" 失败并连带破坏叠加预览。
        configured = os.environ.get("LIVE_CLIP_PLAYBACK_MODE", "record").strip().lower()
        mode = "switch" if (configured == "switch" and getattr(st, "true_live", False)) else "record"
        # 播放片段前打断当前口播，避免与片段原声叠音
        try:
            await self._internal("POST", f"{INTERNAL_BASE}/interrupt_talk", {"sessionid": sid})
        except Exception:
            pass
        await self._interrupt_inflight(sid)
        rec = await clips.playback_start(rid, sid, asset["asset_id"], duration, mode)
        await self._emit({
            "event": "clip_playback", "status": "clip_playback_started",
            "shop_id": sid, "run_id": run_id, "request_id": rid,
            "asset_id": asset["asset_id"], "duration": duration, "mode": mode,
            "callback_url": st.callback_url,
        })
        if mode == "switch":
            task = asyncio.create_task(
                self._play_clip_switch(sid, st, asset, duration, rid, run_id)
            )
            self.clip_tasks.add(task)
            task.add_done_callback(self.clip_tasks.discard)
        else:
            task = asyncio.create_task(self._finish_playback_after(
                sid, asset["asset_id"], rid, duration, run_id, st.callback_url))
            self.clip_tasks.add(task)
            task.add_done_callback(self.clip_tasks.discard)
        out = dict(rec)
        out.update({"accepted": True, "request_id": rid})
        return self._reply_job(out, 202)

    async def _finish_playback_after(self, sid: str, asset_id: str, rid: str,
                                     duration: float, run_id: str, callback_url: str):
        await asyncio.sleep(duration)
        await self.clips.playback_finish(rid, "done")
        await self._emit({
            "event": "clip_playback", "status": "clip_playback_done",
            "shop_id": sid, "asset_id": asset_id, "request_id": rid,
            "run_id": run_id, "callback_url": callback_url,
        })

    async def _play_clip_switch(self, sid: str, st, asset: dict,
                                duration: float, rid: str, run_id: str):
        """将单店 Shopee 推流源临时切到片段 RTSP，播完自动恢复数字人源。"""
        proc = None
        switched = False
        try:
            rtsp = f"rtsp://127.0.0.1:8556/live/{sid}_clip"
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-v", "error", "-re", "-stream_loop", "-1",
                "-i", asset["path"], "-c", "copy", "-f", "rtsp",
                "-rtsp_transport", "tcp", rtsp,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.sleep(1.5)
            code, res = await self._internal("POST", f"{RELAY_CONTROL}/source",
                                             {"shop_id": sid, "source": rtsp})
            if code != 200 or not res.get("ok"):
                raise RuntimeError(f"relay source switch failed: {res}")
            switched = True
            await asyncio.sleep(duration)
            await self.clips.playback_finish(rid, "done")
            await self._emit({
                "event": "clip_playback", "status": "clip_playback_done",
                "shop_id": sid, "run_id": run_id, "request_id": rid,
                "asset_id": asset["asset_id"], "callback_url": st.callback_url,
            })
        except Exception as exc:
            await self.clips.playback_finish(rid, "failed", str(exc))
            await self._emit({
                "event": "clip_playback", "status": "clip_playback_failed",
                "shop_id": sid, "run_id": run_id, "request_id": rid,
                "reason": str(exc)[:200], "callback_url": st.callback_url,
            })
        finally:
            if switched:
                try:
                    await self._internal("POST", f"{RELAY_CONTROL}/source",
                                         {"shop_id": sid, "source": ""})
                except Exception:
                    logger.warning("failed to restore relay source for shop=%s", sid)
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    proc.kill()

    async def clip_assets_api(self, request):
        """POST /v1/clip-assets：上传文件或按签名 URL 登记商品展示片段。"""
        guard = await self.check_auth(request)
        if guard:
            return guard
        params = {}
        try:
            if request.content_type.startswith("multipart/"):
                form = await request.post()
                for k in ("asset_id", "url", "video_url", "file_url", "sha256",
                          "sku_id", "name", "kind"):
                    if k in form:
                        params[k] = str(form[k]).strip()
                upload = None
                for field in ("file", "video", "clip"):
                    cand = form.get(field)
                    if cand is not None and hasattr(cand, "file"):
                        upload = cand
                        break
                if upload is not None:
                    suffix = Path(str(getattr(upload, "filename") or "")).suffix.lower()
                    if suffix not in VIDEO_EXTS:
                        suffix = ".mp4"
                    fd, tmp_path = tempfile.mkstemp(prefix="lt_clip_upload_", suffix=suffix)
                    os.close(fd)
                    try:
                        await asyncio.get_event_loop().run_in_executor(
                            None, self._save_upload, upload.file, tmp_path, CLIP_MAX_BYTES
                        )
                    except Exception:
                        Path(tmp_path).unlink(missing_ok=True)
                        raise
                    params["_tmp_file"] = tmp_path
            else:
                body = await request.json()
                if not isinstance(body, dict):
                    return err("invalid body")
                params = dict(body)
            if not params.get("asset_id"):
                params["asset_id"] = "clip_" + uuid.uuid4().hex[:12]
            rec = await self.clips.register_asset(params)
            return self._reply_job(rec, 200)
        except Exception as exc:
            return err(str(exc), 400)
        finally:
            tmp = params.get("_tmp_file")
            if tmp and os.path.isfile(tmp):
                os.remove(tmp)

    async def clip_asset_video_api(self, request):
        aid = str(request.match_info.get("asset_id") or "")
        rec = self.clips.get_asset(aid)
        if rec is None:
            return err("clip asset not found", 404)
        return web.FileResponse(rec["path"], headers={"Cache-Control": "no-cache"})

    async def clips_api(self, request):
        """POST /v1/clips：提交 clip 任务；action=list 返回全部任务（含 UNKNOWN 恢复）。"""
        guard = await self.check_auth(request)
        if guard:
            return guard
        try:
            try:
                body = await request.json()
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            if str(body.get("action") or "") == "list":
                return ok({"jobs": self.clips.list_jobs(int(body.get("limit") or 50))})
            job = await self.clips.submit(body)
            return self._reply_job(job, 202)
        except Exception as exc:
            return err(str(exc), 400)

    async def clips_list_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        return ok({"jobs": self.clips.list_jobs(int(request.query.get("limit") or 50))})

    async def clip_get_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        job = self.clips.get_job(str(request.match_info.get("job_id") or ""))
        if job is None:
            return err("clip job not found", 404)
        return self._reply_job(job)

    async def clip_video_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        jid = str(request.match_info.get("job_id") or "")
        path = self.clips.video_path(jid)
        if path is None:
            return err("clip video not ready", 404)
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def clip_playback_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        rec = self.clips.get_playback(str(request.match_info.get("request_id") or ""))
        if rec is None:
            return err("clip playback not found", 404)
        return self._reply_job(rec)

    async def assets(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        try:
            from server.asset_sync import sync_asset
            body = await request.json()
            info = await asyncio.get_event_loop().run_in_executor(
                None, sync_asset,
                str(body.get("asset_id", "")), str(body.get("url", "")),
                str(body.get("sha256", "")), str(body.get("kind", "avatar")),
            )
            return ok(info)
        except Exception as exc:
            return err(str(exc), 400)

    @staticmethod
    def _save_upload(src, dst, max_bytes: int):
        size = 0
        with open(dst, "wb") as out:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("video exceeds size limit")
                out.write(chunk)
        return size

    @staticmethod
    def _bool(v):
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    async def build_assets(self, request):
        """上传原始 MP4 或参考录音（multipart/签名 URL），异步生成 avatar / action_pack / voice。"""
        guard = await self.check_auth(request)
        if guard:
            return guard
        params = {}
        try:
            from server.asset_builder import (MAX_BYTES as BUILD_MAX_BYTES,
                                              VOICE_MAX_BYTES, AUDIO_EXTS)
            if request.content_type.startswith("multipart/"):
                form = await request.post()
                for k in ("asset_id", "kind", "url", "sha256", "base_avatar",
                          "img_size", "sample_step", "contact_step",
                          "fps", "target_size", "trim_seconds"):
                    if k in form:
                        params[k] = str(form[k]).strip()
                if "pads" in form:
                    raw = str(form["pads"]).strip()
                    params["pads"] = json.loads(raw) if raw.startswith("[") else raw
                for k in ("allow_missing_face", "nosmooth", "strict"):
                    if k in form:
                        params[k] = self._bool(form[k])
                is_voice = str(params.get("kind") or "").lower() == "voice"
                upload = None
                for field in (("audio", "video", "file") if is_voice else ("video", "file")):
                    cand = form.get(field)
                    if cand is not None and hasattr(cand, "file"):
                        upload = cand
                        break
                if upload is None:
                    return err("audio file is required" if is_voice else "video file is required", 400)
                suffix = ".mp3" if is_voice else ".mp4"
                orig_suffix = Path(str(getattr(upload, "filename") or "")).suffix.lower()
                if is_voice and orig_suffix in AUDIO_EXTS:
                    suffix = orig_suffix
                limit = VOICE_MAX_BYTES if is_voice else BUILD_MAX_BYTES
                fd, tmp_path = tempfile.mkstemp(prefix="lt_upload_", suffix=suffix)
                os.close(fd)
                try:
                    await asyncio.get_event_loop().run_in_executor(
                        None, self._save_upload, upload.file, tmp_path, limit
                    )
                except Exception:
                    if os.path.isfile(tmp_path):
                        os.remove(tmp_path)
                    raise
                params["_tmp_video"] = tmp_path
            else:
                body = await request.json()
                if not isinstance(body, dict):
                    return err("invalid body")
                params = dict(body)
            job = self.builder.submit(params)
            return web.json_response({"code": 0, "msg": "ok", "data": job}, status=202)
        except Exception as exc:
            if params.get("_tmp_video") and os.path.isfile(params["_tmp_video"]):
                os.remove(params["_tmp_video"])
            return err(str(exc), 400)

    async def jobs_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        try:
            # 访问日志中间件已调用 request.read() 缓存请求体，此时 can_read_body 为 False，
            # 不能再用它判断是否有 JSON body，否则 action=list 会被忽略并误报 job not found。
            try:
                body = await request.json()
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {}
            action = str(body.get("action") or "get")
            if action == "list":
                return ok({"jobs": self.builder.list(int(body.get("limit") or 20))})
            job = self.builder.get(str(body.get("job_id") or ""))
            if job is None:
                return err("job not found", 404)
            return ok(job)
        except Exception as exc:
            return err(str(exc), 400)

    async def jobs_list_api(self, request):
        """GET /v1/assets/jobs 列表别名，便于编排端探测与排障。"""
        guard = await self.check_auth(request)
        if guard:
            return guard
        try:
            return ok({"jobs": self.builder.list(int(request.query.get("limit") or 20))})
        except Exception as exc:
            return err(str(exc), 400)

    async def job_get_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        job = self.builder.get(str(request.match_info.get("job_id") or ""))
        if job is None:
            return err("job not found", 404)
        return ok(job)

    async def contact_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        from server.asset_builder import CONTACT_ROOT, SAFE_ID
        aid = str(request.match_info.get("asset_id") or "")
        if not SAFE_ID.fullmatch(aid):
            return err("invalid asset_id")
        path = CONTACT_ROOT / (aid + ".jpg")
        if not path.is_file():
            return err("contact sheet not found", 404)
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def events_api(self, request):
        guard = await self.check_auth(request)
        if guard:
            return guard
        sid = request.query.get("shop_id", "")
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        })
        await resp.prepare(request)
        queue = self.subscribe_events(sid, maxsize=1000)
        try:
            await resp.write(b"event: ready\ndata: {}\n\n")
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15)
                    if sid and ev.get("shop_id") != sid:
                        continue
                    clean = {k: v for k, v in ev.items() if k != "callback_url"}
                    await resp.write(f"data: {json.dumps(clean, ensure_ascii=False)}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            self.event_subscribers.discard(queue)
        return resp


@web.middleware
async def json_error_middleware(request, handler):
    """未注册路径/错误方法统一返回 JSON，杜绝编排端收到 HTML 404。"""
    try:
        return await handler(request)
    except web.HTTPNotFound:
        return err(f"route not found: {request.path}", 404)
    except web.HTTPMethodNotAllowed:
        return err(f"method not allowed: {request.method} {request.path}", 405)


@web.middleware
async def access_log_middleware(request, handler):
    """结构化访问日志：只记录白名单业务字段，严禁记录 token / 凭据 / 话术正文。"""
    if not ACCESS_LOG:
        return await handler(request)
    t0 = time.perf_counter()
    provided = request.headers.get("X-Gateway-Token", "")
    token_ok = bool(TOKEN and hmac.compare_digest(provided, TOKEN))
    detail = ""
    if request.method == "POST" and "json" in (request.content_type or ""):
        try:
            raw = await request.read()
            if len(raw) <= 65536:
                obj = json.loads(raw.decode("utf-8"))
                if isinstance(obj, dict):
                    parts = [
                        f"{k}={obj[k]}" for k in LOG_FIELDS
                        if isinstance(obj.get(k), (str, int, float, bool))
                        and str(obj[k]) != "" and len(str(obj[k])) <= 80
                    ]
                    if parts:
                        detail = " " + " ".join(parts)
        except Exception:
            pass
    status = 500
    err_msg = ""
    try:
        resp = await handler(request)
        status = resp.status
        if status >= 400:
            try:
                err_msg = str(json.loads(resp.text).get("msg", ""))[:200]
            except Exception:
                pass
        return resp
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        ms = (time.perf_counter() - t0) * 1000
        print("[GW] %s %s %s %d %.1fms ip=%s token=%s%s%s" % (
            time.strftime("%Y-%m-%d %H:%M:%S"),
            request.method, request.path, status, ms,
            request.remote or "-", "ok" if token_ok else "bad", detail,
            (" err=" + err_msg) if err_msg else "",
        ), flush=True)


def create_app():
    from server.asset_builder import MAX_BYTES as BUILD_MAX_BYTES
    gw = Gateway()
    app = web.Application(client_max_size=BUILD_MAX_BYTES)
    app.middlewares.append(access_log_middleware)
    app.middlewares.append(json_error_middleware)
    app.on_startup.append(gw.startup)
    app.on_cleanup.append(gw.cleanup)
    app.router.add_get("/health", gw.health)
    app.router.add_get("/system_stats", gw.system_stats)
    app.router.add_post("/v1/shops", gw.shops_api)
    app.router.add_post("/v1/command", gw.command)
    app.router.add_post("/v1/assets", gw.assets)
    app.router.add_post("/v1/assets/build", gw.build_assets)
    app.router.add_post("/v1/assets/jobs", gw.jobs_api)
    app.router.add_get("/v1/assets/jobs", gw.jobs_list_api)
    app.router.add_get("/v1/assets/jobs/{job_id}", gw.job_get_api)
    app.router.add_get("/v1/assets/job/{job_id}", gw.job_get_api)
    app.router.add_get("/v1/assets/build/{job_id}", gw.job_get_api)
    app.router.add_get("/v1/assets/contact/{asset_id}", gw.contact_api)
    app.router.add_post("/v1/clip-assets", gw.clip_assets_api)
    app.router.add_get("/v1/clip-assets/{asset_id}/video", gw.clip_asset_video_api)
    app.router.add_post("/v1/clips", gw.clips_api)
    app.router.add_get("/v1/clips", gw.clips_list_api)
    app.router.add_get("/v1/clips/{job_id}", gw.clip_get_api)
    app.router.add_get("/v1/clips/{job_id}/video", gw.clip_video_api)
    app.router.add_get("/v1/clip-playbacks/{request_id}", gw.clip_playback_api)
    app.router.add_get("/v1/events", gw.events_api)

    # 默认测试直播页面（只读预览，免鉴权；不承载任何 Shopee 凭据）
    async def preview_js(_request):
        if not preview_mod.HLS_JS_PATH.is_file():
            return err("hls player not found")
        return web.FileResponse(preview_mod.HLS_JS_PATH,
                                headers={"Cache-Control": "public, max-age=3600"})

    async def preview_flv_js(_request):
        if not preview_mod.FLV_JS_PATH.is_file():
            return err("flv player not found")
        return web.FileResponse(preview_mod.FLV_JS_PATH,
                                headers={"Cache-Control": "public, max-age=3600"})

    async def preview_flv(request):
        sid = request.match_info["shop_id"]
        if not SHOP_ID_RE.fullmatch(sid):
            return err("invalid shop_id")
        st = gw.shops.get(sid)
        if st is None or st.true_live:
            return err("flv preview unavailable for this shop", 409)
        resp = web.StreamResponse(headers={
            "Content-Type": "video/x-flv", "Cache-Control": "no-cache",
            "Connection": "keep-alive", "X-Accel-Buffering": "no",
        })
        try:
            async with gw.client.get(
                PREVIEW_FLV_URL,
                timeout=ClientTimeout(total=None, sock_connect=5, sock_read=None),
            ) as upstream:
                if upstream.status != 200:
                    return err("flv upstream unavailable", 502)
                await resp.prepare(request)
                async for chunk in upstream.content.iter_chunked(65536):
                    await resp.write(chunk)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        except Exception as exc:
            logger.warning("[%s] preview flv proxy failed: %s", sid, exc)
        return resp

    async def preview_flv_status(request):
        sid = request.match_info["shop_id"]
        if not SHOP_ID_RE.fullmatch(sid):
            return err("invalid shop_id")
        try:
            async with gw.client.get(PREVIEW_FLV_STATUS_URL,
                                     timeout=ClientTimeout(total=5)) as upstream:
                if upstream.status != 200:
                    return err("flv status unavailable", 502)
                d = await upstream.json()
            return web.json_response({
                "now": d.get("now"),
                "latest_video_recv_time": d.get("latest_video_recv_time"),
                "clients": d.get("clients"),
            })
        except Exception as exc:
            return err(f"flv status unavailable: {exc}", 502)

    async def preview_hls(request):
        sid = request.match_info["shop_id"]
        if not SHOP_ID_RE.fullmatch(sid):
            return err("invalid shop_id")
        path = request.match_info["path"]
        if ".." in path:
            return err("invalid hls path")
        url = f"http://{preview_mod.HLS_HOST}/live/preview_{sid}/{path}"
        try:
            async with gw.client.get(url, timeout=ClientTimeout(total=30)) as r:
                if r.status >= 400:
                    return err(f"preview stream unavailable: {r.status}")
                body = await r.read()
                return web.Response(body=body, status=200,
                                    content_type=r.headers.get("Content-Type", "application/octet-stream"),
                                    headers={"Cache-Control": "no-cache"})
        except Exception as exc:
            return err(f"preview stream unavailable: {exc}")

    async def preview_page(request):
        sid = request.match_info.get("shop_id") or request.query.get("shop_id") \
            or (next(iter(gw.shops), None) or DEFAULT_PREVIEW_SHOP)
        if not SHOP_ID_RE.fullmatch(sid):
            return err("invalid shop_id")
        return web.Response(text=preview_mod.render_preview_page(sid),
                            content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    # 测试页话术事件流：免鉴权只读，只转发白名单字段，不泄露凭据/回调地址/内部 payload
    async def preview_events(request):
        sid = request.match_info["shop_id"]
        if not SHOP_ID_RE.fullmatch(sid):
            return err("invalid shop_id")
        if sid not in gw.shops:
            return err("unknown shop", 404)
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream", "Cache-Control": "no-cache",
            "Connection": "keep-alive", "X-Accel-Buffering": "no",
        })
        await resp.prepare(request)
        queue = gw.subscribe_events(sid, maxsize=200)
        allow = {"event", "shop_id", "status", "text", "request_id", "sku_id", "ts",
                 "speaking", "relay_up", "is_true_live", "reason",
                 # 商品展示片段：测试页据此叠加播放编排端下发的 clip（只读，不含凭据）
                 "asset_id", "duration", "mode"}
        try:
            await resp.write(b"event: ready\ndata: {}\n\n")
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15)
                    if ev.get("shop_id") != sid:
                        continue
                    clean = {k: v for k, v in ev.items() if k in allow}
                    await resp.write(f"data: {json.dumps(clean, ensure_ascii=False)}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            gw.event_subscribers.discard(queue)
        return resp

    app.router.add_get("/preview/hls.min.js", preview_js)
    app.router.add_get("/preview/hls/{shop_id}/{path:.*}", preview_hls)
    app.router.add_get("/preview/flv.min.js", preview_flv_js)
    app.router.add_get("/preview/flv/status/{shop_id}", preview_flv_status)
    app.router.add_get("/preview/flv/{shop_id}", preview_flv)
    app.router.add_get("/preview/events/{shop_id}", preview_events)
    app.router.add_get("/preview/{shop_id}", preview_page)
    app.router.add_get("/preview", preview_page)

    async def _start_heartbeat(_app):
        asyncio.create_task(gw.heartbeat())

    app.on_startup.append(_start_heartbeat)
    return app, gw


def _extra_ports():
    raw = os.environ.get("LIVE_GATEWAY_EXTRA_PORTS", "")
    ports = []
    for part in raw.replace(",", " ").split():
        try:
            ports.append(int(part))
        except ValueError:
            logger.warning("invalid LIVE_GATEWAY_EXTRA_PORTS entry: %r", part)
    return ports


if __name__ == "__main__":
    port = int(os.environ.get("LIVE_GATEWAY_PORT", "8020"))
    extra_ports = _extra_ports()
    if BIND_HOST not in ("127.0.0.1", "::1") and not TOKEN:
        raise SystemExit("LIVE_GATEWAY_TOKEN must be set when LIVE_GATEWAY_BIND is not loopback")
    app, _gw = create_app()
    if extra_ports:
        async def _serve():
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            for p in [port] + extra_ports:
                site = web.TCPSite(runner, BIND_HOST, p)
                await site.start()
                logger.info("gateway listening on %s:%d allow_ips=%s trust_proxy=%s",
                            BIND_HOST, p, ALLOW_IPS_RAW or "unrestricted", TRUST_PROXY)
            await asyncio.Event().wait()

        try:
            asyncio.run(_serve())
        except KeyboardInterrupt:
            pass
    else:
        logger.info(
            "gateway listening on %s:%d allow_ips=%s trust_proxy=%s",
            BIND_HOST, port, ALLOW_IPS_RAW or "unrestricted", TRUST_PROXY,
        )
        web.run_app(app, host=BIND_HOST, port=port, access_log=None)
