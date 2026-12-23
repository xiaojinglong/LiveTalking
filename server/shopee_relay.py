"""Relay an existing LiveTalking feed using a Shopee session response.

Run via python -m server.shopee_relay. Credentials come from JSON on stdin,
not CLI arguments to this module. Only run on a trusted host: FFmpeg needs
access to the stream key and its process arguments may be visible locally.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from urllib.parse import urlsplit


SOURCE = 'rtsp://127.0.0.1:8556/live/stream'
MAX_JSON = 128 * 1024
SHOPEE_DOMAINS = ('shopee.cn', 'shopee.co.th', 'shopee.sg', 'shopee.com')

# Shopee 推流画面参数：默认 6 Mbps CBR、faster 档。此前 2500k + veryfast 在
# 544×960 上已经偏软，放大到 720×1280 / 1080×1920 时文字与商品边缘会明显发糊。
# 可用环境变量覆盖：LIVE_RELAY_VIDEO_BITRATE / MAXRATE / BUFSIZE / PRESET。
def _env(name: str, default: str) -> str:
    value = os.environ.get(name, '').strip()
    return value or default


VIDEO_BITRATE = _env('LIVE_RELAY_VIDEO_BITRATE', '6000k')
VIDEO_MAXRATE = _env('LIVE_RELAY_VIDEO_MAXRATE', VIDEO_BITRATE)
VIDEO_BUFSIZE = _env('LIVE_RELAY_VIDEO_BUFSIZE', '12000k')
# faster 画质略优，但 3 店并发 1080p 时 CPU 会吃紧；默认 veryfast 在 6 Mbps 下
# 画质差距很小，单店/弱网要求更高压缩率时可设 LIVE_RELAY_VIDEO_PRESET=faster。
VIDEO_PRESET = _env('LIVE_RELAY_VIDEO_PRESET', 'veryfast')


@dataclass(frozen=True)
class Destination:
    session_id: int
    ingest: str
    key: str = field(repr=False)


def parse_destination(payload, *, session_id, allowed_statuses, allow_production=False,
                      domain_id=None):
    if not isinstance(payload, dict) or payload.get('error', '') != '':
        raise ValueError('Shopee API returned an error or invalid response')
    record = payload.get('response')
    if not isinstance(record, dict):
        raise ValueError('Missing Shopee response object')
    actual_id = record.get('session_id')
    if type(actual_id) is not int or actual_id <= 0 or actual_id != session_id:
        raise ValueError('Shopee session ID does not match the requested session')
    status = record.get('status')
    if type(status) is not int or status not in allowed_statuses:
        raise ValueError('Shopee session is not in an explicitly allowed push status')
    ended_at = record.get('end_time')
    if type(ended_at) is not int or ended_at != 0:
        raise ValueError('Shopee session has ended or its end time is invalid')
    is_test = record.get('is_test')
    if type(is_test) is not bool or (not is_test and not allow_production):
        raise ValueError('Production streaming requires --allow-production')

    entries = record.get('stream_url_list')
    if not isinstance(entries, list) or not all(isinstance(x, dict) for x in entries):
        raise ValueError('Invalid Shopee stream URL list')
    selected = [x for x in entries if domain_id is None or x.get('domain_id') == domain_id]
    if len(selected) != 1:
        raise ValueError('Expected exactly one stream endpoint; select with --domain-id')
    ingest, key = selected[0].get('push_url'), selected[0].get('push_key')
    if not isinstance(ingest, str) or not re.fullmatch(r'[ -~]+', ingest) or ' ' in ingest:
        raise ValueError('Invalid Shopee ingest URL')
    try:
        url = urlsplit(ingest)
        host = url.hostname or ''
        valid_port = url.port is None or 1 <= url.port <= 65535
    except ValueError:
        raise ValueError('Invalid Shopee ingest URL') from None
    if (url.scheme not in ('rtmp', 'rtmps') or not valid_port
            or not re.fullmatch(r'[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?)+', host)
            or not any(host.endswith('.' + domain) for domain in SHOPEE_DOMAINS)
            or url.username is not None or url.password is not None
            or '?' in ingest or '#' in ingest or '\\' in ingest
            or not re.fullmatch(r'(?:/[A-Za-z0-9_-]+)+/?', url.path)):
        raise ValueError('Expected an RTMP(S) URL on a supported Shopee ingest domain')
    # Preserve the entire opaque stream key byte-for-byte, including its query.
    if (not isinstance(key, str) or not re.fullmatch(r'[!-~]+', key)
            or key.startswith(('-', '/')) or '#' in key or '\\' in key):
        raise ValueError('Invalid Shopee stream key')
    return Destination(actual_id, ingest.rstrip('/'), key)


def build_command(destination, ffmpeg='ffmpeg', source=SOURCE, *,
                  video_bitrate=None, video_maxrate=None, video_bufsize=None,
                  preset=None):
    bitrate = video_bitrate or VIDEO_BITRATE
    maxrate = video_maxrate or video_bitrate or VIDEO_MAXRATE
    bufsize = video_bufsize or VIDEO_BUFSIZE
    preset = preset or VIDEO_PRESET
    return [
        ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'quiet',
        '-progress', 'pipe:1', '-stats_period', '5',
        '-rtsp_transport', 'tcp', '-i', source,
        '-map', '0:v:0', '-map', '0:a:0',
        '-c:v', 'libx264', '-preset', preset, '-tune', 'zerolatency',
        '-pix_fmt', 'yuv420p', '-r', '25', '-g', '50', '-bf', '0',
        '-b:v', bitrate, '-maxrate', maxrate, '-bufsize', bufsize,
        '-c:a', 'aac', '-ar', '44100', '-ac', '2', '-b:a', '128k',
        '-f', 'flv', '-flvflags', 'no_duration_filesize', '-rw_timeout', '8000000',
        # Explicitly use the whole ingest path as the app, not a stream name.
        '-rtmp_app', urlsplit(destination.ingest).path.lstrip('/'),
        '-rtmp_playpath', destination.key, destination.ingest,
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session-id', required=True, type=int)
    parser.add_argument('--allow-status', action='append', required=True, type=int,
                        help='Verified push-ready status; may be supplied more than once')
    parser.add_argument('--domain-id', type=int)
    parser.add_argument('--allow-production', action='store_true')
    parser.add_argument('--ffmpeg', default='ffmpeg')
    parser.add_argument('--source', default=SOURCE, help='Local RTSP source for this shop')
    parser.add_argument('--start', action='store_true', help='Actually publish; defaults to validation only')
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            raise ValueError('Shopee response exceeds size limit')
        dest = parse_destination(json.loads(raw), session_id=args.session_id,
                                 allowed_statuses=args.allow_status,
                                 allow_production=args.allow_production,
                                 domain_id=args.domain_id)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        print('Invalid Shopee response JSON', file=sys.stderr)
        return 2
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not args.start:
        print(f'Shopee session {dest.session_id}: validated; no media sent', flush=True)
        return 0

    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        child = subprocess.Popen(build_command(dest, args.ffmpeg, args.source), stdin=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, shell=False,
                                 env={k: v for k, v in os.environ.items() if k != 'FFREPORT'})
        print(f'Shopee session {dest.session_id}: relay process started', flush=True)
        while not stopping:
            try:
                code = child.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
        else:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            print(f'Shopee session {dest.session_id}: relay stopped', flush=True)
            return 0
    except OSError:
        print('Could not launch FFmpeg', file=sys.stderr)
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if code:
        print(f'Shopee relay exited ({code}); check local RTSP source and fresh credentials',
              file=sys.stderr)
    return 0 if code == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
