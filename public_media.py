"""Read public share pages without forwarding user cookies or arbitrary redirects."""
from contextlib import closing
import json
import re
from urllib.parse import urljoin, urlsplit

import requests
from curl_cffi import requests as curl_requests


XHS_SHORT_HOSTS = ('xhslink.com', 'xhslink.cn', 'www.xhslink.com', 'www.xhslink.cn')
XHS_UNAVAILABLE = '小红书分享链接已失效或笔记暂不可见，请从公开的视频笔记重新复制分享链接'
MOBILE_UA = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
             'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1')


class ShareError(ValueError):
    """A safe user-facing share error."""


def _cdn_url(value):
    if not isinstance(value, str):
        return ''
    parsed = urlsplit(value)
    if parsed.scheme in ('http', 'https') and re.fullmatch(r'[a-z0-9.-]+\.(?:xhscdn|rednotecdn)\.com', parsed.netloc, re.I):
        return parsed._replace(scheme='https').geturl()
    return ''


def _mobile_note(html):
    state = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>', html, re.S)
    if not state:
        return None
    # Only replace JS undefined values outside quoted strings, never evaluate scripts.
    data = re.sub(r'"(?:[^"\\]|\\.)*"|\bundefined\b',
                  lambda m: 'null' if m[0] == 'undefined' else m[0], state[1])
    return json.loads(data).get('noteData', {}).get('data', {}).get('noteData')


def _video_stream(note):
    streams = note.get('video', {}).get('media', {}).get('stream', {})
    for codec in ('h264', 'h265', 'av1'):
        for fmt in sorted(streams.get(codec) or [], key=lambda f: f.get('height') or 0, reverse=True):
            if fmt.get('format', 'mp4') != 'mp4':
                continue
            for candidate in [fmt.get('masterUrl'), *(fmt.get('backupUrls') or [])]:
                media = _cdn_url(candidate)
                if media:
                    return media, fmt
    return '', {}


def _xhs_public_page(url, proxies):
    """直连超时或区域站点返回临时错误时，用既有代理重试原始公开地址。"""
    options = dict(headers={'User-Agent': MOBILE_UA}, allow_redirects=False)
    try:
        page = requests.get(url, timeout=(4, 8), **options)
    except (requests.ConnectionError, requests.Timeout):
        if not proxies:
            raise
    else:
        location = urlsplit(page.headers.get('Location', ''))
        if not (proxies and page.is_redirect and urlsplit(url).hostname in ('www.rednote.com', 'rednote.com')
                and location.path == '/website-login/error'):
            return page
        page.close()

    # 代理偶尔在 SOCKS 握手时断开，限制每一跳的重试次数。
    for attempt in range(2):
        try:
            return curl_requests.get(url, proxy=proxies[attempt % len(proxies)],
                                     impersonate='safari_ios', timeout=6, **options)
        except curl_requests.exceptions.RequestException:
            if attempt:
                raise requests.ConnectionError('Public share temporarily unavailable') from None


def xhs_share_video(url, proxies=()):
    """Allow a short-link redirect and one regional redirect to the same note."""
    source = urlsplit(url)
    if source.netloc.lower() not in XHS_SHORT_HOSTS:
        raise ShareError(XHS_UNAVAILABLE)
    current = source._replace(scheme='https').geturl()
    note_id = None
    for hop in range(3):
        with closing(_xhs_public_page(current, proxies)) as page:
            if page.status_code == 200 and note_id:
                note = _mobile_note(page.content.decode('utf-8', 'replace'))
                break
            if page.status_code not in (301, 302, 303, 307, 308) or 'Location' not in page.headers or hop == 2:
                raise ShareError(XHS_UNAVAILABLE)
            target = urlsplit(urljoin(current, page.headers['Location']))
            match = re.fullmatch(r'/(?:discovery/item|explore)/([a-f0-9]{24})/?', target.path)
            if (target.scheme not in ('http', 'https')
                    or target.netloc.lower() not in ('www.xiaohongshu.com', 'xiaohongshu.com',
                                                     'www.rednote.com', 'rednote.com')
                    or not match or (note_id and note_id != match[1])):
                raise ShareError(XHS_UNAVAILABLE)
            note_id = match[1]
            current = target._replace(scheme='https', fragment='').geturl()
    if not note or note.get('noteId') != note_id:
        raise ShareError(XHS_UNAVAILABLE)
    if note.get('type') == 'normal':
        raise ShareError('这是一篇小红书图文笔记，请使用视频笔记的分享链接')
    media, fmt = _video_stream(note)
    if not media:
        raise ShareError('这条小红书笔记未提供可下载的视频，请检查分享链接是否仍可播放')
    images = note.get('imageList') or [{}]
    return dict(platform='小红书', title=note.get('title') or (note.get('desc') or '')[:80] or note_id,
                url=media, page_url=url, size=int(fmt.get('size') or 0),
                duration=int(fmt.get('duration') or 0) // 1000,
                thumbnail=_cdn_url(images[0].get('url')), ext='mp4', is_dash=False)


def tiktok_unavailable_reason(url):
    """yt-dlp maps several unrelated TikTok 10204 statuses to an IP block."""
    match = re.fullmatch(r'https?://(?:(?:www|m)\.)?tiktok\.com/(@[\w.-]+/video/\d+)/?(?:[?#].*)?', url)
    if not match:
        return ''
    try:
        with requests.get('https://www.tiktok.com/' + match[1], timeout=(3, 5),
                          allow_redirects=False) as page:
            if page.status_code != 200:
                return ''
            state = re.search(r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                              page.text, re.S)
            if not state:
                return ''
            detail = json.loads(state[1])['__DEFAULT_SCOPE__']['webapp.video-detail']
            flags = str(detail.get('statusMsg') or '').split(',')
            if 'status_deleted' in flags:
                return '该 TikTok 视频已删除或作者账号已失效，请更换公开视频链接'
            if 'status_self_see' in flags or detail.get('statusCode') in (10216, 10222):
                return '该 TikTok 视频为私密或仅作者可见，请更换公开视频链接'
    except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError):
        pass
    return ''
