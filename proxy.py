import asyncio
import json
import os
import time
from collections import deque

from aiohttp import web, ClientSession, ClientTimeout


PLAYER = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>数字人直播台</title>
<script src="https://cdn.jsdelivr.net/npm/flv.js@1.6.2/dist/flv.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js"></script>
<style>
:root{
  --bg:#0a0a0c;
  --surface:#121215;
  --surface-2:#17171b;
  --surface-3:#1d1d22;
  --line:rgba(255,255,255,.075);
  --line-2:rgba(255,255,255,.12);
  --txt:#f4f4f6;
  --dim:#a0a0aa;
  --dim2:#6d6d78;
  --brand:#ee4d2d;
  --brand-2:#ff7043;
  --brand-soft:rgba(238,77,45,.13);
  --ok:#2ecc8f;
  --warn:#f5a524;
  --bad:#ef4444;
  --r:16px;
  --r-sm:10px;
}
*{box-sizing:border-box}
html,body{height:100%}
body{
  margin:0;color:var(--txt);
  background:
    radial-gradient(820px 400px at 10% -10%,rgba(238,77,45,.07),transparent 62%),
    radial-gradient(700px 380px at 92% -6%,rgba(90,110,200,.055),transparent 62%),
    var(--bg);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Segoe UI",Roboto,sans-serif;
  font-size:14px;line-height:1.5;-webkit-font-smoothing:antialiased;
  overflow:hidden;
}
h1,h2,h3{margin:0;font-weight:600}
button{font-family:inherit;border:none;background:none;color:inherit;cursor:pointer}
input,textarea{font-family:inherit}

/* ══════════ 顶栏 ══════════ */
.top{
  height:68px;display:flex;align-items:center;justify-content:space-between;
  padding:0 26px;border-bottom:1px solid var(--line);
  background:linear-gradient(180deg,#131316,#0e0e11);
  position:relative;z-index:20;
}
.brand{display:flex;align-items:center;gap:13px}
.logo{
  width:36px;height:36px;border-radius:10px;flex:0 0 36px;
  background:linear-gradient(145deg,var(--brand-2),var(--brand));
  display:flex;align-items:center;justify-content:center;
  box-shadow:0 4px 14px rgba(238,77,45,.32);
}
.logo svg{width:20px;height:20px;color:#fff}
.brand-txt h1{font-size:16.5px;letter-spacing:.4px;line-height:1.2}
.brand-txt p{margin:2px 0 0;font-size:11.5px;color:var(--dim2);letter-spacing:.3px}
.live-tag{
  display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px;
  border-radius:7px;background:var(--brand-soft);border:1px solid rgba(238,77,45,.32);
  font-size:11.5px;font-weight:600;color:#ff8a6b;letter-spacing:.6px;margin-left:4px;
}
.live-tag .dot{width:6px;height:6px;border-radius:50%;background:var(--brand-2);animation:beat 2s ease-in-out infinite}
.live-tag.off{background:rgba(255,255,255,.045);border-color:var(--line);color:#8a8a94}
.live-tag.off .dot{background:#63636d;animation:none;box-shadow:none}
@keyframes beat{0%,100%{opacity:1;box-shadow:0 0 0 0 rgba(255,112,67,.6)}50%{opacity:.65;box-shadow:0 0 0 5px rgba(255,112,67,0)}}

.metrics{display:flex;align-items:center;gap:10px}
.metric{
  display:flex;align-items:center;gap:7px;height:44px;padding:0 14px;
  border-radius:11px;background:rgba(255,255,255,.035);border:1px solid var(--line);
}
.metric .ic{width:16px;height:16px;color:var(--dim2);flex:0 0 16px}
.metric label{font-size:11.5px;color:var(--dim2);letter-spacing:.4px}
.metric .kv{display:flex;align-items:baseline;gap:6px}
.metric b{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums;letter-spacing:.2px;line-height:1}
.metric b.ok{color:var(--ok)} .metric b.warn{color:var(--warn)} .metric b.bad{color:var(--bad)}
.metric.primary{background:rgba(238,77,45,.08);border-color:rgba(238,77,45,.22)}
.metric.primary .ic{color:var(--brand-2)}

/* 顶栏操作按钮 */
.hbtn{
  display:inline-flex;align-items:center;justify-content:center;gap:7px;
  height:44px;padding:0 14px;border-radius:11px;cursor:pointer;
  background:rgba(255,255,255,.035);border:1px solid var(--line);
  color:var(--dim);font-size:12.5px;font-weight:500;transition:.15s;white-space:nowrap;
}
.hbtn:hover{background:#22222a;color:#fff;border-color:var(--line-2)}
.hbtn svg{width:16px;height:16px;flex:0 0 16px}
.hbtn.on{background:rgba(238,77,45,.13);border-color:rgba(238,77,45,.36);color:#ff8a6b}
.hbtn.mute{background:rgba(245,184,61,.11);border-color:rgba(245,184,61,.36);color:var(--warn)}
.hbtn.mute svg{animation:pulse 1.9s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}

/* ══════════ 布局 ══════════ */
main{
  height:calc(100% - 68px);padding:12px;
  display:grid;grid-template-columns:5fr 3fr 2fr;
  gap:12px;align-items:stretch;
}

/* ── 满屏（剧场）模式：画面独占整屏，侧栏隐藏 ── */
body.theater header.top,
body.theater .col-mid,
body.theater .col-side{display:none!important}
body.theater main{grid-template-columns:1fr;height:100vh;padding:0;gap:0}
body.theater .col-stage{gap:0}
body.theater .stage{border:0;border-radius:0;box-shadow:none}
body.theater .stage-bar{display:none}
body.theater .screen::after{background:radial-gradient(82% 74% at 50% 50%,transparent 58%,rgba(0,0,0,.42) 100%)}
body.theater .screen.fill video{width:auto;height:100%;max-width:100%;max-height:100%;object-fit:contain}

/* ══════════ 左：直播舞台 ══════════ */
.col-stage{display:flex;flex-direction:column;gap:12px;min-height:0}
.stage{
  flex:1;min-height:0;display:flex;flex-direction:column;
  background:var(--surface);border:1px solid var(--line);border-radius:var(--r);
  overflow:hidden;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.045),0 10px 30px -18px rgba(0,0,0,.9);
}
.stage-bar{
  height:36px;flex:0 0 36px;display:flex;align-items:center;justify-content:space-between;
  padding:0 14px;border-bottom:1px solid var(--line);background:var(--surface-2);
}
.stage-bar .left{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--dim)}
.stage-bar .left svg{width:15px;height:15px;color:var(--brand-2)}
.stage-bar .right{font-size:11.5px;color:var(--dim2);font-variant-numeric:tabular-nums}

.screen{
  flex:1;min-height:0;position:relative;overflow:hidden;
  display:flex;align-items:center;justify-content:center;
  background:
    radial-gradient(118% 96% at 50% 42%,#202329 0%,#111318 54%,#08090b 100%);
}
/* 画面模糊铺底：把竖屏视频两侧的黑边填满 */
.bgc{
  position:absolute;inset:0;width:100%;height:100%;z-index:0;
  filter:blur(72px) brightness(.62) saturate(1.1);
  transform:scale(1.2);opacity:.72;
}
.screen.idle .bgc{display:none}
.screen::after{
  content:"";position:absolute;inset:0;z-index:1;pointer-events:none;
  background:
    linear-gradient(90deg,rgba(0,0,0,.34) 0%,rgba(0,0,0,0) 20%,rgba(0,0,0,0) 80%,rgba(0,0,0,.34) 100%),
    radial-gradient(80% 72% at 50% 50%,transparent 52%,rgba(0,0,0,.38) 100%);
}
.screen video{position:relative;z-index:2;max-width:100%;max-height:100%;object-fit:contain;display:block}
/* ── 产品展示卡：拿起→展示→放下 三段动画 ── */
.prod-card{
  position:absolute;z-index:6;right:16px;bottom:70px;width:168px;
  background:linear-gradient(155deg,rgba(28,31,42,.96),rgba(16,18,26,.96));
  border:1px solid rgba(139,131,255,.5);border-radius:14px;padding:12px 12px 11px;
  box-shadow:0 16px 44px rgba(0,0,0,.55),0 0 0 1px rgba(255,255,255,.04) inset;
  opacity:0;transform:translateY(28px) scale(.82);pointer-events:none;
  transition:opacity .38s ease,transform .5s cubic-bezier(.18,.9,.3,1.3);
  backdrop-filter:blur(10px);
}
.prod-card.show{opacity:1;transform:translateY(0) scale(1)}       /* 展示 */
.prod-card.hold{transform:translateY(-4px) scale(1.04)}           /* 拿起举起的微动 */
.prod-card.gone{opacity:0;transform:translateY(20px) scale(.7)}    /* 放下 */
.prod-card .pc-top{display:flex;align-items:center;gap:9px;margin-bottom:9px}
.prod-card .pc-ic{width:38px;height:38px;flex:0 0 38px;border-radius:9px;
  background:linear-gradient(135deg,rgba(106,92,255,.28),rgba(139,92,246,.16));
  border:1px solid rgba(139,131,255,.35);display:flex;align-items:center;justify-content:center}
.prod-card .pc-ic svg{width:22px;height:22px;stroke:#b9b2ff;fill:none;stroke-width:1.7;
  stroke-linecap:round;stroke-linejoin:round}
.prod-card .pc-no{font-size:10px;letter-spacing:1px;color:#8b83ff;font-weight:800}
.prod-card .pc-zh{font-size:13px;color:#fff;font-weight:750;line-height:1.25;margin-top:2px}
.prod-card .pc-en{font-size:9.5px;color:#8b90a6;line-height:1.2;margin-top:1px}
.prod-card .pc-price{display:flex;align-items:baseline;gap:6px;padding-top:8px;
  border-top:1px solid rgba(255,255,255,.08)}
.prod-card .pc-now{font-size:19px;color:#ff5d6c;font-weight:850;font-variant-numeric:tabular-nums}
.prod-card .pc-was{font-size:10px;color:#6b7086;text-decoration:line-through}
.prod-card .pc-tag{margin-left:auto;font-size:9px;color:#ffd36b;background:rgba(255,211,107,.12);
  padding:2px 6px;border-radius:5px;font-weight:700}
.prod-card .pc-live{display:flex;align-items:center;gap:5px;font-size:9px;color:#ff6b7a;margin-bottom:7px;font-weight:700}
.prod-card .pc-live i{width:6px;height:6px;border-radius:50%;background:#ff4d5e;
  box-shadow:0 0 0 0 rgba(255,77,94,.6);animation:pcpulse 1.6s infinite}
@keyframes pcpulse{0%{box-shadow:0 0 0 0 rgba(255,77,94,.55)}70%{box-shadow:0 0 0 7px rgba(255,77,94,0)}100%{box-shadow:0 0 0 0 rgba(255,77,94,0)}}
/* 裁切填满：竖屏画面放大到无黑边（会裁掉上下） */
.screen.fill video{width:100%;height:100%;max-width:none;max-height:none;object-fit:cover}
.screen.idle video{opacity:0}
/* 画面底部操作浮层 */
.stage-dock{
  position:absolute;left:0;right:0;bottom:0;z-index:5;
  display:flex;flex-direction:column;gap:9px;padding:34px 14px 14px;
  background:linear-gradient(180deg,rgba(7,7,9,0) 0%,rgba(7,7,9,.72) 46%,rgba(7,7,9,.9) 100%);
  opacity:1;transition:.2s;
}
.screen.idle .stage-dock{opacity:.9}
.dock-pills{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.dock-row{display:flex;gap:9px}
.exit-full{
  display:none;position:absolute;right:14px;top:12px;z-index:9;
  height:32px;padding:0 13px;border-radius:9px;cursor:pointer;
  background:rgba(10,10,12,.8);border:1px solid rgba(255,255,255,.15);color:#d8d8de;
  font-size:12px;align-items:center;gap:6px;backdrop-filter:blur(10px);
}
.exit-full:hover{background:rgba(238,77,45,.92);color:#fff;border-color:transparent}
body.theater .exit-full{display:inline-flex}
.placeholder{
  position:absolute;inset:0;z-index:1;
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;
  pointer-events:none;padding:24px;text-align:center;
}
.screen:not(.idle) .placeholder{display:none}
.placeholder .ring{
  width:64px;height:64px;border-radius:50%;
  border:1px dashed rgba(255,255,255,.14);
  display:flex;align-items:center;justify-content:center;
  background:rgba(255,255,255,.02);
}
.placeholder .ring svg{width:26px;height:26px;color:var(--dim2)}
.placeholder b{font-size:13.5px;color:var(--dim);font-weight:500;letter-spacing:.5px}
.placeholder em{font-size:11.5px;color:#5a5a63;font-style:normal;line-height:1.7;max-width:230px}

.lat-chip{
  position:absolute;left:12px;top:12px;z-index:3;
  display:flex;align-items:center;gap:7px;height:28px;padding:0 11px;border-radius:8px;
  background:rgba(10,10,12,.78);backdrop-filter:blur(10px);
  border:1px solid rgba(255,255,255,.09);
  font-size:12px;color:#d8d8de;font-variant-numeric:tabular-nums;
}
.lat-chip .dot{width:6px;height:6px;border-radius:50%;background:var(--ok);box-shadow:0 0 7px currentColor;color:var(--ok)}
.lat-chip.warn .dot{background:var(--warn);color:var(--warn)}
.lat-chip.bad .dot{background:var(--bad);color:var(--bad)}

.stage-foot{
  flex:0 0 auto;padding:10px 14px;border-top:1px solid var(--line);background:var(--surface-2);
  display:flex;align-items:center;gap:8px;flex-wrap:wrap;
}
.pill{
  display:inline-flex;align-items:center;gap:6px;height:24px;padding:0 9px;border-radius:6px;
  background:rgba(255,255,255,.045);border:1px solid var(--line);
  font-size:11.5px;color:var(--dim);white-space:nowrap;
}
.pill b{color:#d0d0d8;font-weight:500}
.pill svg{width:13px;height:13px;color:var(--dim2)}

/* 单条快发（浮在画面底部） */
.quick{display:flex;gap:9px;flex:1;min-width:0}
.quick input{
  flex:1;min-width:0;height:44px;padding:0 14px;
  background:rgba(16,16,20,.74);backdrop-filter:blur(16px);
  border:1px solid rgba(255,255,255,.15);border-radius:11px;
  color:var(--txt);font-size:13.5px;outline:none;transition:.16s;
}
.quick input::placeholder{color:#8b8b96}
.quick input:focus{border-color:rgba(238,77,45,.6);background:rgba(22,22,26,.9);box-shadow:0 0 0 3px rgba(238,77,45,.14)}
.quick .btn{height:44px}
.dock-pills .pill{background:rgba(16,16,20,.6);backdrop-filter:blur(12px);border-color:rgba(255,255,255,.13)}
.pill-act{cursor:pointer;transition:.15s;color:#cfcfd8}
.pill-act:hover{background:rgba(238,77,45,.16);border-color:rgba(238,77,45,.4);color:#ff9b7d}
.pill-act svg{color:inherit}
.pill-act.mute{color:var(--warn);border-color:rgba(245,184,61,.42);background:rgba(245,184,61,.1)}

/* ══════════ 按钮 ══════════ */
.btn{
  display:inline-flex;align-items:center;justify-content:center;gap:7px;
  height:40px;padding:0 16px;border-radius:11px;
  background:var(--surface-3);border:1px solid var(--line);color:var(--txt);
  font-size:13px;font-weight:500;transition:.15s;white-space:nowrap;
}
.btn:hover:not(:disabled){background:#26262c;border-color:var(--line-2)}
.btn:active:not(:disabled){transform:translateY(1px)}
.btn:disabled{opacity:.32;cursor:not-allowed}
.btn svg{width:16px;height:16px;flex:0 0 16px}
.btn.brand{
  background:linear-gradient(145deg,var(--brand-2),var(--brand));
  border-color:transparent;color:#fff;font-weight:600;
  box-shadow:0 3px 14px rgba(238,77,45,.28);
}
.btn.brand:hover:not(:disabled){filter:brightness(1.08)}
.btn.brand:disabled{background:#3a2320;box-shadow:none;color:#a58a84}
.btn.icon{width:46px;height:46px;padding:0;flex:0 0 46px;border-radius:12px}
.btn.ghost{background:transparent;color:var(--dim)}
.btn.ghost:hover:not(:disabled){background:rgba(255,255,255,.05);color:var(--txt)}

/* ══════════ 中：编排 ══════════ */
.col-mid{display:flex;flex-direction:column;min-height:0}
.card{
  display:flex;flex-direction:column;min-height:0;
  background:var(--surface);border:1px solid var(--line);border-radius:var(--r);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.045),0 10px 30px -18px rgba(0,0,0,.9);
}
.card-head{
  flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;
  padding:16px 18px 12px;
}
.card-head h2{font-size:14.5px;letter-spacing:.3px;display:flex;align-items:center;gap:8px}
.card-head h2 svg{width:17px;height:17px;color:var(--brand-2)}
.count{font-size:11.5px;color:var(--dim2);font-variant-numeric:tabular-nums;
  background:rgba(255,255,255,.05);padding:3px 8px;border-radius:6px}

.tpl-row{
  flex:0 0 auto;display:flex;gap:7px;padding:0 18px 12px;flex-wrap:wrap;
}
.chip{
  height:28px;padding:0 11px;border-radius:7px;
  background:rgba(255,255,255,.04);border:1px solid var(--line);
  font-size:12px;color:var(--dim);transition:.15s;
}
.chip:hover{background:var(--brand-soft);border-color:rgba(238,77,45,.4);color:#ff9274}

.editor-wrap{flex:1;min-height:0;padding:0 18px;display:flex}
textarea#script{
  flex:1;width:100%;resize:none;min-height:150px;
  background:#0d0d10;border:1px solid var(--line);border-radius:12px;
  padding:14px 15px;color:var(--txt);font-size:13.5px;line-height:1.85;
  font-family:ui-monospace,"SF Mono",Menlo,Consolas,"PingFang SC",monospace;
  outline:none;transition:.16s;
}
textarea#script::placeholder{color:#5c5c66;line-height:1.9}
textarea#script:focus{border-color:rgba(238,77,45,.5);box-shadow:0 0 0 3px rgba(238,77,45,.08)}
textarea#script::-webkit-scrollbar{width:8px}
textarea#script::-webkit-scrollbar-thumb{background:#2c2c33;border-radius:99px}

.editor-meta{
  flex:0 0 auto;display:flex;align-items:center;gap:7px;
  padding:9px 18px 0;font-size:11.5px;color:var(--dim2);
}
.editor-meta b{color:var(--dim);font-weight:500;font-variant-numeric:tabular-nums}
.editor-meta .sep{color:#33333b}

.params{
  flex:0 0 auto;display:flex;align-items:center;gap:16px;flex-wrap:wrap;
  padding:14px 18px 12px;font-size:12.5px;color:var(--dim);
}
.field{display:flex;align-items:center;gap:7px}
.field input[type=number]{
  width:66px;height:34px;text-align:center;
  background:#0d0d10;border:1px solid var(--line);border-radius:9px;
  color:var(--txt);font-size:13px;outline:none;font-variant-numeric:tabular-nums;transition:.15s;
}
.field input[type=number]:focus{border-color:rgba(238,77,45,.5)}
.field .unit{color:var(--dim2);font-size:12px}
.switch{display:flex;align-items:center;gap:8px;cursor:pointer;user-select:none;color:var(--dim)}
.switch input{position:absolute;opacity:0;pointer-events:none}
.switch .track{
  width:36px;height:20px;border-radius:99px;background:#2a2a31;
  position:relative;transition:.18s;flex:0 0 36px;
}
.switch .track::after{
  content:"";position:absolute;top:3px;left:3px;width:14px;height:14px;border-radius:50%;
  background:#8b8b95;transition:.18s;
}
.switch input:checked+.track{background:rgba(238,77,45,.85)}
.switch input:checked+.track::after{transform:translateX(16px);background:#fff}

.actions{
  flex:0 0 auto;display:grid;grid-template-columns:1.15fr 1fr 1fr .85fr;gap:7px;padding:0 18px 14px;
}
.actions .btn{padding:0 10px;font-size:12.5px;gap:5px}

.status-strip{
  flex:0 0 auto;margin:0 18px 18px;padding:14px 16px 15px;border-radius:13px;
  background:#0c0c0f;border:1px solid var(--line);
  display:flex;flex-direction:column;gap:10px;transition:.2s;
}
.status-strip.on{border-color:rgba(238,77,45,.32);background:rgba(238,77,45,.045)}
.status-top{display:flex;align-items:center;justify-content:space-between;gap:12px}
.status-label{font-size:11.5px;color:var(--dim);flex:0 0 auto;display:flex;align-items:center;gap:7px;letter-spacing:.3px}
.status-label .led{width:6px;height:6px;border-radius:50%;background:#3a3a42;transition:.2s}
.status-strip.on .status-label .led{background:var(--brand-2);box-shadow:0 0 8px var(--brand-2);animation:beat 1.8s infinite}
.status-strip.on .status-label{color:#ff9b7d}
.status-num{font-size:11.5px;color:var(--dim2);font-variant-numeric:tabular-nums;flex:0 0 auto}
.status-num b{color:var(--dim);font-weight:600}
.status-text{
  font-size:13.5px;color:#d6d6dd;line-height:1.55;min-height:21px;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}
.status-text.muted{color:#5c5c66;font-size:12.5px}
.bar{height:4px;border-radius:99px;background:#1e1e25;overflow:hidden}
.bar i{display:block;height:100%;width:0;border-radius:99px;
  background:linear-gradient(90deg,var(--brand),var(--brand-2));transition:width .3s ease}
.hint{flex:0 0 auto;padding:0 18px 16px;margin:0;font-size:11.5px;color:var(--dim2);line-height:1.65}
kbd{
  display:inline-block;background:#1e1e24;border:1px solid var(--line-2);border-bottom-width:2px;
  border-radius:5px;padding:1px 6px;font-size:10.5px;font-family:inherit;color:var(--dim);
}

/* ══════════ 右：实时动态 ══════════ */
.col-side{display:flex;flex-direction:column;min-height:0}
.log-head{
  flex:0 0 auto;display:flex;align-items:center;justify-content:space-between;
  padding:16px 16px 12px;
}
.log-head h2{font-size:14.5px;display:flex;align-items:center;gap:8px}
.log-head h2 svg{width:17px;height:17px;color:var(--brand-2)}
.log-list{
  flex:1;min-height:0;overflow-y:auto;list-style:none;margin:0;
  padding:0 12px 14px;display:flex;flex-direction:column;gap:7px;
}
.log-list::-webkit-scrollbar{width:7px}
.log-list::-webkit-scrollbar-thumb{background:#2a2a32;border-radius:99px}
.log-list li{
  padding:10px 12px;border-radius:10px;background:var(--surface-2);
  border:1px solid transparent;border-left:2px solid var(--brand);
  animation:in .22s ease;
}
@keyframes in{from{opacity:0;transform:translateY(-5px)}to{opacity:1;transform:none}}
.log-list li.fail{border-left-color:var(--warn);background:rgba(245,165,36,.07)}
.log-list .meta{display:flex;align-items:center;justify-content:space-between;margin-bottom:4px}
.log-list .t{font-size:10.5px;color:var(--dim2);font-variant-numeric:tabular-nums;letter-spacing:.4px}
.log-list .tag{font-size:10px;padding:1px 6px;border-radius:4px;background:rgba(46,204,143,.12);color:#5fd7a8}
.log-list li.fail .tag{background:rgba(245,165,36,.14);color:#f0b95e}
.log-list .c{font-size:12.5px;color:#cfcfd6;line-height:1.55;word-break:break-word}
.log-empty{
  flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:9px;color:var(--dim2);font-size:12.5px;padding:20px;text-align:center;
  margin:0 12px 14px;border:1px dashed rgba(255,255,255,.075);border-radius:12px;
}
.log-empty svg{width:32px;height:32px;opacity:.28;margin-bottom:2px}
.log-empty em{font-style:normal;font-size:11.5px;color:#55555e;line-height:1.7;max-width:190px}

.summary{
  flex:0 0 auto;display:grid;grid-template-columns:1fr 1fr 1fr;gap:1px;
  margin:0 12px 12px;border-radius:10px;overflow:hidden;background:rgba(255,255,255,.055);
}
.sitem{background:var(--surface-2);padding:10px 6px;text-align:center}
.sitem span{display:block;font-size:10.5px;color:var(--dim2);margin-bottom:4px;letter-spacing:.3px}
.sitem b{font-size:14px;font-weight:600;font-variant-numeric:tabular-nums;color:#dcdce3}

/* ══════════ 响应式 ══════════ */
@media (max-width:1400px){
  main{grid-template-columns:5fr 3fr 2fr;gap:12px;padding:12px}
  .metric{padding:0 16px}
}
@media (max-width:1180px){
  body{overflow:auto}
  main{grid-template-columns:360px 1fr;height:auto;min-height:calc(100% - 68px)}
  .col-side{grid-column:1/-1;height:300px}
  .stage{height:640px}
}
@media (max-width:820px){
  main{grid-template-columns:1fr}
  .stage{height:520px}
  .metrics .metric:nth-child(3){display:none}
  .top{padding:0 16px}
}
</style>
</head>
<body>

<header class="top">
  <div class="brand">
    <div class="logo">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v6"/><circle cx="12" cy="14" r="7"/><path d="M12 11v3l2 1.5"/></svg>
    </div>
    <div class="brand-txt">
      <h1>数字人直播台</h1>
      <p>Shopee 直播间 · 实时弹幕驱动</p>
    </div>
    <span class="live-tag" id="liveTag"><span class="dot"></span><span id="liveTxt">LIVE</span></span>
  </div>
  <div class="metrics">
    <div class="metric primary">
      <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v6"/><circle cx="12" cy="14" r="7"/><path d="M12 11v3l2 1.5"/></svg>
      <span class="kv"><label>延迟</label><b id="mLat">--</b></span>
    </div>
    <div class="metric">
      <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="2.6"/></svg>
      <span class="kv"><label>观看</label><b id="mCli">--</b></span>
    </div>
    <div class="metric">
      <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V10M10 20V4M16 20v-7M22 20v-3"/></svg>
      <span class="kv"><label>状态</label><b id="mSt">连接中</b></span>
    </div>
    <button class="hbtn mute" id="btnSound" onclick="toggleSound()" title="浏览器禁止自动播放声音，需手动开启一次">
      <svg id="icoSound" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H2v6h4l5 4V5Z"/><path d="m22 9-6 6M16 9l6 6"/></svg>
      <span id="soundTxt">开启声音</span>
    </button>
    <button class="hbtn" id="btnFit" onclick="toggleFit()" title="放大填满：裁掉两侧黑边放大画面，源分辨率低时会变糊">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3M16 3h3a2 2 0 0 1 2 2v3M8 21H5a2 2 0 0 1-2-2v-3M16 21h3a2 2 0 0 0 2-2v-3"/></svg>
      <span>放大填满</span>
    </button>
    <button class="hbtn" id="btnFull" onclick="toggleFull()" title="满屏观看（隐藏两侧面板，Esc 退出）">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9V5a2 2 0 0 1 2-2h4M21 9V5a2 2 0 0 0-2-2h-4M3 15v4a2 2 0 0 0 2 2h4M21 15v4a2 2 0 0 1-2 2h-4"/></svg>
      <span>满屏</span>
    </button>
  </div>
</header>

<main>
  <!-- ═══ 左：直播舞台 ═══ -->
  <section class="col-stage">
    <div class="stage">
      <div class="stage-bar">
        <div class="left">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="14" rx="2"/><path d="M8 22h8M12 18v4"/></svg>
          <span>直播画面</span>
        </div>
        <div class="right" id="resInfo">未连接</div>
      </div>
      <div class="screen idle" id="screen">
        <canvas class="bgc" id="bgc" width="180" height="320"></canvas>
        <video id="v" autoplay muted playsinline></video>
        <div class="placeholder">
          <div class="ring">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m22 8-6 4 6 4V8Z"/><rect x="2" y="6" width="14" height="12" rx="2"/></svg>
          </div>
          <b>等待推流信号</b>
          <em>推流启动后画面自动出现</em>
        </div>
        <div class="lat-chip" id="latChip"><span class="dot"></span><span id="latText">连接中…</span></div>
        <button class="exit-full" onclick="toggleFull()">✕ 退出满屏</button>

        <!-- 产品展示卡：拿起→展示→放下 -->
        <div class="prod-card" id="prodCard">
          <div class="pc-live"><i></i>链接已上架</div>
          <div class="pc-top">
            <div class="pc-ic"><svg viewBox="0 0 24 24" id="pcIcon"></svg></div>
            <div><div class="pc-no" id="pcNo">LINK 1</div><div class="pc-zh" id="pcZh">—</div><div class="pc-en" id="pcEn">—</div></div>
          </div>
          <div class="pc-price"><span class="pc-now" id="pcNow">—</span><span class="pc-was" id="pcWas">—</span><span class="pc-tag">限时5折</span></div>
        </div>
        <!-- 画面内浮层：状态 + 单条快发 -->
        <div class="stage-dock">
          <div class="dock-pills">
            <button type="button" class="pill pill-act" id="dockSound" onclick="toggleSound()" title="点一下切换声音">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H2v6h4l5 4V5Z"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/></svg>
              <span id="dockSoundTxt">有声音</span>
            </button>
            <span class="pill">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.6-6 8-6s8 2 8 6"/></svg>
              主播 <b>__NAME__</b>
            </span>
            <span class="pill">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2a3 3 0 0 1 3 3v6a3 3 0 0 1-6 0V5a3 3 0 0 1 3-3Z"/><path d="M19 10v1a7 7 0 0 1-14 0v-1M12 19v3"/></svg>
              音色 <b>__VOICE__</b>
            </span>
            <span class="pill">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 3 14h8l-1 8 10-12h-8l1-8Z"/></svg>
              待机 <b>__IDLE__</b>
            </span>
          </div>
          <form class="quick" onsubmit="return quickSend(event)">
            <input id="quickInput" autocomplete="off" placeholder="单条弹幕，输入后按回车立即发送">
            <button type="submit" class="btn brand" style="padding:0 20px" title="立即发送这一条">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></svg>
              发送
            </button>
          </form>
        </div>
      </div>
    </div>
  </section>

  <!-- ═══ 中：弹幕编排 ═══ -->
  <section class="col-mid">
    <div class="card" style="flex:1">
      <div class="card-head">
        <h2>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2Z"/></svg>
          弹幕编排
        </h2>
        <span class="count" id="lineCount">0 条</span>
      </div>

      <div class="tpl-row">
        <button class="chip" onclick="tpl('welcome')">开场欢迎</button>
        <button class="chip" onclick="tpl('sell')">产品卖点</button>
        <button class="chip" onclick="tpl('urge')">催单话术</button>
        <button class="chip" onclick="tpl('ask')">观众提问</button>
        <button class="chip" onclick="tpl('close')">收尾引导</button>
      </div>

      <div class="editor-wrap">
        <textarea id="script" spellcheck="false" placeholder="每行一条，按顺序自动发送&#10;&#10;行尾写 || 4 表示这条之后停 4 秒再发下一条&#10;&#10;欢迎来到直播间，我是主播小雅&#10;这款手机多少钱？ || 4"></textarea>
      </div>

      <div class="editor-meta">
        <span>共 <b id="metaLines">0</b> 条</span>
        <span class="sep">·</span>
        <span>预计 <b id="metaDur">0</b> 秒发完</span>
        <span class="sep">·</span>
        <span>行尾 <b>|| 数字</b> 可单条指定间隔</span>
      </div>

      <div class="params">
        <div class="field">
          <span>基础间隔</span>
          <input id="gap" type="number" value="1.0" min="0.3" step="0.1">
          <span class="unit">秒</span>
        </div>
        <div class="field">
          <span>随机抖动</span>
          <span class="unit">±</span>
          <input id="jitter" type="number" value="0.8" min="0" step="0.1">
          <span class="unit">秒</span>
        </div>
        <label class="switch">
          <input id="interrupt" type="checkbox" checked>
          <span class="track"></span>
          <span>打断当前话术</span>
        </label>
      </div>

      <div class="actions">
        <button class="btn brand" id="btnStart" onclick="startQueue()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/></svg>
          开始发送
        </button>
        <button class="btn" id="btnPause" onclick="togglePause()" disabled>
          <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>
          暂停
        </button>
        <button class="btn" id="btnStop" onclick="stopQueue()" disabled>
          <svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
          停止
        </button>
        <button class="btn ghost" onclick="clearAll()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/><path d="M10 11v5M14 11v5"/></svg>
          清空
        </button>
      </div>

      <div class="status-strip" id="strip">
        <div class="status-top">
          <span class="status-label"><span class="led"></span><span id="stLabel">待开始</span></span>
          <span class="status-num"><b id="stNum">0 / 0</b> · <span id="stPct">0%</span></span>
        </div>
        <div class="status-text muted" id="stText">填入弹幕后点击开始</div>
        <div class="bar"><i id="bar"></i></div>
      </div>

      <p class="hint">按 <kbd>Ctrl</kbd> + <kbd>Enter</kbd> 快速开始 · 编排内容自动保存在本浏览器</p>
    </div>
  </section>

  <!-- ═══ 右：实时动态 ═══ -->
  <section class="col-side">
    <div class="card" style="flex:1">
      <div class="log-head">
        <h2>
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/></svg>
          实时动态
        </h2>
        <span class="count" id="logCount">0</span>
      </div>
      <ul class="log-list" id="log"></ul>
      <div class="log-empty" id="logEmpty">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2Z"/></svg>
        <span>还没有发送记录</span>
        <em>发送弹幕后，这里会按时间倒序显示</em>
      </div>
      <div class="summary">
        <div class="sitem"><span>已发送</span><b id="sumCount">0</b></div>
        <div class="sitem"><span>本场用时</span><b id="sumDur">0s</b></div>
        <div class="sitem"><span>平均间隔</span><b id="sumAvg">--</b></div>
      </div>
    </div>
  </section>
</main>

<script>
/* ══════════ 播放器 ══════════ */
const $ = id => document.getElementById(id);
const v = document.getElementById('v');
const screenEl = document.getElementById('screen');
let player = null, hls = null, mode = '';
let wantSound = false;            // 用户"想要声音"的意图，与 video.muted 解耦
let _retryTimer = null, _retryCount = 0;

const ICON_SND_ON  = '<path d="M11 5 6 9H2v6h4l5 4V5Z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.7 5.3a9 9 0 0 1 0 13.4"/>';
const ICON_SND_OFF = '<path d="M11 5 6 9H2v6h4l5 4V5Z"/><path d="m22 9-6 6M16 9l6 6"/>';

function paintSound(){
  const on = !v.muted && v.volume > 0;
  const b = $('btnSound');
  if (!b) return;
  $('icoSound').innerHTML = on ? ICON_SND_ON : ICON_SND_OFF;
  $('soundTxt').textContent = on ? '声音已开' : '开启声音';
  b.classList.toggle('mute', !on);
  b.classList.toggle('on', on);
  const d = $('dockSound');
  if (d){
    d.classList.toggle('mute', !on);
    $('dockSoundTxt').textContent = on ? '有声音' : '已静音';
  }
}

/* 把"想要声音"的意图压回元素；重连、重建通道、被浏览器重置后都要再调一次 */
function applySound(){
  if (wantSound){
    if (v.muted) v.muted = false;
    if (v.volume < 1) v.volume = 1;
  } else if (!v.muted){
    v.muted = true;
  }
  paintSound();
}

function ensurePlaying(){
  applySound();
  if (v.paused) v.play().catch(() => {});
}

function setSound(on){
  wantSound = !!on;
  applySound();
  if (wantSound && v.paused) v.play().catch(() => {});
  try { localStorage.setItem('lt_sound', wantSound ? '1' : '0'); } catch(e){}
}
function toggleSound(){ setSound(!wantSound); }

/* 元素状态被外部改掉（静音策略、媒体重建、切后台回来）时立刻纠正 */
['loadeddata','playing','pause','emptied','waiting','volumechange'].forEach(ev =>
  v.addEventListener(ev, () => { if (wantSound && (v.muted || v.volume === 0)) applySound(); })
);

const bgc = document.getElementById('bgc');
const bctx = bgc.getContext('2d');

/* 背景铺底：等比裁切铺满整块画布（不变形） */
function paintBg(){
  const vw = v.videoWidth, vh = v.videoHeight;
  if (!vw || !vh || screenEl.classList.contains('idle')) return;
  const r = screenEl.getBoundingClientRect();
  const cw = Math.max(2, Math.round(r.width / 2.5));
  const ch = Math.max(2, Math.round(r.height / 2.5));
  if (bgc.width !== cw || bgc.height !== ch){ bgc.width = cw; bgc.height = ch; }
  const sc = Math.max(cw / vw, ch / vh);
  const dw = vw * sc, dh = vh * sc;
  try { bctx.drawImage(v, (cw - dw) / 2, (ch - dh) / 2, dw, dh); } catch (e) {}
}
setInterval(paintBg, 400);

function markReady(){
  _retryCount = 0;
  screenEl.classList.remove('idle');
  const w = v.videoWidth, h = v.videoHeight;
  const el = document.getElementById('resInfo');
  if (el) el.textContent = w ? (w + ' × ' + h) : '未连接';
  applySound();
}
v.addEventListener('loadeddata', markReady);
v.addEventListener('playing', markReady);

/* ── 通道管理：断流自动重建，声音意图全程保持 ── */
function teardown(){
  try { if (player){ player.pause(); player.unload(); player.detachMediaElement(); player.destroy(); } } catch(e){}
  player = null; window.__flvPlayer = null;
  try { if (hls){ hls.destroy(); } } catch(e){}
  hls = null; window.__hls = null;
}

function recoverPlayback(){
  teardown();
  _retryCount++;
  screenEl.classList.add('idle');
  /* HLS 备用链路不可靠：LiveTalking 推的是 VP8，经 RTSP 中途接入拿不到关键帧，
     转码出来的 HLS 一直丢帧花屏。这里始终重建 FLV 主通道，重试间隔自动递增。 */
  startFlv();
  setTimeout(ensurePlaying, 700);
}

function scheduleRecover(){
  if (_retryTimer) return;
  const wait = Math.min(8000, 700 * Math.max(1, _retryCount));
  _retryTimer = setTimeout(() => { _retryTimer = null; recoverPlayback(); }, wait);
}

function startFlv(){
  if (!window.flvjs || !flvjs.isSupported()) { startHls(); return; }
  try {
    player = flvjs.createPlayer(
      { type:'flv', url:'/flv/live/stream', isLive:true, hasAudio:true, hasVideo:true },
      { enableStashBuffer:false, stashInitialSize:128, lazyLoad:false, enableWorker:false,
        fixAudioTimestampGap:true, autoCleanupSourceBuffer:true }
    );
    player.attachMediaElement(v);
    player.load();
    window.__flvPlayer = player;
    mode = 'HTTP-FLV';
    player.on(flvjs.Events.ERROR, scheduleRecover);
    ensurePlaying();
  } catch (e) {
    scheduleRecover();
  }
}

function startHls() {
  if (hls || !window.Hls) return;
  hls = new window.Hls({ lowLatencyMode:true, backBufferLength:5, liveSyncDurationCount:1, maxLiveSyncPlaybackRate:2 });
  hls.loadSource('/live/h264/index.m3u8');
  hls.attachMedia(v);
  hls.on(window.Hls.Events.MANIFEST_PARSED, ensurePlaying);
  hls.on(window.Hls.Events.ERROR, (evt, data) => { if (data && data.fatal) scheduleRecover(); });
  window.__hls = hls;
  mode = 'HLS 备用';
}

startFlv();

/* ══════════ 状态轮询 ══════════ */
async function pollStatus() {
  try {
    const s = await (await fetch('/flv/status')).json();
    const mLat = document.getElementById('mLat');
    const mCli = document.getElementById('mCli');
    const mSt  = document.getElementById('mSt');
    const chip = document.getElementById('latChip');
    const chipTxt = document.getElementById('latText');

    mCli.textContent = s.clients != null ? s.clients : '--';

    let lat = null, age = 0, ahead = 0;
    if (hls && !player) {
      lat = hls.latency;
    } else if (s.latest_video_recv_time) {
      age = s.now - s.latest_video_recv_time;
      ahead = v.buffered.length ? Math.max(0, v.buffered.end(v.buffered.length-1) - v.currentTime) : 0;
      lat = age + ahead;
    }

    if (lat != null && isFinite(lat)) {
      mLat.textContent = lat.toFixed(2) + 's';
      mLat.title = '播放缓冲 ' + ahead.toFixed(2) + 's + 流延迟 ' + age.toFixed(2) + 's';
      mLat.className = lat < 2 ? 'ok' : (lat < 4 ? 'warn' : 'bad');
      chip.classList.toggle('warn', lat >= 2 && lat < 4);
      chip.classList.toggle('bad', lat >= 4);
      chipTxt.textContent = '延迟 ' + lat.toFixed(2) + 's';
    }

    const live = s.clients != null || s.latest_video_recv_time;
    mSt.textContent = live ? '直播中' : '等待信号';
    mSt.className = live ? 'ok' : 'warn';
    if (live) screenEl.classList.remove('idle');
    const tag = document.getElementById('liveTag');
    if (tag){
      tag.classList.toggle('off', !live);
      document.getElementById('liveTxt').textContent = live ? 'LIVE' : 'OFFLINE';
    }
  } catch (e) {}
}
setInterval(pollStatus, 700);
pollStatus();

/* ══════════ 满屏 / 裁切（声音相关在播放器段） ══════════ */
function toggleFit(){
  const on = screenEl.classList.toggle('fill');
  $('btnFit').classList.toggle('on', on);
  try { localStorage.setItem('lt_fit2', on ? '1' : '0'); } catch(e){}
}

function toggleFull(){
  const on = document.body.classList.toggle('theater');
  $('btnFull').classList.toggle('on', on);
  if (on) {
    if (document.documentElement.requestFullscreen)
      document.documentElement.requestFullscreen().catch(()=>{});
  } else if (document.fullscreenElement && document.exitFullscreen) {
    document.exitFullscreen().catch(()=>{});
  }
}
document.addEventListener('fullscreenchange', () => {
  if (!document.fullscreenElement && document.body.classList.contains('theater')){
    document.body.classList.remove('theater');
    $('btnFull').classList.remove('on');
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && document.body.classList.contains('theater')){
    document.body.classList.remove('theater');
    $('btnFull').classList.remove('on');
  }
  if (e.key === 'f' && !e.ctrlKey && !e.metaKey && document.activeElement.tagName !== 'INPUT'
      && document.activeElement.tagName !== 'TEXTAREA'){
    toggleFull();
  }
});

/* 首次访问恢复偏好；若上次开过声音，本次首个手势自动打开 */
(function initPrefs(){
  let snd = null, fit = null;
  try { snd = localStorage.getItem('lt_sound'); fit = localStorage.getItem('lt_fit2'); } catch(e){}
  const q = new URLSearchParams(location.search);
  /* 默认原始比例（1:1 像素，最清晰）；只有显式选过"放大填满"才裁切 */
  if (fit === '1' || q.get('fit') === '1'){ screenEl.classList.add('fill'); $('btnFit').classList.add('on'); }
  else { screenEl.classList.remove('fill'); $('btnFit').classList.remove('on'); }
  if (q.get('theater') === '1'){
    document.body.classList.add('theater');
    $('btnFull').classList.add('on');
  }
  if (snd === '1'){
    /* 上次开着声音：立刻恢复（浏览器可能拒绝自动播放），并在首次点击时兜底拉起 */
    wantSound = true;
    applySound();
    v.play().catch(() => {});
    const once = () => {
      wantSound = true; applySound();
      if (v.paused) v.play().catch(() => {});
      document.removeEventListener('pointerdown', once);
    };
    document.addEventListener('pointerdown', once, { once:true });
  } else {
    wantSound = false;
    applySound();
  }
  /* 切回前台：浏览器常在后台暂停媒体，回来立刻拉起 */
document.addEventListener('visibilitychange', () => { if (!document.hidden) ensurePlaying(); });
window.addEventListener('pageshow', () => ensurePlaying());

/* 追帧：MSE 缓冲会越积越大，超过阈值就把播放点往前跳，把延迟压回去 */
let _chasing = false;
setInterval(() => {
  if (v.paused || !v.buffered.length || document.hidden) return;
  const end = v.buffered.end(v.buffered.length - 1);
  const ahead = end - v.currentTime;
  if (ahead > 0.9){
    try { v.currentTime = end - 0.25; } catch (e) {}
    _chasing = true;
  } else if (_chasing && ahead < 0.4){
    _chasing = false;
  }
}, 1000);

/* 声音看门狗：已开声音但解码字节长时间不推进 → 通道卡死，自动重建 */
let _aBytes = 0, _aGrowTs = Date.now();
setInterval(() => {
  const b = v.webkitAudioDecodedByteCount || 0;
  if (!wantSound){ _aBytes = b; _aGrowTs = Date.now(); return; }
  if (b > _aBytes){ _aBytes = b; _aGrowTs = Date.now(); return; }
  if (document.hidden) return;
  if (v.paused){ ensurePlaying(); return; }
  if (screenEl.classList.contains('idle')) return;
  if (Date.now() - _aGrowTs > 15000){
    _aGrowTs = Date.now();
    scheduleRecover();
  }
}, 3000);

/* 自检模式 ?diag=1：把音视频解码字节数写进标题，供命令行核验 */
  if (q.get('diag') === '1'){
    setSound(true);
    setInterval(() => {
      const _end = v.buffered.length ? v.buffered.end(v.buffered.length - 1) : 0;
      document.title = 'A=' + (v.webkitAudioDecodedByteCount || 0)
                     + ' V=' + (v.webkitVideoDecodedByteCount || 0)
                     + ' M=' + (v.muted ? 1 : 0)
                     + ' AH=' + (v.currentTime ? (_end - v.currentTime).toFixed(2) : '0');
    }, 700);
  }
})();

/* ══════════ 发送 ══════════ */

async function postHuman(text, requestId, productAction) {
  const r = await fetch('/human', {
    method:'POST',
    headers:{ 'Content-Type':'application/json' },
    body: JSON.stringify({ sessionid:'0', text, type:productAction ? 'product_action' : 'echo',
      interrupt: !requestId && $('interrupt').checked,
      request_id:requestId, product_action:productAction })
  });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  const result = await r.json();
  if (result.code !== 0) throw new Error(result.msg || result.message || '请求未被接收');
  return result;
}

function quickSend(e) {
  e.preventDefault();
  const inp = $('quickInput');
  const text = inp.value.trim();
  if (!text) return false;
  inp.value = '';
  /* 问答插队：正在播则等这句说完再回答，回答完自动回脚本 */
  enqueueQA(text);
  return false;
}

let sendCount = 0, firstSendTs = 0;

function refreshSummary(){
  const dur = firstSendTs ? (Date.now() - firstSendTs) / 1000 : 0;
  $('sumCount').textContent = sendCount;
  $('sumDur').textContent = dur < 60 ? Math.round(dur) + 's' : (dur / 60).toFixed(1) + 'm';
  $('sumAvg').textContent = sendCount > 1 ? (dur / (sendCount - 1)).toFixed(1) + 's' : '--';
}

function addLog(text, fail, msg) {
  $('logEmpty').style.display = 'none';
  const ul = $('log');
  const li = document.createElement('li');
  if (fail) li.className = 'fail';
  const now = new Date();
  const t = [now.getHours(), now.getMinutes(), now.getSeconds()]
    .map(n => String(n).padStart(2,'0')).join(':');
  li.innerHTML = '<div class="meta"><span class="t"></span><span class="tag"></span></div><div class="c"></div>';
  li.querySelector('.t').textContent = t;
  li.querySelector('.tag').textContent = fail ? ('失败 ' + (msg||'')) : '已发送';
  li.querySelector('.c').textContent = text;
  ul.insertBefore(li, ul.firstChild);
  while (ul.children.length > 200) ul.removeChild(ul.lastChild);
  $('logCount').textContent = ul.children.length;
  if (!fail){
    sendCount++;
    if (!firstSendTs) firstSendTs = Date.now();
    refreshSummary();
  }
}

/* ══════════ 快捷模板 ══════════ */
const TPL = {
  welcome:[
    '欢迎来到直播间，我是主播小雅',
    '刚进来的家人点点关注，今天这款手机有专属优惠',
    '有问题直接在下面留言，我会看到并回答你'
  ],
  sell:[
    '这款手机搭载旗舰级处理器，日常使用完全不卡顿',
    '后置五千万像素主摄，夜景拍照也很清晰',
    '五千毫安大电池，中度使用能撑一整天'
  ],
  urge:[
    '今天下单立减五百，还送原装耳机和手机壳',
    '库存只剩最后三十台，卖完就恢复原价了',
    '想要的家人赶紧点下方小黄车下单'
  ],
  ask:[
    '这款支持双卡双待吗？',
    '拍照效果怎么样，能不能看看样张',
    '有没有现货，多久能发货'
  ],
  close:[
    '感谢大家今晚的陪伴，没抢到的家人明天同一时间还有一场',
    '下单的家人记得关注物流信息，有问题随时私信我'
  ]
};

function tpl(key){
  const list = TPL[key];
  if (!list) return;
  const ta = $('script');
  const cur = ta.value.trim();
  ta.value = (cur ? cur + '\n' : '') + list.join('\n') + '\n';
  updateLineCount();
  ta.scrollTop = ta.scrollHeight;
  ta.focus();
}

/* ══════════ 编排队列 ══════════ */
let items = [], cursor = 0, running = false, paused = false, timer = null, total = 0;
/* 事件驱动的"说完再切"：qaQueue=待插播的问答, awaiting=当前正在等播完的句子,
   doneTimer=确认超时, es=SSE事件源 */
let qaQueue = [], awaiting = null, doneTimer = null, es = null;
let speakSeq = 0;   /* 句子序号：只允许"当前句"的兜底定时器生效，防过期定时器误跳 */

function parseScript() {
  return $('script').value.split('\n')
    .map(s => s.trim())
    .filter(Boolean)
    .map(s => {
      const m = s.match(/^(.*?)\s*\|\|\s*([\d.]+)\s*$/);
      if (m && m[1].trim()) return { text:m[1].trim(), gap:parseFloat(m[2]) };
      return { text:s, gap:null };
    });
}

function updateLineCount(){
  const list = parseScript();
  $('lineCount').textContent = list.length + ' 条';
  $('metaLines').textContent = list.length;
  const base = parseFloat($('gap').value) || 1.0;
  const dur = list.reduce((a, it) => a + (it.gap != null ? it.gap : base), 0) + list.length * 2.6;
  $('metaDur').textContent = Math.round(dur);
  saveScript();
}
$('script').addEventListener('input', updateLineCount);
$('gap').addEventListener('input', updateLineCount);

function setButtons(){
  $('btnStart').disabled = running && !paused;
  $('btnPause').disabled = !running;
  $('btnStop').disabled  = !running;
  $('btnPause').innerHTML = paused
    ? '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>继续'
    : '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 4h4v16H6zM14 4h4v16h-4z"/></svg>暂停';
}

function updateProgress(){
  const pct = total ? Math.round(cursor/total*100) : 0;
  $('bar').style.width = pct + '%';
  $('stNum').textContent = cursor + ' / ' + total;
  $('stPct').textContent = pct + '%';
}

function setStatus(label, text, active){
  $('stLabel').textContent = label;
  $('stText').textContent = text || '';
  $('stText').classList.toggle('muted', !text);
  $('strip').classList.toggle('on', !!active);
}

/* ── 事件驱动调度：一句说完后才推进下一句 ── */
/* speak: 发送一句并登记 awaiting；isQA=是否为插播问答 */
async function speak(text, isQA){
  setStatus(isQA ? '准备回答' : '准备中', '语音合成中…', true);
  addLog(text + (isQA ? '  [问答]' : ''), false);
  const actionPreview = isActionPreview();
  const productAction = !isQA && actionPreview
    ? (cursor === 0 ? 'lower' : actionForProductCue(text)) : undefined;
  const mySeq = ++speakSeq;
  const prefix = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  awaiting = { text, isQA:!!isQA, seq:mySeq, requestId:prefix };
  try {
    await waitForEventStream();
    if (awaiting?.seq !== mySeq) return;
    if (productAction) {
      setStatus(productAction === 'lift' ? '正在拿起' : '正在放下', '', true);
      await sendProductAction(productAction, prefix + '-action');
      if (awaiting?.seq !== mySeq) return;
    }
    if (!isQA) handleProductCue(text);
    clearTimeout(doneTimer);
    doneTimer = setTimeout(() => failSentence(mySeq, '没收到语音结束确认，已停止编排'),
      Math.max(30000, text.length / 8 * 1000 + 20000));
    await postHuman(text, prefix);
  } catch (err) {
    failSentence(mySeq, err.message);
  }
}

let actionWait = null;
function sendProductAction(action, requestId){
  return new Promise((resolve, reject) => {
    const finish = err => {
      if (actionWait?.requestId !== requestId) return;
      clearTimeout(timeout);
      actionWait = null;
      err ? reject(err) : resolve();
    };
    const timeout = setTimeout(() => finish(new Error('没有收到动作结束确认')), 30000);
    actionWait = {requestId, finish};
    postHuman('', requestId, action).catch(finish);
  });
}

function failSentence(seq, message){
  if (awaiting?.seq !== seq) return;
  addLog(awaiting.text, true, message);
  stopQueue();
  setStatus('编排已停止', message, false);
}

/* 只由这条请求的媒体结束事件推进。 */
function onSentenceDone(seq){
  if (!awaiting) return;
  if (seq != null && awaiting.seq !== seq) return;   /* 过期事件，忽略 */
  const delivered = awaiting;
  awaiting = null;
  clearTimeout(doneTimer);
  if (running && !delivered.isQA) {
    scriptGap = items[cursor]?.gap ?? (parseFloat($('gap').value) || 1.0);
    cursor++;
    updateProgress();
  }
  continueQueue();
}

let scriptGap = null;
function continueQueue(){
  if (paused || awaiting) return;
  if (qaQueue.length){
    const q = qaQueue.shift();
    speak(q, true);
    return;
  }
  if (!running) return;
  if (cursor >= items.length){
    running = false; paused = false;
    setButtons(); hideProduct();
    setStatus('已全部完成', total + ' 条话术 + 问答已播完', false);
    return;
  }
  if (scriptGap == null) { tick(); return; }
  const baseGap = scriptGap;
  timer = setTimeout(() => {
    timer = null;
    scriptGap = null;
    continueQueue();
  }, Math.max(300, baseGap * 1000));
  setStatus('停顿 ' + baseGap.toFixed(1) + 's', '说完这句后继续', true);
}

/* ── 产品卡三段动画：拿起→展示→放下 ── */
let pcHoldTimer = null, pcHideTimer = null;
function showProduct(n){
  const p = PRODUCTS[n];
  const card = $('prodCard');
  if (!p || !card) return;
  clearTimeout(pcHoldTimer); clearTimeout(pcHideTimer);
  $('pcNo').textContent = 'LINK ' + n;
  const actionSample = n === 1 && isActionPreview();
  $('pcEn').textContent = actionSample ? 'Pink Power Bank' : p.en;
  $('pcZh').textContent = actionSample ? '粉色充电宝' : p.zh;
  $('pcNow').textContent = actionSample ? '实拍动作测试' : p.price;
  $('pcWas').textContent = actionSample ? '型号与售价待核对' : '原价 ¥' + Math.round(parseInt(p.price.replace(/[^\d]/g,'')) / 0.5);
  $('pcIcon').innerHTML = '<path d="' + p.ic + '"/>';
  card.className = 'prod-card';       /* 重置 */
  void card.offsetWidth;              /* 触发重排，保证动画重放 */
  /* 拿起：从下方弹入；约0.5s后进入展示微动(hold) */
  card.classList.add('show');
  pcHoldTimer = setTimeout(() => card.classList.add('hold'), 480);
}
function hideProduct(){
  const card = $('prodCard');
  if (!card || !card.classList.contains('show')) return;
  clearTimeout(pcHoldTimer);
  /* 放下：缩小淡出 */
  card.classList.remove('hold');
  card.classList.add('gone');
  pcHideTimer = setTimeout(() => card.classList.remove('show','gone'), 420);
}
function isActionPreview(){
  const query = new URLSearchParams(location.search);
  return query.get('demo') === '1' && query.get('product') === '1';
}

/* 只有第 1 款准备了实拍动作；问答不发送动作指令。 */
function actionForProductCue(text){
  if (/^Number\s+1,.*?is live on link\s+1\b/i.test(text)) return 'lift';
  if (/^Next up is number 2\b/i.test(text)) return 'lower';
}

/* 根据正在播的话术文本，决定拿起/展示/放下产品卡 */
function handleProductCue(text){
  if (!text) return;
  /* 上车句：Number N, XXX, is live on link N → 拿起并展示 */
  let m = text.match(/^Number\s+(\d+),[^*]+?is live on link/i);
  if (m){ showProduct(parseInt(m[1])); return; }
  /* 过款句：Missed it? ... number N is even better → 放下当前款 */
  if (/^Missed it\?/i.test(text)){ hideProduct(); return; }
  /* 收尾 → 放下 */
  if (/wrap on our twenty|That's everything for today|See you next time/i.test(text)){ hideProduct(); return; }
}

/* 订阅 SSE：TTS 真正播完时触发 onSentenceDone */
let eventReady = false;
function startEventStream(){
  if (es && es.readyState !== EventSource.CLOSED) return;
  eventReady = false;
  try {
    es = new EventSource('/speak-events');
    es.addEventListener('ready', () => { eventReady = true; });
    es.onerror = () => { eventReady = false; };
    es.onmessage = ev => {
      let d; try { d = JSON.parse(ev.data); } catch(e){ return; }
      if (actionWait && d.request_id === actionWait.requestId){
        if (d.status === 'action_done') actionWait.finish();
        if (d.status === 'action_error') actionWait.finish(new Error('当前动作尚未完成'));
        return;
      }
      if (!awaiting || d.request_id !== awaiting.requestId) return;
      if (d.status === 'start') setStatus(awaiting.isQA ? '正在回答' : '正在讲', d.text || '', true);
      if (d.status === 'end') onSentenceDone(awaiting.seq);
    };
  } catch(e){}
}

async function waitForEventStream(){
  startEventStream();
  const deadline = Date.now() + 5000;
  while (!eventReady && Date.now() < deadline)
    await new Promise(resolve => setTimeout(resolve, 50));
  if (!eventReady) throw new Error('没有连上媒体事件流');
}

/* 问答插队：当前空闲则立即播，正在播则排队，等当前句说完再播 */
function enqueueQA(text){
  if (!paused && !awaiting && !timer && qaQueue.length === 0){
    speak(text, true);
  } else {
    qaQueue.push(text);
    setStatus('提问已排队', '当前句说完后回答', true);
  }
}

function startQueue(){
  if (running && paused){ paused = false; setButtons();
    if (!awaiting && !timer) continueQueue(); return; }
  if (awaiting || running) return;
  items = parseScript();
  if (!items.length){ setStatus('没有内容','请先在上方输入每行一条弹幕'); return; }
  qaQueue = []; scriptGap = null; clearTimeout(doneTimer); clearTimeout(timer);
  cursor = 0; total = items.length; running = true; paused = false;
  setButtons(); updateProgress();
  startEventStream();
  continueQueue();
}

function togglePause(){
  if (!running) return;
  paused = !paused;
  if (paused){ clearTimeout(timer); timer = null; setStatus('已暂停','点击继续恢复', false); }
  else { setStatus('运行中','', true);
    if (!awaiting && !timer) continueQueue(); }
  setButtons();
}

function stopQueue(){
  running = false; paused = false;
  clearTimeout(timer); timer = null;
  clearTimeout(doneTimer); awaiting = null; qaQueue = []; scriptGap = null;
  if (actionWait) actionWait.finish(new Error('测试已停止'));
  hideProduct();
  if (es) try { es.close(); es = null; } catch(e){}
  eventReady = false;
  setButtons();
  setStatus('已停止', '已发送 ' + cursor + ' 条，共 ' + total + ' 条', false);
  $('bar').style.width = '0%';
  $('stNum').textContent = '0 / 0';
  $('stPct').textContent = '0%';
  cursor = 0;
}

async function tick(){
  if (!running || paused) return;
  if (cursor >= items.length){
    running = false; paused = false;
    setButtons(); hideProduct();
    setStatus('已全部完成', total + ' 条话术已发送完毕', false);
    return;
  }
  const it = items[cursor];
  await speak(it.text, false);
  /* cursor 在 onSentenceDone 的停顿回调里递增 */
}

function clearAll(){
  if (running) stopQueue();
  $('script').value = '';
  updateLineCount();
  $('log').innerHTML = '';
  $('logCount').textContent = '0';
  $('logEmpty').style.display = '';
  sendCount = 0; firstSendTs = 0; refreshSummary();
  setStatus('待开始','填入弹幕后点击开始', false);
  $('bar').style.width = '0%';
  $('stNum').textContent = '0 / 0';
  $('stPct').textContent = '0%';
  saveScript();
}

/* Ctrl+Enter 开始 */
document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && e.key === 'Enter'){
    e.preventDefault();
    if (!$('btnStart').disabled) startQueue();
  }
});

/* 本地保存 */
const DEMO_EN_SCRIPT = "Welcome to the livestream, everyone! I'm your host, and today we have twenty incredible deals. || 4\nIf you're just joining us, hit that follow button so you don't miss a single deal. || 3\nWe're giving away a free gift with every single product today — yes, all twenty. || 3\nDrop a hi in the chat and let me know where you're watching from. || 3\nGrab a snack, get comfortable — this is going to be a fun hour. || 3\nEvery product is hand-picked and the prices are only good while we're live. || 3\nQuestions? Just leave them in the chat and I'll answer them as we go. || 3.5\nAlright, are you ready? Let's start with number one. || 3\nNumber one — but wait, before we start, I want to show you something. || 3.5\nThis is the one you've all been asking about. Let's open the first link now. || 3\nNumber 1, Power Bank, is live on link 1. We only have fifty units. || 3.5\nEver run out of battery before lunch? || 3\nTwenty thousand milliamp hours — that's two full charges for any phone. || 3.5\nTwenty-two point five watt fast charge gets you back to fifty percent in thirty minutes. || 3.5\nIt's airline approved, so you can take it anywhere. || 3.5\nRetail is 158, but today it's just 79 — that's half price. || 3.5\nOrder now and we'll throw in a free fast charging cable. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 2 is even better. || 3\nNumber 2, Wireless Earbuds, is live on link 2. We only have fifty units. || 3.5\nTired of the noise on your commute? || 3\nActive noise cancelling shuts out the train, the bus, everything. || 3.5\nSix hours on one charge, plus twenty-four more with the case. || 3.5\nThe fit is snug and they won't fall out when you run. || 3.5\nRetail is 198, but today it's just 99 — that's half price. || 3.5\nOrder now and we'll throw in a carrying pouch. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 3 is even better. || 3\nNumber 3, 3-in-1 Cable, is live on link 3. We only have fifty units. || 3.5\nStill carrying three different cables? || 3\nOne cable charges all three — USB-C, Lightning, and Micro USB. || 3.5\nIt's braided nylon, so it won't fray or break after months of use. || 3.5\nTwo meters long, so you can use it from the back seat. || 3.5\nRetail is 58, but today it's just 29 — that's half price. || 3.5\nOrder now and we'll throw in nothing — the price is already crazy. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 4 is even better. || 3\nNumber 4, Mini Fan, is live on link 4. We only have fifty units. || 3.5\nToo hot at your desk right now? || 3\nBrushless motor — powerful airflow but almost silent. || 3.5\nTwelve hours on low, and it fits right in your bag. || 3.5\nThree speed settings, and the lowest one is barely noticeable. || 3.5\nRetail is 98, but today it's just 49 — that's half price. || 3.5\nOrder now and we'll throw in a USB charging cord. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 5 is even better. || 3\n(PAUSE — insert Q&A from director card, then resume) || 3\nNumber 5, Smart Watch, is live on link 5. We only have fifty units. || 3.5\nWant to track your health all day? || 3\nContinuous heart rate and blood oxygen monitoring, right on your wrist. || 3.5\nSeven-day battery life — charge it once a week, not once a day. || 3.5\nIt tracks over twenty sports modes and syncs with your phone. || 3.5\nRetail is 798, but today it's just 399 — that's half price. || 3.5\nOrder now and we'll throw in a spare strap. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 6 is even better. || 3\nNumber 6, Thermos Cup, is live on link 6. We only have fifty units. || 3.5\nStill drinking cold tea at noon? || 3\nDouble-wall vacuum insulation keeps drinks hot for twelve hours. || 3.5\nCold drinks stay cold for a full twenty-four hours. || 3.5\nFive hundred milliliters — the perfect size for your bag. || 3.5\nRetail is 178, but today it's just 89 — that's half price. || 3.5\nOrder now and we'll throw in a cleaning brush. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 7 is even better. || 3\nNumber 7, Storage Box, is live on link 7. We only have fifty units. || 3.5\nIs your desk buried under clutter? || 3\nFive compartments — pens, cables, phones, all in one place. || 3.5\nIt folds flat when not in use, so it saves space. || 3.5\nThe bamboo lid looks great on any desk. || 3.5\nRetail is 138, but today it's just 69 — that's half price. || 3.5\nOrder now and we'll throw in a phone stand. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 8 is even better. || 3\nNumber 8, Aroma Diffuser, is live on link 8. We only have fifty units. || 3.5\nIs the dry air hurting your skin? || 3\nUltrasonic mist runs almost silently — you won't hear it at night. || 3.5\nEight hours of continuous mist on a single fill. || 3.5\nAutomatic shut-off when the water runs out, so it's safe. || 3.5\nRetail is 278, but today it's just 139 — that's half price. || 3.5\nOrder now and we'll throw in a bottle of essential oil. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 9 is even better. || 3\n(PAUSE — insert Q&A from director card, then resume) || 3\nNumber 9, Portable Blender, is live on link 9. We only have fifty units. || 3.5\nWant fresh juice at the gym? || 3\nSix stainless steel blades crush ice and frozen fruit in seconds. || 3.5\nUSB rechargeable — charge it in your car or with a power bank. || 3.5\nThree hundred eighty milliliters, the perfect single serving. || 3.5\nRetail is 198, but today it's just 99 — that's half price. || 3.5\nOrder now and we'll throw in a recipe ebook. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 10 is even better. || 3\nNumber 10, Car Charger, is live on link 10. We only have fifty units. || 3.5\nNeed to charge two devices on the road? || 3\nDual ports deliver forty-eight watts total — charge two devices at once. || 3.5\nSmart chip protects against overcharging and overheating. || 3.5\nThe compact body sits flush with your car's console. || 3.5\nRetail is 138, but today it's just 69 — that's half price. || 3.5\nOrder now and we'll throw in a short charging cable. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 11 is even better. || 3\nNumber 11, Eye-protection Lamp, is live on link 11. We only have fifty units. || 3.5\nReading at night hurting your eyes? || 3\nFlicker-free LED light — no strain even after hours of reading. || 3.5\nThree color temperatures and five brightness levels. || 3.5\nThe arm adjusts fully, so you can aim the light exactly where you need it. || 3.5\nRetail is 318, but today it's just 159 — that's half price. || 3.5\nOrder now and we'll throw in a desk clamp. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 12 is even better. || 3\nNumber 12, Makeup Mirror, is live on link 12. We only have fifty units. || 3.5\nCan't see clearly when doing makeup? || 3\nBuilt-in LED ring light gives you studio-quality lighting anywhere. || 3.5\nThree times magnification on one side for the details. || 3.5\nIt folds flat and runs on USB — perfect for travel. || 3.5\nRetail is 158, but today it's just 79 — that's half price. || 3.5\nOrder now and we'll throw in a travel pouch. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 13 is even better. || 3\n(PAUSE — insert Q&A from director card, then resume) || 3\nNumber 13, Face Mask Set, is live on link 13. We only have fifty units. || 3.5\nWant glowing skin on a budget? || 3\nTen masks in five different formulas — hydration, brightening, calming, and more. || 3.5\nEach one is soaked in twenty-five milliliters of essence. || 3.5\nDermatologist tested, gentle enough for sensitive skin. || 3.5\nRetail is 138, but today it's just 69 — that's half price. || 3.5\nOrder now and we'll throw in two extra masks. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 14 is even better. || 3\nNumber 14, Hand Cream Set, is live on link 14. We only have fifty units. || 3.5\nHands dry and cracked this winter? || 3\nFour travel-sized tubes in four beautiful scents. || 3.5\nNon-greasy formula absorbs in seconds — no sticky residue. || 3.5\nShea butter and vitamin E repair dry, cracked skin overnight. || 3.5\nRetail is 118, but today it's just 59 — that's half price. || 3.5\nOrder now and we'll throw in a lip balm. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 15 is even better. || 3\nNumber 15, Tote Bag, is live on link 15. We only have fifty units. || 3.5\nNeed a bag that fits everything? || 3\nFits a fifteen-inch laptop, plus your books, bottle, and lunch. || 3.5\nWater-resistant fabric keeps your stuff dry in the rain. || 3.5\nReinforced straps hold up to fifteen kilos. || 3.5\nRetail is 238, but today it's just 119 — that's half price. || 3.5\nOrder now and we'll throw in a small pouch. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 16 is even better. || 3\nNumber 16, Kitchen Scale, is live on link 16. We only have fifty units. || 3.5\nBaking but your portions are always off? || 3\nPrecision to the point one gram — perfect for baking and coffee. || 3.5\nTare function lets you zero out the bowl instantly. || 3.5\nIt runs on two AAA batteries that last for months. || 3.5\nRetail is 78, but today it's just 39 — that's half price. || 3.5\nOrder now and we'll throw in a measuring spoon set. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 17 is even better. || 3\n(PAUSE — insert Q&A from director card, then resume) || 3\nNumber 17, Phone Stand, is live on link 17. We only have fifty units. || 3.5\nTired of holding your phone while watching? || 3\nFully adjustable — portrait or landscape, any angle you want. || 3.5\nFolds flat to the size of a credit card. || 3.5\nRubber pads keep your phone steady and scratch-free. || 3.5\nRetail is 118, but today it's just 59 — that's half price. || 3.5\nOrder now and we'll throw in a cleaning cloth. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 18 is even better. || 3\nNumber 18, Bluetooth Speaker, is live on link 18. We only have fifty units. || 3.5\nWant big sound in a small package? || 3\nThree-sixty degree sound fills the room from a tiny speaker. || 3.5\nIPX7 waterproof — take it to the pool or the shower. || 3.5\nPair two together for true stereo sound. || 3.5\nRetail is 338, but today it's just 169 — that's half price. || 3.5\nOrder now and we'll throw in a carrying strap. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 19 is even better. || 3\nNumber 19, Travel Pouch Set, is live on link 19. We only have fifty units. || 3.5\nCan't find anything in your suitcase? || 3\nSeven pieces in different sizes — organize everything from socks to cables. || 3.5\nMesh windows let you see exactly what's inside. || 3.5\nWater-resistant and lightweight, so it won't weigh you down. || 3.5\nRetail is 98, but today it's just 49 — that's half price. || 3.5\nOrder now and we'll throw in a luggage tag. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nMissed it? Don't worry — number 20 is even better. || 3\n(PAUSE — insert Q&A from director card, then resume) || 3\nNumber 20, Flagship Phone, is live on link 20. We only have fifty units. || 3.5\nReady for the main event? || 3\nFlagship processor, six-point seven inch AMOLED display, and a five thousand milliamp battery. || 3.5\nFifty megapixel main camera with optical image stabilization — studio-quality photos. || 3.5\nTwo thousand dollars less than retail, and only available right now. || 3.5\nRetail is 3998, but today it's just 1999 — that's half price. || 3.5\nOrder now and we'll throw in free earbuds and a case. || 3.5\nIf you want it, type 'sold' in the chat — let me see who's serious. || 3.5\nThat's a wrap on our twenty products — but stay tuned for the rebuy round! || 3.5\nWe're entering the rebuy round — the three most popular items are back! || 3.5\nNumber one, the power bank — if you missed it, link one is open again for thirty units. || 3\nAnd the smart watch, link five — same price as before, but only for the next two minutes. || 3\nDon't sleep on the earbuds either — they sold out in the first five minutes. || 3\nIf you already ordered, thank you. Your gifts are automatically included. || 3\nThat's everything for today — thank you so much for spending this hour with me. || 4\nIf you enjoyed this, hit follow so you're notified of our next live. || 3.5\nAll orders ship within forty-eight hours, and tracking will be in your inbox. || 3\nAny questions after the show, just message us — we answer every single one. || 3\nSee you next time everyone. Bye bye! || 4\n";

/* 20 款产品数据：英文名(匹配话术) / 中文名 / 价格 / SVG图标path */
const PRODUCTS = {
 1:{en:'Power Bank',zh:'快充移动电源',price:'¥79',ic:'M7 4h10v16H7z M9 8h6 M9 12h6 M11 16h2'},
 2:{en:'Wireless Earbuds',zh:'无线降噪耳机',price:'¥99',ic:'M8 6a4 4 0 0 0-4 4v6a2 2 0 0 0 4 0v-4 M16 6a4 4 0 0 1 4 4v6a2 2 0 0 1-4 0v-4'},
 3:{en:'3-in-1 Cable',zh:'三合一数据线',price:'¥29',ic:'M6 3v8 M12 3v10 M18 3v6 M4 11h4 M10 13h4 M16 9h4'},
 4:{en:'Mini Fan',zh:'静音小风扇',price:'¥49',ic:'M12 12m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0 M12 10V4 M12 14v6 M6 12H3 M18 12h3'},
 5:{en:'Smart Watch',zh:'智能运动手表',price:'¥399',ic:'M7 8h10v9H7z M9 8V4h6v4 M9 17v4h6v-4'},
 6:{en:'Thermos Cup',zh:'保温杯',price:'¥89',ic:'M8 4h8v14a2 2 0 0 1-2 2h-4a2 2 0 0 1-2-2z M8 8h8 M10 3h4'},
 7:{en:'Storage Box',zh:'桌面收纳盒',price:'¥69',ic:'M4 8h16v11H4z M4 8l2-4h12l2 4 M9 12h6'},
 8:{en:'Aroma Diffuser',zh:'香薰加湿器',price:'¥139',ic:'M9 9h6l2 11H7z M10 5c0 2 4 2 4 0 M12 12c-2 2 2 3 0 5'},
 9:{en:'Portable Blender',zh:'便携榨汁杯',price:'¥99',ic:'M8 7h8l-1 12H9z M9 4h6v3H9z M11 11h2'},
 10:{en:'Car Charger',zh:'双口车载充电器',price:'¥69',ic:'M9 7h6v10H9z M11 4h2v3h-2z M10 10h1 M13 10h1'},
 11:{en:'Eye-protection Lamp',zh:'护眼台灯',price:'¥159',ic:'M6 4h8v3H6z M9 7l-2 6 M6 19h10 M12 13l3 6'},
 12:{en:'Makeup Mirror',zh:'LED化妆镜',price:'¥79',ic:'M12 3a7 7 0 1 0 0 14a7 7 0 0 0 0-14 M12 17v4 M9 21h6'},
 13:{en:'Face Mask Set',zh:'面膜套装',price:'¥69',ic:'M6 6h12v12H6z M9 10h6 M9 13h6 M9 16h4'},
 14:{en:'Hand Cream Set',zh:'护手霜套装',price:'¥59',ic:'M7 6h7v13H7z M14 9h3v10h-3z M9 3h3v3H9z'},
 15:{en:'Tote Bag',zh:'大容量托特包',price:'¥119',ic:'M5 8h14v12H5z M9 8V5h6v3 M9 13h6'},
 16:{en:'Kitchen Scale',zh:'精准厨房秤',price:'¥39',ic:'M5 6h14v13H5z M9 11h6 M12 9v6'},
 17:{en:'Phone Stand',zh:'折叠手机支架',price:'¥59',ic:'M8 4h8v12H8z M6 20l6-4 6 4'},
 18:{en:'Bluetooth Speaker',zh:'防水蓝牙音箱',price:'¥169',ic:'M6 7h12v10H6z M9 12h1 M13 12h2'},
 19:{en:'Travel Pouch Set',zh:'旅行收纳袋套装',price:'¥49',ic:'M5 7h14v11H5z M8 7V4h8v3 M9 12h6'},
 20:{en:'Flagship Phone',zh:'旗舰智能手机',price:'¥1999',ic:'M8 3h8v18H8z M10 5h4 M11 19h2'}
};

const DEFAULT_SCRIPT = [
  '欢迎来到直播间，我是主播小雅，今天带来一款超值手机',
  '处理器是旗舰级别的，刷视频打游戏都很流畅 || 4',
  '后置五千万像素主摄，夜景拍出来也很清楚 || 3.5',
  '今天下单立减五百，还额外送原装耳机和手机壳',
  '库存只剩最后三十台，卖完就恢复原价了 || 3',
  '想要的家人点下方小黄车下单，有问题评论区告诉我'
].join('\n');

function saveScript(){
  try { localStorage.setItem('lt_script', $('script').value); } catch(e){}
}
(function restore(){
  /* ?demo=1：英文直播测试演示，注入 30 分钟脚本并设好间隔 */
  const q = new URLSearchParams(location.search);
  if (q.get('demo') === '1'){
    /* 英文演示：按每句字符数重算间隔，确保每句说完再进下一句；跳过 PAUSE 提示行 */
    let _rows = DEMO_EN_SCRIPT.split('\n').filter(s => s.trim() && !/^\s*\(PAUSE/i.test(s));
    const actionPreview = q.get('product') === '1';
    if (actionPreview){
      _rows = [
        'Hi, I’m Xiaoya. Before I pick anything up, here’s how this quick demo works.',
        'Number 1, Pink Power Bank, is live on link 1 for this demonstration.',
        'Here is the pink finish. I’ll hold it steady so you can see the front.',
        'If you want a closer look, drop a question in the chat.',
        'That was our first item. Thanks for taking a look with me.',
        'Next up is number 2. We’re stopping here for this action test.'
      ];
    }
    $('script').value = _rows.map(s => {
      const m = s.match(/^(.*?)\s*\|\|\s*[\d.]+\s*$/);
      const txt = (m ? m[1] : s).trim();
      /* 事件驱动下，系统已等语音真正播完才推进；这里的间隔只是"播完后的自然停顿"。
         保持短停顿，避免句间出现长时间静音造成卡顿观感。 */
      const sec = 0.8;
      return txt + ' || ' + sec.toFixed(1);
    }).join('\n');
    $('gap').value = '0.8';
    $('jitter').value = '0';
    $('interrupt').checked = false;  /* 关键：不打断，让每句完整播完 */
    updateLineCount();
    /* 演示模式：先用一次真实点击解锁浏览器音频，再自动开声音 + 自动开播 */
    (function(){
      const gate = document.createElement('div');
      gate.id = 'demoGate';
      gate.style.cssText = 'position:fixed;inset:0;z-index:9999;background:rgba(8,9,14,.88);backdrop-filter:blur(8px);display:flex;align-items:center;justify-content:center;padding:24px';
      gate.innerHTML = '<div style="max-width:440px;width:100%;background:linear-gradient(160deg,#1b1e2b,#12141d);border:1px solid #2c3040;border-radius:20px;padding:34px 30px;text-align:center;box-shadow:0 24px 70px rgba(0,0,0,.6)">'
        + '<div style="font-size:12px;letter-spacing:2px;color:#8b83ff;font-weight:700;margin-bottom:10px">SHOPEE LIVE DEMO</div>'
        + '<div style="font-size:23px;color:#fff;font-weight:800;line-height:1.35;margin-bottom:12px">' + (actionPreview ? '充电宝实拍动作测试<br>拿起 · 展示 · 放下' : '英文直播演示<br>20 款产品') + '</div>'
        + '<div style="font-size:13px;color:#9aa0b4;line-height:1.9;margin-bottom:26px">含开场白、逐款讲解、5 次问答插入与返场收尾<br>点击下方按钮开启声音并自动开播</div>'
        + '<button id="demoStart" style="width:100%;border:0;border-radius:12px;padding:15px 0;font-size:16px;font-weight:800;color:#fff;cursor:pointer;background:linear-gradient(135deg,#6a5cff,#8b5cf6);box-shadow:0 8px 24px rgba(108,92,255,.4)">开启声音并演示</button>'
        + '<div style="font-size:12px;color:#6b7086;margin-top:14px">建议先调好系统音量 · 演示中可暂停/继续</div>'
        + '</div>';
      document.body.appendChild(gate);
      document.getElementById('demoStart').addEventListener('click', function(){
        setSound(true);
        try { v.play().catch(function(){}); } catch(e){}
        gate.style.display = 'none';
        startQueue();
      }, { once:true });
    })();
    return;
  }
  let saved = null;
  try { saved = localStorage.getItem('lt_script'); } catch(e){}
  $('script').value = (saved && saved.trim()) ? saved : DEFAULT_SCRIPT;
  updateLineCount();
})();

window.addEventListener('beforeunload', e => {
  if (running){ e.preventDefault(); e.returnValue = ''; }
});
</script>
</body>
</html>
'''


class FLVParser:
    """按 FLV tag 边界切分，保留头部和最近一个关键帧后的连续数据。"""

    def __init__(self):
        self.buf = bytearray()
        self.header = bytearray()
        self.header_done = False
        self.started = False
        self.recent = deque()
        self.recent_bytes = 0
        self.max_recent_bytes = 384 * 1024
        self.latest_video_pts = 0
        self.latest_video_recv_time = time.time()

    def feed(self, data):
        self.buf.extend(data)
        out = []
        while True:
            if not self.started:
                if len(self.buf) < 9:
                    break
                if self.buf[:3] != b"FLV":
                    self.buf.clear()
                    break
                data_offset = int.from_bytes(self.buf[5:9], "big")
                # DataOffset 指向首个 Tag 前的 PreviousTagSize(4B)，需一起跳过
                first_tag = data_offset + 4
                if len(self.buf) < first_tag:
                    break
                self.header.extend(self.buf[:first_tag])
                del self.buf[:first_tag]
                self.started = True

            if len(self.buf) < 11:
                break
            data_size = int.from_bytes(self.buf[1:4], "big")
            tag_size = 11 + data_size + 4
            if len(self.buf) < tag_size:
                break
            tag = bytes(self.buf[:tag_size])
            del self.buf[:tag_size]
            tag_type = tag[0]

            if not self.header_done:
                # AVC/AAC sequence header 必须常驻头部，否则解码器缺 SPS/PPS
                is_seq = (
                    len(tag) > 12 and tag[12] == 0 and tag_type in (8, 9)
                )
                if tag_type not in (8, 9) or is_seq:
                    self.header.extend(tag)
                    continue
                self.header_done = True

            # 视频关键帧：从这里重新开始最近缓冲，保证新客户端可独立解码
            if tag_type == 9:
                ts = (tag[7] << 24) | int.from_bytes(tag[4:7], "big")
                self.latest_video_pts = ts
                self.latest_video_recv_time = time.time()
                if len(tag) > 11 and (tag[11] & 0xF0) == 0x10:
                    self.recent.clear()
                    self.recent_bytes = 0

            out.append(tag)
            self.recent.append(tag)
            self.recent_bytes += len(tag)
            while self.recent_bytes > self.max_recent_bytes and self.recent:
                self.recent_bytes -= len(self.recent.popleft())
        return out

    def initial(self):
        return bytes(self.header) + b"".join(self.recent)


# 转码码率：默认 3000k（原 1000k 在 544×960 上明显发糊）。
# 带宽吃紧（SSH 隧道 / 弱网）时可调低到 1200k~2000k，画质优先可到 5000k。
FLV_BITRATE = os.getenv("FLV_BITRATE", "3000k")
FLV_MAXRATE = os.getenv("FLV_MAXRATE", "3500k")
FLV_BUFSIZE = os.getenv("FLV_BUFSIZE", "6000k")
FLV_PRESET = os.getenv("FLV_PRESET", "veryfast")


class FLVBroadcaster:
    """从 LiveTalking RTSP 流转出 FLV，并向多个浏览器客户端广播。"""

    def __init__(self):
        self.clients = set()
        self.parser = FLVParser()
        self.stream_started_at = None
        self.task = None

    async def start(self):
        self.task = asyncio.create_task(self._run())

    async def _drain_stderr(self, proc):
        while True:
            line = await proc.stderr.readline()
            if not line:
                break

    async def _run(self):
        cmd = [
            "/usr/bin/ffmpeg", "-loglevel", "warning",
            "-rtsp_transport", "tcp",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-i", os.getenv("LIVE_PROXY_RTSP", "rtsp://127.0.0.1:8556/live/stream"),
            "-c:v", "libx264", "-preset", FLV_PRESET, "-tune", "zerolatency",
            "-b:v", FLV_BITRATE, "-maxrate", FLV_MAXRATE, "-bufsize", FLV_BUFSIZE,
            "-x264-params", "keyint=25:min-keyint=25:scenecut=0:rc-lookahead=0:sync-lookahead=0:bframes=0",
            "-r", "25", "-g", "25", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-ac", "2",
            "-flush_packets", "1",
            "-f", "flv", "pipe:1",
        ]
        while True:
            try:
                self.parser = FLVParser()
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                self.stream_started_at = time.time()
                asyncio.create_task(self._drain_stderr(proc))
                while True:
                    data = await proc.stdout.read(64 * 1024)
                    if not data:
                        break
                    tags = self.parser.feed(data)
                    if not tags:
                        continue
                    payload = b"".join(tags)
                    for q in list(self.clients):
                        try:
                            q.put_nowait(payload)
                        except asyncio.QueueFull:
                            pass
                await proc.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.5)

    async def subscribe(self):
        q = asyncio.Queue(maxsize=240)
        initial = self.parser.initial()
        if initial:
            q.put_nowait(initial)
        self.clients.add(q)
        return q

    async def unsubscribe(self, q):
        self.clients.discard(q)


broadcaster = FLVBroadcaster()


IDLE_LABEL = {"lip": "自然微动", "static": "定格", "-1": "原始循环"}


def render_player() -> str:
    """把启动参数注入页面：音色 / 待机模式 / 主播名都跟服务端真实值一致。"""
    sid = os.getenv("SHERPA_TTS_SID", "").strip()
    idle_mode = os.getenv("IDLE_MODE", "lip").strip()
    engine = os.getenv("TTS_ENGINE", "sherpa-onnx").strip()
    if engine == "edgetts":
        v = os.getenv("TTS_VOICE", "en-US-AriaNeural").strip()
        voice = "EN·" + v.split("-")[-1].replace("Neural", "")
    else:
        voice = f"女声·{sid}" if sid.isdigit() else (sid or "--")
    name = os.getenv("AVATAR_NAME", "").strip() or "主播"
    return (PLAYER
            .replace("__VOICE__", voice)
            .replace("__IDLE__", IDLE_LABEL.get(idle_mode, idle_mode or "--"))
            .replace("__NAME__", name))


async def player(req):
    return web.Response(text=render_player(), content_type="text/html")


async def stream(req):
    """HLS 备用通道：原样透传路径。"""
    url = "http://127.0.0.1:8891" + req.rel_url.path_qs
    async with ClientSession(timeout=ClientTimeout(total=None)) as s:
        async with s.get(url) as r:
            body = await r.read()
            return web.Response(
                body=body,
                content_type=r.headers.get("Content-Type", "application/octet-stream"),
            )


async def flv(req):
    q = await broadcaster.subscribe()
    resp = web.StreamResponse(headers={
        "Content-Type": "video/x-flv",
        "Cache-Control": "no-cache",
    })
    await resp.prepare(req)
    try:
        while True:
            data = await q.get()
            await resp.write(data)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        await broadcaster.unsubscribe(q)
    return resp


async def flv_status(req):
    return web.json_response({
        "stream_started_at": broadcaster.stream_started_at,
        "now": time.time(),
        "clients": len(broadcaster.clients),
        "latest_video_pts": broadcaster.parser.latest_video_pts,
        "latest_video_recv_time": broadcaster.parser.latest_video_recv_time,
    })


async def human(req):
    data = await req.json()
    async with ClientSession() as s:
        async with s.post("http://127.0.0.1:8010/human", json=data) as r:
            return web.Response(text=await r.text())


async def speak_events(req):
    """把 8010 的 TTS 事件流(SSE)代理给前端，供前端精确判断'这句已播完'。
    事件形如 data: {"status":"end","text":"..."} 。"""
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Access-Control-Allow-Origin": "*",
    })
    await resp.prepare(req)
    timeout = ClientTimeout(total=None, sock_read=None)
    try:
        async with ClientSession(timeout=timeout) as s:
            async with s.get("http://127.0.0.1:8010/sse?sessionid=0") as r:
                async for line in r.content:
                    await resp.write(line)
    except (ConnectionResetError, asyncio.CancelledError, Exception):
        pass
    return resp


async def on_startup(app):
    await broadcaster.start()


app = web.Application()
app.router.add_get("/", player)
app.router.add_get("/live/{path:.*}", stream)
app.router.add_get("/flv/status", flv_status)
app.router.add_get("/flv/{path:.*}", flv)
app.router.add_post("/human", human)
app.router.add_get("/speak-events", speak_events)
app.on_startup.append(on_startup)
web.run_app(app, host=os.getenv('LIVE_PROXY_BIND', '127.0.0.1'),
            port=int(os.getenv('LIVE_PROXY_PORT', '8186')))
