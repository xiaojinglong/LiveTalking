import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from server import shopee_relay as relay


KEY = 'fake-stream?token=a%2Bb%3D&expires=123'
INGEST = 'rtmp://push.example.shopee.cn/livestreaming'
ARGS = ['--session-id', '123', '--allow-status', '42']


def payload(**overrides):
    return {'error': '', 'response': {
        'session_id': 123, 'status': 42, 'end_time': 0, 'is_test': True,
        'stream_url_list': [{'domain_id': 23, 'push_url': INGEST, 'push_key': KEY,
                             'play_url': 'https://example.invalid/watch?token=fake'}],
        **overrides,
    }}


class ShopeeRelayTest(unittest.TestCase):
    def parse(self, data, **kwargs):
        return relay.parse_destination(data, session_id=123, allowed_statuses={42}, **kwargs)

    def cli(self, raw, *args):
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(relay.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(raw))),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = relay.main([*ARGS, *args])
        self.assertNotIn(KEY, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_command_preserves_signed_key_and_uses_push_url(self):
        dest = self.parse(payload())
        argv = relay.build_command(dest)
        self.assertNotIn(KEY, repr(dest))
        self.assertEqual(argv[-5:], ['-rtmp_app', 'livestreaming', '-rtmp_playpath', KEY, INGEST])
        self.assertEqual(argv[argv.index('-i') + 1], relay.SOURCE)
        self.assertIn('0:v:0', argv)
        self.assertIn('0:a:0', argv)
        self.assertNotIn(payload()['response']['stream_url_list'][0]['play_url'], argv)

    def test_command_encodes_hd_bitrate_and_preset(self):
        argv = relay.build_command(self.parse(payload()))
        self.assertEqual(argv[argv.index('-preset') + 1], 'veryfast')
        self.assertEqual(argv[argv.index('-b:v') + 1], '6000k')
        self.assertEqual(argv[argv.index('-maxrate') + 1], '6000k')
        self.assertEqual(argv[argv.index('-bufsize') + 1], '12000k')
        custom = relay.build_command(self.parse(payload()), video_bitrate='4000k',
                                     preset='veryfast')
        self.assertEqual(custom[custom.index('-preset') + 1], 'veryfast')
        self.assertEqual(custom[custom.index('-b:v') + 1], '4000k')
        self.assertEqual(custom[custom.index('-maxrate') + 1], '4000k')

    def test_rtsp_input_has_no_listen_timeout_option(self):
        # FFmpeg 7+ reads -timeout as a listen-mode bind on the RTSP demuxer,
        # which fails playback with "Address already in use" on a busy source.
        argv = relay.build_command(self.parse(payload()))
        self.assertNotIn('-timeout', argv)
        self.assertNotIn('listen_timeout', argv)

    def test_rejects_wrong_or_ended_sessions(self):
        for overrides in ({'session_id': 124}, {'status': 0}, {'status': '42'},
                          {'end_time': 123}, {'end_time': None}, {'end_time': False},
                          {'is_test': None}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.parse(payload(**overrides))

    def test_selects_exactly_one_cdn(self):
        entries = payload()['response']['stream_url_list']
        entries.append(dict(entries[0], domain_id=24, push_key='fake-second-key'))
        data = payload(stream_url_list=entries)
        for domain_id in (None, 25):
            with self.assertRaises(ValueError):
                self.parse(data, domain_id=domain_id)
        self.assertEqual(self.parse(data, domain_id=24).key, 'fake-second-key')

    def test_rejects_non_ingest_urls(self):
        for url in ('https://push.example.shopee.cn/livestreaming',
                    'rtmp://shopee.cn.example.invalid/livestreaming',
                    'rtmp://example.invalid@push.example.shopee.cn/livestreaming',
                    INGEST + '?token=fake', INGEST + '/..'):
            data = payload()
            data['response']['stream_url_list'][0]['push_url'] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.parse(data)

    def test_validation_never_launches_ffmpeg(self):
        with patch.object(relay.subprocess, 'Popen') as popen:
            code, out, _ = self.cli(json.dumps(payload()).encode())
        self.assertEqual(code, 0)
        self.assertIn('no media sent', out)
        popen.assert_not_called()

    def test_production_rejected_even_with_start(self):
        raw = json.dumps(payload(is_test=False)).encode()
        with patch.object(relay.subprocess, 'Popen') as popen:
            self.assertEqual(self.cli(raw, '--start')[0], 2)
            self.assertEqual(self.cli(raw, '--allow-production')[0], 0)
        popen.assert_not_called()

    def test_malformed_and_oversized_input_never_launch_ffmpeg(self):
        with patch.object(relay.subprocess, 'Popen') as popen:
            for raw in (b'{', b' ' * (relay.MAX_JSON + 1)):
                self.assertEqual(self.cli(raw, '--start')[0], 2)
        popen.assert_not_called()

    def test_start_passes_opaque_key_without_shell_or_report(self):
        raw = json.dumps(payload()).encode()
        with (patch.dict(relay.os.environ, {'FFREPORT': 'file=report.log'}),
              patch.object(relay.subprocess, 'Popen') as popen):
            popen.return_value.wait.return_value = 0
            self.assertEqual(self.cli(raw, '--start')[0], 0)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][-2:], [KEY, INGEST])
        self.assertFalse(kwargs['shell'])
        self.assertNotIn('FFREPORT', kwargs['env'])


if __name__ == '__main__':
    unittest.main()
