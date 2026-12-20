"""Public share links and TikTok failures, with network and yt-dlp boundaries isolated."""
import io
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import requests

import app
from downloader import VideoDownloader
from utils import extract_url_from_text, get_platform_name


NOTE = '6ad9f7db000000003103662e'
PAGE = f'https://www.xiaohongshu.com/discovery/item/{NOTE}?xsec_token=a%2Bb&xsec_source=app_share'
TT = 'https://www.tiktok.com/@example/video/7206382937372134662'
BLOCKED = 'ERROR: [TikTok] 7206382937372134662: Your IP address is blocked from accessing this post'
VIDEO = 'https://sns-video-v6.xhscdn.com/clip.mp4'


def response(body='', location=None):
    r = requests.Response()
    r.status_code = 302 if location else 200
    if location:
        r.headers['Location'] = location
    r._content = body.encode()
    r._content_consumed = True
    r.encoding = 'utf-8'
    return r


def mobile(note_id=NOTE, kind='video', url=VIDEO):
    note = {'noteId': note_id, 'title': 'undefined 的旅行', 'type': kind, 'video': {'media': {
        'stream': {
            'h265': [dict(masterUrl='https://media.xhscdn.com/h265', width=1080, height=1920)],
            'h264': [dict(masterUrl=url, duration=19806, size=3024854, width=720, height=960)],
        }}}}
    data = json.dumps({'noteData': {'data': {'noteData': note}}}, ensure_ascii=False)
    return response('<script>window.__INITIAL_STATE__={"x":undefined,' + data[1:] + '</script>')


def tiktok_page(status):
    state = {'__DEFAULT_SCOPE__': {'webapp.video-detail': {'statusCode': 10204, 'statusMsg': status}}}
    return response('<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
                    + json.dumps(state) + '</script>')


class PublicMediaTests(unittest.TestCase):
    def setUp(self):
        self.dl = VideoDownloader()
        self.dl.local_cookie_file = None
        self.dl.proxy_manager.get_proxies = lambda: []
        self.run_cli = self.enterContext(patch('downloader.subprocess.run',
            return_value=subprocess.CompletedProcess([], 1, '', 'ERROR: Unsupported URL')))
        self.get = self.enterContext(patch('requests.get'))

    def test_mobile_share_resolves_both_domains_without_losing_query(self):
        for host in ['xhslink.cn', 'xhslink.com']:
            links = {f'https://{host}/o/abc': response(location=PAGE),
                     PAGE: mobile(url=VIDEO.replace('https:', 'http:'))}
            def get(url, **kwargs):
                self.assertFalse(kwargs.get('allow_redirects', True))
                return links[url]
            self.get.side_effect = get
            result = self.dl.parse_video_info(f'分享 http://{host}/o/abc，复制打开小红书')
            self.assertTrue(result['success'], result)
            info = result['video_info']
            self.assertEqual(info['url'], VIDEO)
            self.assertEqual(info['title'], 'undefined 的旅行')
            self.assertEqual(info['platform'], '小红书')
            self.assertEqual(info['size'], 3024854)
            self.assertEqual(int(info['duration']), 19)
            self.assertFalse(info['is_dash'])

    def test_rednote_region_redirect_and_cdn(self):
        rednote = PAGE.replace('xiaohongshu.com', 'rednote.com')
        media = 'https://sns-v11.rednotecdn.com/stream/clip.mp4'
        self.get.side_effect = [response(location=PAGE), response(location=rednote), mobile(url=media)]
        info = self.dl.parse_video_info('https://xhslink.cn/o/abc')['video_info']
        self.assertEqual(info['url'], media)
        self.assertEqual(app._platform_from_media_url(media), 'xiaohongshu')
        self.assertEqual(app.get_platform_referer(media), 'https://www.rednote.com/')

    def test_regional_error_retries_only_same_public_note(self):
        rednote = PAGE.replace('xiaohongshu.com', 'rednote.com')
        self.dl.proxy_manager.get_proxies = lambda: ['socks5://example.org:1080']
        self.get.side_effect = [response(location=PAGE), response(location=rednote),
                                response(location='/website-login/error?error_code=300011')]
        with patch('curl_cffi.requests.get', return_value=mobile()) as retry:
            result = self.dl.parse_video_info('https://xhslink.cn/o/abc')
        self.assertTrue(result['success'], result)
        self.assertEqual(retry.call_args.args[0], rednote)
        self.assertFalse(retry.call_args.kwargs['allow_redirects'])
        self.assertEqual(retry.call_args.kwargs['proxy'], 'socks5://example.org:1080')
        self.assertNotIn('cookies', retry.call_args.kwargs)

    def test_share_timeout_retries_proxy_but_rejects_mismatched_note(self):
        self.dl.proxy_manager.get_proxies = lambda: ['socks5://example.org:1080']
        self.get.side_effect = [response(location=PAGE), requests.Timeout()]
        with patch('curl_cffi.requests.get', return_value=mobile('0' * 24)) as retry:
            result = self.dl.parse_video_info('https://xhslink.cn/o/abc')
        self.assertEqual(retry.call_count, 1)
        self.assertFalse(result['success'])
        self.assertNotIn('example.org', result['error'])

    def test_second_redirect_cannot_change_note_or_domain(self):
        for target in (PAGE.replace(NOTE, '1' * 24), PAGE.replace('xiaohongshu.com', 'example.org')):
            self.get.side_effect = [response(location=PAGE), response(location=target)]
            self.assertFalse(self.dl.parse_video_info('https://xhslink.cn/o/abc')['success'])

    def test_public_video_never_uses_untrusted_cdn(self):
        self.get.side_effect = [response(location=PAGE), mobile(url='https://xhscdn.com.example.net/file')]
        self.assertEqual(self.dl.parse_video_info('https://xhslink.cn/o/abc')['video_info']['url'],
                         'https://media.xhscdn.com/h265')

    def test_share_text_without_protocol(self):
        self.assertEqual(extract_url_from_text('新视频 xhslink.cn/o/abc 复制打开')[1],
                         'https://xhslink.cn/o/abc')

    def test_cn_share_priority_and_download_stats(self):
        link = 'https://xhslink.cn/o/abc'
        self.assertEqual(extract_url_from_text('https://example.org 分享 ' + link)[1], link)
        self.assertEqual(get_platform_name(link), '小红书')
        self.assertEqual(app.detect_platform(link), 'xiaohongshu')

    def test_share_never_follows_foreign_redirect_or_returns_mismatched_note(self):
        for target in ('https://www.xiaohongshu.com.evil.example/explore/' + NOTE,
                       'https://www.xiaohongshu.com@evil.example/explore/' + NOTE,
                       'https://www.xiaohongshu.com:8000/explore/' + NOTE):
            self.get.side_effect = [response(location=target)]
            result = self.dl.parse_video_info('https://xhslink.com/o/abc')
            self.assertFalse(result['success'])
            self.assertIn('小红书', result['error'])
        self.get.side_effect = [response(location=PAGE), mobile('0' * 24)]
        self.assertFalse(self.dl.parse_video_info('https://xhslink.cn/o/abc')['success'])

    def test_note_errors_distinguish_images_and_stale_links(self):
        for page, reason in [(mobile(kind='normal'), '图文'),
                             (response(location='/404/sec_expired'), '分享')]:
            self.get.side_effect = [response(location=PAGE), page]
            result = self.dl.parse_video_info('https://xhslink.cn/o/abc')
            self.assertFalse(result['success'])
            self.assertIn(reason, result['error'])
            self.assertNotIn('xsec_token', result['error'])

    def test_deleted_or_private_is_not_reported_as_blocked_ip(self):
        self.run_cli.return_value = subprocess.CompletedProcess([], 1, '', BLOCKED)
        for status, reason in [('author_invalid,status_deleted', '删除'), ('status_self_see', '私密')]:
            self.get.return_value = tiktok_page(status)
            result = self.dl.parse_video_info(TT)
            self.assertIn(reason, result['error'])
            self.assertNotIn('IP', result['error'])

    def test_transient_tiktok_errors_try_next_route(self):
        self.dl.proxy_manager.get_proxies = lambda: ['socks5://example.org']
        self.get.return_value = response('no metadata')
        for failure in (BLOCKED, 'HTTP Error 403', subprocess.TimeoutExpired('yt-dlp', 30)):
            self.run_cli.side_effect = [
                subprocess.CompletedProcess([], 1, '', failure) if isinstance(failure, str) else failure,
                subprocess.CompletedProcess([], 0, json.dumps(dict(title='clip', url='https://v.tiktok.com/clip',
                    extractor_key='TikTok', duration=8)), '')]
            result = self.dl.parse_video_info(TT)
            self.assertTrue(result['success'], result)
            self.assertEqual(result['video_info']['page_url'], TT)

    def test_unknown_10204_does_not_claim_ip_block(self):
        self.get.side_effect = requests.Timeout()
        self.run_cli.return_value = subprocess.CompletedProcess([], 1, '', BLOCKED)
        result = self.dl.parse_video_info(TT)
        self.assertFalse(result['success'])
        self.assertNotIn('IP', result['error'])

    def test_tiktok_job_recovers_after_ambiguous_10204(self):
        self.get.return_value = response('no metadata')
        class Process:
            def __init__(self, cmd, **kwargs):
                self.fail = 'socks5://example.org' in cmd
                self.stdout = io.StringIO(BLOCKED if self.fail else '')
                if not self.fail:
                    with open(cmd[cmd.index('-o') + 1].replace('%(ext)s', 'mp4'), 'wb') as f:
                        f.write(b'clip')
            def wait(self, timeout=None):
                return int(self.fail)
        with tempfile.TemporaryDirectory() as folder, patch.object(app, 'downloader', self.dl), \
                patch.dict(app.download_jobs, {'tt': dict(job_dir=folder, platform='tiktok',
                    url=TT, quality='best', filename='clip.mp4')}), patch('subprocess.Popen', Process):
            self.dl.proxy_manager.get_proxies = lambda: ['socks5://example.org']
            app._run_download_job('tt')
            job = app.download_jobs['tt']
            self.assertEqual(job['status'], 'ready', job)
            self.assertEqual(job['file_size'], 4)
