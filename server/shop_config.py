"""每店会话配置加载（形象、动作包、音色），不含 Shopee 凭据。

支持 LIVE_SHOP_CONFIG_FILE（私有 JSON 路径）或 LIVE_SHOP_CONFIG（JSON 字符串）。
格式: {"shop_a": {"avatar": "avatar_id", "custom_config": {"action_pack": {...}},
                  "action_pack": {...} | null, "refaudio": "en-US-AriaNeural"}}
"""

from __future__ import annotations

import json
import os

from utils.logger import logger

# 显式给出 action_pack（包括 null 表示禁用）时，不再回退全局环境变量。
OPT_KEYS = ('avatar', 'refaudio', 'reftext', 'custom_config', 'action_pack')


def load_shop_configs() -> dict:
    raw = ''
    cfg_file = os.environ.get('LIVE_SHOP_CONFIG_FILE', '')
    if cfg_file:
        if os.path.isfile(cfg_file):
            with open(cfg_file, encoding='utf-8') as fh:
                raw = fh.read()
        else:
            logger.warning('LIVE_SHOP_CONFIG_FILE not found: %s', cfg_file)
    elif os.environ.get('LIVE_SHOP_CONFIG'):
        raw = os.environ['LIVE_SHOP_CONFIG']
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        logger.exception('Invalid LIVE_SHOP_CONFIG')
        return {}
    if not isinstance(data, dict):
        logger.warning('LIVE_SHOP_CONFIG must be an object')
        return {}
    out = {}
    for shop_id, cfg in data.items():
        if not isinstance(cfg, dict):
            continue
        item = {k: v for k, v in cfg.items() if k in OPT_KEYS}
        cc = item.get('custom_config')
        if isinstance(cc, (dict, list)):
            item['custom_config'] = json.dumps(cc)
        if 'action_pack' not in item:
            item['action_pack'] = cc.get('action_pack') if isinstance(cc, dict) else None
        out[str(shop_id)] = item
    return out
