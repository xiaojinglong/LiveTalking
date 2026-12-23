"""多店直播运维工具：一条命令新增/停用/换凭据，全程零重启。

所有店铺数据（Shopee 凭据、脚本、音色、动作包映射）保存在执行端私有目录
data/private/（0600），仅本机可访问；推流守护与编排守护会自动热加载配置。

用法：
  python -m server.multishop_ctl list
  python -m server.multishop_ctl add-shop shop_d /path/to/shop_d_session.json \
      --domain-id 23 --voice en-US-AriaNeural --actions
  python -m server.multishop_ctl set-cred shop_a /path/to/new_session.json
  python -m server.multishop_ctl stop-shop shop_d
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import urllib.request

BASE = os.environ.get('LIVE_CONTROL_BASE', 'http://127.0.0.1:8010')
PRIVATE_DIR = os.environ.get('LIVE_PRIVATE_DIR', '/opt/data/LiveTalking/data/private')
DEFAULT_SCRIPT = '/opt/data/LiveTalking/demo_script_en.txt'
DEFAULT_ACTION_PACK = {
    'avatar': 'wav2lip_host_action33_20261215',
    'bounds': [124, 182, 400, 516],
    'lower_start': 446,
    'step': 1,
}
DEFAULT_AVATAR = 'wav2lip_host_calm2_20261215'


def _read_json(path: str) -> dict:
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


def _write_json(path: str, data: dict) -> None:
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _check_cred(path: str) -> dict:
    if not os.path.isfile(path):
        raise FileNotFoundError(f'凭据文件不存在: {path}')
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise PermissionError(f'凭据文件权限过宽({oct(mode)})，请 chmod 600: {path}')
    data = _read_json(path)
    resp = data.get('response') if isinstance(data, dict) else None
    if not isinstance(resp, dict) or not isinstance(resp.get('session_id'), int):
        raise ValueError('凭据缺少 response.session_id，请传完整 Shopee session 响应')
    return data


def _post_control(payload: dict) -> dict:
    token = os.environ.get('LIVE_GATEWAY_TOKEN', '')
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['X-Gateway-Token'] = token
    req = urllib.request.Request(BASE + '/api/live/shops',
                                 data=json.dumps(payload).encode('utf-8'),
                                 headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


def _paths():
    return {
        'relay': os.path.join(PRIVATE_DIR, 'shops_relay.json'),
        'session': os.path.join(PRIVATE_DIR, 'shops_session.json'),
        'loop': os.path.join(PRIVATE_DIR, 'shops_loop.json'),
    }


def cmd_list(args):
    p = _paths()
    for name, path in p.items():
        data = _read_json(path) if os.path.isfile(path) else {}
        print(f'{name}: {", ".join(data) or "(空)"}')
    try:
        req = urllib.request.Request(BASE + '/api/live/shops')
        with urllib.request.urlopen(req, timeout=5) as resp:
            print('active_sessions:', ', '.join(json.load(resp)['data']['shops']) or '(空)')
    except Exception as e:
        print('active_sessions: 查询失败', e)


def cmd_add_shop(args):
    shop_id = args.shop_id
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', shop_id):
        raise ValueError('shop_id 仅允许字母、数字、下划线、连字符，长度 1-40')
    cred = _check_cred(args.cred_file)
    session_id = args.session_id or cred['response']['session_id']
    p = _paths()

    # 1. 私有凭据（0600，不进 Git）
    dest_cred = os.path.join(PRIVATE_DIR, f'{shop_id}.json')
    shutil.copyfile(args.cred_file, dest_cred)
    os.chmod(dest_cred, 0o600)

    # 2. relay 配置
    relay = _read_json(p['relay']) if os.path.isfile(p['relay']) else {}
    relay[shop_id] = {
        'cred_file': dest_cred,
        'session_id': session_id,
        'allow_status': args.allow_status,
        'domain_id': args.domain_id,
        'allow_production': True,
    }
    _write_json(p['relay'], relay)

    # 3. 会话配置（形象 + 动作包）
    session_cfg = _read_json(p['session']) if os.path.isfile(p['session']) else {}
    pack = None
    if args.actions:
        pack = json.loads(args.action_pack) if args.action_pack else DEFAULT_ACTION_PACK
    session_cfg[shop_id] = {'avatar': args.avatar, 'action_pack': pack}
    _write_json(p['session'], session_cfg)

    # 4. 编排配置（脚本 + 音色）
    loop = _read_json(p['loop']) if os.path.isfile(p['loop']) else {}
    loop[shop_id] = {
        'script': args.script,
        'voice': args.voice,
        'actions': args.actions,
        'gap': args.gap,
    }
    _write_json(p['loop'], loop)

    # 5. 动态创建渲染会话（若 8010 在线）
    try:
        res = _post_control({'action': 'start', 'shop_id': shop_id,
                             'params': session_cfg[shop_id]})
        print('control:', res)
    except Exception as e:
        print('control: 渲染服务暂不可达，配置已保存，服务启动后自动生效:', e)
    print(f'已添加 {shop_id}: session={session_id}, voice={args.voice}, actions={args.actions}')
    print('推流与编排守护将在 1 秒内热加载')


def cmd_set_cred(args):
    _check_cred(args.cred_file)
    dest_cred = os.path.join(PRIVATE_DIR, f'{args.shop_id}.json')
    shutil.copyfile(args.cred_file, dest_cred)
    os.chmod(dest_cred, 0o600)
    p = _paths()
    relay = _read_json(p['relay'])
    if args.shop_id in relay:
        relay[args.shop_id]['cred_file'] = dest_cred
        _write_json(p['relay'], relay)
    print(f'已更新 {args.shop_id} 凭据，relay 下一轮重连自动生效')


def cmd_stop_shop(args):
    shop_id = args.shop_id
    p = _paths()
    for path in p.values():
        if os.path.isfile(path):
            data = _read_json(path)
            if shop_id in data:
                del data[shop_id]
                _write_json(path, data)
    cred = os.path.join(PRIVATE_DIR, f'{shop_id}.json')
    if os.path.isfile(cred):
        os.replace(cred, cred + '.disabled')
    try:
        print('control:', _post_control({'action': 'stop', 'shop_id': shop_id}))
    except Exception as e:
        print('control: 渲染服务暂不可达:', e)
    print(f'已停用 {shop_id}，守护将在 1 秒内热加载')


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list').set_defaults(handler=cmd_list)
    a = sub.add_parser('add-shop')
    a.add_argument('shop_id')
    a.add_argument('cred_file')
    a.add_argument('--session-id', type=int)
    a.add_argument('--domain-id', type=int, default=23)
    a.add_argument('--allow-status', action='append', type=int, default=[0])
    a.add_argument('--voice', default='en-US-AriaNeural')
    a.add_argument('--script', default=DEFAULT_SCRIPT)
    a.add_argument('--avatar', default=DEFAULT_AVATAR)
    a.add_argument('--action-pack', default='', help='JSON 动作包配置；留空用默认 1 号充电宝包')
    a.add_argument('--no-actions', dest='actions', action='store_false')
    a.set_defaults(actions=True, gap=0.2, handler=cmd_add_shop)
    c = sub.add_parser('set-cred')
    c.add_argument('shop_id')
    c.add_argument('cred_file')
    c.set_defaults(handler=cmd_set_cred)
    s = sub.add_parser('stop-shop')
    s.add_argument('shop_id')
    s.set_defaults(handler=cmd_stop_shop)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.handler(args)
    return 0


if __name__ == '__main__':
    sys.exit(main())
