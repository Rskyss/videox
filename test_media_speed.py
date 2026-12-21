"""YouTube 线路选择与 Twitter/X 实际媒体大小回归测试。"""
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import app
from downloader import VideoDownloader


class MediaSpeedTests(unittest.TestCase):
    def setUp(self):
        self.dl = VideoDownloader()
        self.dl.local_cookie_file = None
        self.dl.proxy_manager.get_proxies = lambda: ['socks5://example.org:1080']
        self.dl._resolve_cookie_browser = Mock(return_value=None)
        self.run = self.enterContext(patch('downloader.subprocess.run'))
        self.youtube = 'https://www.youtube.com/watch?v=12345678901'
        self.meta = subprocess.CompletedProcess([], 0, json.dumps(
            dict(id='12345678901', title='Title', duration=24, thumbnail='img')), '')
        self.media = 'https://video.twimg.com/ext_tw_video/123/vid/clip.mp4?tag=1'

    def test_youtube_parses_metadata_without_proxy_or_manifest(self):
        self.run.return_value = self.meta
        result = self.dl.parse_video_info(self.youtube)
        self.assertEqual(result['video_info']['duration'], 24)
        self.assertEqual(result['video_info']['ext'], 'mp4')
        self.run.assert_called_once()
        cmd = self.run.call_args.args[0]
        self.assertNotIn('socks5://example.org:1080', cmd)
        self.assertIn('skip=hls,dash', cmd[cmd.index('--extractor-args') + 1])

    def test_youtube_timeout_moves_to_configured_proxy(self):
        self.run.side_effect = [subprocess.TimeoutExpired('yt-dlp', 10), self.meta]
        result = self.dl.parse_video_info(self.youtube)
        self.assertTrue(result['success'], result)
        self.assertEqual(self.run.call_count, 2)
        self.assertIn('socks5://example.org:1080', self.run.call_args.args[0])

    def test_metadata_retries_fit_inside_http_timeout(self):
        self.dl.proxy_manager.get_proxies = lambda: ['socks5://a.invalid', 'socks5://b.invalid']
        clock = self.enterContext(patch('downloader.monotonic', return_value=0))
        def expire(cmd, **kwargs):
            clock.return_value += kwargs['timeout']
            raise subprocess.TimeoutExpired('yt-dlp', kwargs['timeout'])
        self.run.side_effect = expire
        result = self.dl.parse_video_info(self.youtube)
        self.assertFalse(result['success'])
        self.assertGreater(self.run.call_count, 1)
        self.assertLessEqual(sum(c.kwargs['timeout'] for c in self.run.call_args_list), 50)

    def test_youtube_worker_downloads_direct_first_then_uses_proxy_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'downloader', self.dl), \
                patch('app.subprocess.Popen') as launch:
            job_id = 'test-speed'
            app.download_jobs[job_id] = dict(status='queued', platform='youtube',
                job_dir=tmp, quality='720', url=self.youtube)
            self.addCleanup(app.download_jobs.pop, job_id, None)
            def start(cmd, **kwargs):
                process = Mock()
                if launch.call_count == 1:
                    process.stdout.readline.side_effect = ['ERROR: Network timeout', '']
                    process.wait.return_value = 1
                else:
                    process.stdout.readline.return_value = ''
                    process.wait.return_value = 0
                    with open(os.path.join(tmp, 'video.mp4'), 'wb') as out:
                        out.write(b'media')
                return process
            launch.side_effect = start
            app._run_download_job(job_id)
            self.assertEqual(app.download_jobs[job_id]['status'], 'ready')
            first, second = [c.args[0] for c in launch.call_args_list]
            self.assertNotIn('socks5://example.org:1080', first)
            self.assertIn('socks5://example.org:1080', second)
            for cmd in (first, second):
                self.assertIn('height<=720', cmd[cmd.index('-f') + 1])
                self.assertNotIn('skip=hls,dash', ' '.join(cmd))

    def test_legacy_youtube_download_retries_network_errors(self):
        def run(cmd, **kwargs):
            if self.run.call_count == 1:
                return subprocess.CompletedProcess(cmd, 1, '', 'ERROR: connection timed out')
            with open(cmd[cmd.index('-o') + 1].replace('%(ext)s', 'mp4'), 'wb') as output:
                output.write(b'movie')
            return subprocess.CompletedProcess(cmd, 0, '', '')
        self.run.side_effect = run
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'downloader', self.dl), \
                patch('app.tempfile.gettempdir', return_value=tmp), patch('app._track_web_download'), \
                app.app.test_request_context('/'):
            response = app.app.make_response(app.download_with_ytdlp(self.youtube, 'test.mp4'))
            with response:
                self.assertEqual(response.data, b'movie')
        self.assertNotIn('socks5://example.org:1080', self.run.call_args_list[0].args[0])
        self.assertIn('socks5://example.org:1080', self.run.call_args_list[1].args[0])

    def twitter_info(self, **kwargs):
        data = dict(url=self.media, extractor_key='Twitter', title='Clip',
                    filesize_approx=6113744, duration=22, ext='mp4',
                    formats=[dict(protocol='https', filesize=9999999, vcodec='avc1')])
        data.update(kwargs)
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(data), '')
        return self.dl.parse_video_info('https://x.com/example/status/123')['video_info']

    @staticmethod
    def response(status, **headers):
        r = requests.Response()
        r.status_code = status
        r.headers.update({'Content-Type': 'video/mp4', **headers})
        r._content_consumed = True
        return r

    @patch('downloader.requests.head')
    def test_twitter_size_from_selected_file_not_bitrate(self, head):
        head.return_value = self.response(200, **{'Content-Length': '2234454'})
        info = self.twitter_info()
        self.assertEqual((info['size'], info['size_readable']), (2234454, '2.13 MB'))
        self.assertEqual(head.call_args.args[0], self.media)
        self.assertFalse(head.call_args.kwargs['allow_redirects'])

    @patch('downloader.requests.get')
    @patch('downloader.requests.head')
    def test_twitter_range_fallback_uses_total_not_one_byte(self, head, get):
        head.return_value = self.response(405)
        get.return_value = self.response(206, **{'Content-Length': '1', 'Content-Range': 'bytes 0-0/300001'})
        self.assertEqual(self.twitter_info()['size'], 300001)
        self.assertEqual(get.call_args.kwargs['headers']['Range'], 'bytes=0-0')
        self.assertTrue(get.call_args.kwargs['stream'])
        self.assertFalse(get.call_args.kwargs['allow_redirects'])

    @patch('downloader.requests.get', side_effect=requests.Timeout)
    @patch('downloader.requests.head', side_effect=requests.Timeout)
    def test_twitter_missing_size_is_unknown_not_another_format(self, head, get):
        info = self.twitter_info(filesize_approx=None)
        self.assertEqual((info['size'], info['size_readable']), (0, 'Unknown'))
        self.assertEqual(self.twitter_info()['size'], 0)

    @patch('downloader.requests.head')
    def test_twitter_never_uses_playlist_length_as_file_size(self, head):
        info = self.twitter_info(url='https://video.twimg.com/live/list.m3u8', filesize=1234)
        self.assertEqual(info['size'], 0)
        head.assert_not_called()

    @patch('downloader.requests.head')
    def test_twitter_exact_selected_size_survives_probe_failure(self, head):
        head.side_effect = requests.Timeout()
        self.assertEqual(self.twitter_info(filesize=31123)['size'], 31123)

    @patch('downloader.requests.get')
    @patch('downloader.requests.head')
    def test_twitter_does_not_probe_untrusted_hosts_or_manifests(self, head, get):
        for url in ['https://video.twimg.com.example.org/video.mp4',
                    'https://video.twimg.com/playlist.m3u8', 'https://video.twimg.com@other.example/clip.mp4']:
            self.assertEqual(self.twitter_info(url=url)['size'], 0)
        head.assert_not_called()
        get.assert_not_called()
