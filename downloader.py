"""
下载服务模块
负责调用 yt-dlp 下载视频
"""

import subprocess
import os
import re
import json
import requests
import sys
from pathlib import Path
from time import monotonic
from typing import Dict, Generator, Optional, List
from urllib.parse import urlparse
from datetime import datetime, timedelta

import browser_cookie3

# 获取 yt-dlp 命令路径
def get_ytdlp_command():
    """获取 yt-dlp 命令的完整路径"""
    # 优先使用当前Python解释器对应的yt-dlp
    python_bin_dir = os.path.dirname(sys.executable)
    current_ytdlp = os.path.join(python_bin_dir, 'yt-dlp')
    if os.path.exists(current_ytdlp):
        return current_ytdlp
    # 其次使用虚拟环境中的 yt-dlp
    if hasattr(sys, 'real_prefix') or (hasattr(sys, 'base_prefix') and sys.base_prefix != sys.prefix):
        venv_ytdlp = os.path.join(sys.prefix, 'bin', 'yt-dlp')
        if os.path.exists(venv_ytdlp):
            return venv_ytdlp
    # 使用系统的 yt-dlp
    return 'yt-dlp'

YTDLP_CMD = get_ytdlp_command()
# Twitter/X：优先 http(s) 渐进式 mp4，避免默认走到 HLS 多分片
TWITTER_FORMAT_SELECTOR = 'best[protocol^=http][protocol!*=m3u8]/best'

from utils import (
    is_twitter_url,
    validate_url,
    validate_path,
    extract_url_from_text,
)
from douyin_service import DouyinService, DouyinDownloadError
from douyin_parser import DouyinParser
from public_media import (
    ShareError, XHS_SHORT_HOSTS, XHS_UNAVAILABLE, xhs_share_video, tiktok_unavailable_reason,
)

AUTO_COOKIE_DOMAINS = (
    'douyin.com',
    'tiktok.com',
    'kuaishou.com',
    'xiaohongshu.com',
    'xhslink.com',
    'xhslink.cn',
    'youtube.com',
    'youtu.be',
    'bilibili.com',
    'b23.tv'
)

DEFAULT_COOKIE_BROWSERS = ['chrome', 'edge', 'firefox', 'safari', 'brave', 'chromium']

BROWSER_COOKIE_LOADERS = {
    name: getattr(browser_cookie3, name, None)
    for name in DEFAULT_COOKIE_BROWSERS
}

LOCAL_COOKIES_FILE = Path(__file__).resolve().parent / "cookies.txt"

DOUYIN_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1"
)

PROXY_URL_PATTERN = re.compile(
    r'(?i)\b(?:https?|socks5h?|socks5)://[^\s\]\)]+',
)


def sanitize_sensitive_output(message: str) -> str:
    """隐藏 yt-dlp 错误中可能包含的带认证代理地址。"""
    return PROXY_URL_PATTERN.sub('<proxy-redacted>', str(message or ''))


def ytdlp_subprocess_env() -> Dict[str, str]:
    """避免 PM2 的 Node IPC 变量让 yt-dlp 的 Node 求解器异常退出。"""
    env = os.environ.copy()
    for key in ('NODE_CHANNEL_FD', 'NODE_CHANNEL_SERIALIZATION_MODE', 'NODE_UNIQUE_ID'):
        env.pop(key, None)
    return env


class ProxyManager:
    """代理管理器 - 从环境变量读取代理配置"""

    def get_residential_proxy(self) -> str:
        """获取住宅代理 (YouTube专用)，从环境变量 IPROYAL_PROXY 读取"""
        return os.environ.get('IPROYAL_PROXY', '')

    def get_proxies(self) -> List[str]:
        """按已验证线路优先级返回去重后的 YouTube 代理列表。"""
        proxies = []
        for env_name in ('YOUTUBE_PROXY', 'IPROYAL_PROXY'):
            proxy_env = os.environ.get(env_name, '')
            for proxy in proxy_env.split(','):
                proxy = proxy.strip()
                if proxy and proxy not in proxies:
                    proxies.append(proxy)
        return proxies

    def get_next_proxy(self) -> Optional[str]:
        """获取第一个可用代理"""
        proxies = self.get_proxies()
        return proxies[0] if proxies else None


def _twitter_media_size(media_url: str, exact_size: int = 0) -> int:
    """只查询选中的公开 MP4，不跟随跳转或下载文件体。"""
    parsed = urlparse(media_url)
    if (parsed.scheme != 'https' or parsed.netloc.lower() != 'video.twimg.com'
            or not parsed.path.lower().endswith('.mp4')):
        return 0

    if isinstance(exact_size, int) and exact_size > 0:
        return exact_size

    headers = {'Accept-Encoding': 'identity', 'Referer': 'https://twitter.com/'}
    for method in ('HEAD', 'GET'):
        try:
            if method == 'HEAD':
                response = requests.head(media_url, headers=headers, allow_redirects=False, timeout=1.5)
            else:
                response = requests.get(media_url, headers={**headers, 'Range': 'bytes=0-0'},
                                        stream=True, allow_redirects=False, timeout=1.5)
            with response:
                if response.status_code in (405, 501):
                    continue
                content_type = response.headers.get('Content-Type', '').split(';')[0].lower()
                if content_type and content_type not in ('video/mp4', 'application/octet-stream'):
                    return 0
                if response.status_code == 206:
                    match = re.fullmatch(r'bytes 0-0/([0-9]+)', response.headers.get('Content-Range', ''), re.I)
                    return int(match[1]) if match else 0
                if response.status_code != 200:
                    return 0
                size = int(response.headers.get('Content-Length') or 0)
                if size > 0:
                    return size
        except (requests.RequestException, ValueError):
            return 0
    return 0


class VideoDownloader:
    def __init__(self):
        self.cookie_browser_order = self._load_cookie_browser_order()
        self.douyin_headers = [
            "--user-agent", DOUYIN_UA,
            "--referer", "https://www.douyin.com/"
        ]
        self.douyin_service = DouyinService()
        self.douyin_parser = DouyinParser()
        self.local_cookie_file = LOCAL_COOKIES_FILE
        self.proxy_manager = ProxyManager()

    def youtube_proxies(self):
        """优先使用直连，网络异常时再使用配置的代理。"""
        return [None, *self.proxy_manager.get_proxies()[:3]]

    def youtube_args(
        self,
        proxy: Optional[str] = None,
        client: str = 'web_safari',
    ) -> List[str]:
        """返回服务器上已验证可用的现代 YouTube 提取参数。"""
        args = [
            '--js-runtimes', 'node',
            '--remote-components', 'ejs:github',
            '--extractor-args', f'youtube:player_client={client}',
            '--no-update',
        ]
        if proxy:
            args.extend(['--proxy', proxy])
        return args

    def download(self, url: str, directory: str, cookies_from_browser: str = None) -> Dict:
        url_extracted, extracted_url, extract_error = extract_url_from_text(url)
        if not url_extracted:
            return {
                'success': False,
                'message': '链接提取失败',
                'error': extract_error
            }
        url = extracted_url
        url_valid, url_error = validate_url(url)
        if not url_valid:
            return {
                'success': False,
                'message': '链接验证失败',
                'error': url_error
            }
        path_valid, path_error = validate_path(directory)
        if not path_valid:
            return {
                'success': False,
                'message': '目录验证失败',
                'error': path_error
            }
        douyin_error_hint = None
        is_douyin = self.douyin_parser.is_douyin_url(url)
        if is_douyin:
            douyin_result = self.douyin_service.download(url, directory)
            if douyin_result['success']:
                return douyin_result
            douyin_error_hint = douyin_result.get('error') or douyin_result.get('message')

        # YouTube URL特殊处理：带重试和降级机制
        if self._is_youtube_url(url):
            return self._download_youtube_with_retry(url, directory, cookies_from_browser, is_douyin, douyin_error_hint)

        resolved_browser = self._resolve_cookie_browser(url, cookies_from_browser)
        output_template = os.path.join(directory, "%(title)s.%(ext)s")
        local_cookie = self._resolve_cookie_file(url)
        is_tiktok = self._is_tiktok_url(url)
        if is_tiktok:
            proxy_attempts = self.tiktok_routes()
        else:
            proxy_attempts = ['auto']

        last_error = ''
        try:
            for proxy in proxy_attempts:
                cmd = [YTDLP_CMD, url, "-o", output_template]
                if is_tiktok:
                    cmd.extend(self._platform_specific_args(url, proxy=proxy))
                else:
                    cmd.extend(self._platform_specific_args(url))
                if resolved_browser:
                    cmd.extend(["--cookies-from-browser", resolved_browser])
                if local_cookie:
                    cmd.extend(["--cookies", local_cookie])
                if is_twitter_url(url):
                    cmd.extend(["--extractor-args", "twitter:multiple_video=1"])
                    cmd.extend(["-f", TWITTER_FORMAT_SELECTOR])
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    env=ytdlp_subprocess_env(),
                )
                if result.returncode == 0:
                    return {
                        'success': True,
                        'message': '视频下载成功'
                    }
                last_error = result.stderr if result.stderr else result.stdout
                can_fallback = is_tiktok and proxy is not None and self.tiktok_retryable(last_error)
                if can_fallback:
                    continue
                break

            error_parsed = self.platform_error(url, last_error)
            if is_douyin:
                suggestions = self._get_douyin_download_suggestions(url)
                if douyin_error_hint:
                    error_parsed = f"DouyinService: {douyin_error_hint}\nyt-dlp: {error_parsed}\n\n💡 抖音下载建议:\n{suggestions}"
                else:
                    error_parsed = f"{error_parsed}\n\n{suggestions}"
            return {
                'success': False,
                'message': '下载失败',
                'error': error_parsed
            }
        except subprocess.TimeoutExpired:
            return {
                'success': False,
                'message': '下载超时',
                'error': '下载时间超过5分钟，请检查网络连接或视频大小'
            }
        except FileNotFoundError:
            return {
                'success': False,
                'message': 'yt-dlp 未安装',
                'error': '请先安装 yt-dlp 工具'
            }
        except Exception as e:
            return {
                'success': False,
                'message': '下载发生异常',
                'error': str(e)
            }

    def _download_youtube_with_retry(self, url: str, directory: str, cookies_from_browser: str = None, is_douyin: bool = False, douyin_error_hint: str = None) -> Dict:
        """
        YouTube 下载优先直连，失败后切换代理。
        """
        resolved_browser = self._resolve_cookie_browser(url, cookies_from_browser)
        output_template = os.path.join(directory, "%(title)s.%(ext)s")
        local_cookie = self._resolve_cookie_file(url)

        attempts = self.youtube_proxies()
        last_error = ''
        for proxy in attempts:
            cmd = [YTDLP_CMD, url, "-o", output_template]
            cmd.extend(self.youtube_args(proxy))
            if resolved_browser and not local_cookie:
                cmd.extend(["--cookies-from-browser", resolved_browser])
            if local_cookie:
                cmd.extend(["--cookies", local_cookie])
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=300,
                    env=ytdlp_subprocess_env(),
                )
                if result.returncode == 0:
                    return {'success': True, 'message': '视频下载成功'}
                last_error = result.stderr if result.stderr else result.stdout
            except subprocess.TimeoutExpired:
                last_error = '下载时间超过5分钟'
            except Exception as e:
                last_error = sanitize_sensitive_output(str(e))

        return {
            'success': False,
            'message': '下载失败',
            'error': self._parse_error(last_error),
        }

    def tiktok_routes(self):
        # Use the same bounded route list when parsing and when fetching the file.
        return self.proxy_manager.get_proxies()[:2] + [None]

    @staticmethod
    def tiktok_retryable(error):
        return any(token in error.lower() for token in (
            'ip address is blocked', 'status code 10204', 'proxy', 'socks',
            'timeout', 'timed out', 'curl: (97)', 'http error 403', 'http error 429',
            'connection', 'unable to download webpage', 'unexpected response',
            'requested format is not available', 'no video formats found',
        ))

    def platform_error(self, url, error):
        lower = (error or '').lower()
        if self._is_tiktok_url(url) and (
            'ip address is blocked' in lower or 'status code 10204' in lower
        ):
            return tiktok_unavailable_reason(url) or (
                'TikTok 暂未提供这条视频，请确认链接可公开播放或稍后重试'
            )
        return self._parse_error(error)

    def _parse_error(self, error_output: str) -> str:
        if not error_output:
            return "Unknown error"
        error_output = sanitize_sensitive_output(error_output)
        # 优先提取 ERROR 行，避免把 yt-dlp 版本 WARNING 当成失败原因返回给用户
        meaningful_lines = []
        for line in error_output.splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith('WARNING:') or s.startswith('WARNING'):
                continue
            if 'yt-dlp version' in s or 'strongly recommended' in s:
                continue
            if 'You installed yt-dlp' in s or 'suppress this warning' in s:
                continue
            meaningful_lines.append(s)
        if meaningful_lines:
            error_output = '\n'.join(meaningful_lines)
        error_lower = error_output.lower()
        dependency_errors = {
            'pycryptodome': '缺少 pycryptodome 依赖，运行 start.sh/start.bat 重新安装即可',
            'keyring': '缺少 keyring 依赖，运行 start.sh/start.bat 重新安装即可',
            'browser-cookie3': '缺少 browser-cookie3 依赖，运行 start.sh/start.bat 重新安装即可',
            'impersonate target': '服务器缺少浏览器模拟组件，请安装 requirements.txt 后重试',
            'could not find the default profile': '未找到浏览器登录信息，请确认已在该浏览器登录目标平台',
            'no such file or directory: cookies-from-browser': '浏览器 cookies 读取失败，请重新选择浏览器或确认已登录',
        }
        for key, message in dependency_errors.items():
            if key in error_lower:
                return message
        dns_tokens = (
            'failed to resolve',
            'name or service not known',
            'nodename nor servname provided',
            'temporary failure in name resolution',
        )
        if any(token in error_lower for token in dns_tokens):
            host_hint = None
            host_match = re.search(r"resolve ['\"]?([a-z0-9.-]+)", error_output, re.IGNORECASE)
            if host_match:
                host_hint = host_match.group(1).lower()
            target = host_hint or '目标域名'
            return f"无法解析 {target}，请检查本机网络/DNS 设置或开启系统代理后重试"
        if 'sign in to confirm' in error_lower or 'not a bot' in error_lower:
            return 'YouTube 触发人机验证，请更新 cookies.txt 后重试'
        if 'ip address is blocked' in error_lower or 'your ip address is blocked' in error_lower:
            return '当前出口 IP 被该平台限制，请检查代理配置后重试'
        ssl_drop_tokens = (
            'ssl', 'eof occurred', 'unexpected_eof_while_reading',
            'reset by peer', 'broken pipe', 'connection aborted',
        )
        if any(token in error_lower for token in ssl_drop_tokens):
            return '下载中途网络连接不稳定，多次重试仍失败，请稍后重试或更换网络/代理'
        auth_patterns = [
            'login required',
            'please log in',
            'account is limited',
            'http error 403',
            'access denied',
            'cookie required',
            'fresh cookies',
        ]
        if any(token in error_lower for token in auth_patterns):
            return '该平台要求浏览器保持登录，请先在浏览器中登录后重试'
        error_patterns = {
            'private': '视频为私有或已删除',
            'copyright': '视频因版权问题无法下载',
            'geo': '该视频在当前地区不可用',
            'network': '网络连接失败',
            'unavailable': '视频不可用',
            'unsupported': '不支持的网站或视频格式',
            'no video formats found': '未找到可下载的视频格式（可能是图文笔记或链接无效）',
            'no video could be found': (
                '这条推文里没有可下载的视频。'
                '若浏览器能正常播放，多半是登录可见内容，网页版暂不支持这类推文'
            ),
        }
        for pattern, message in error_patterns.items():
            if pattern in error_lower:
                return message
        return error_output[:200]

    def download_with_progress(self, url: str, directory: str, cookies_from_browser: str = None) -> Generator[Dict, None, None]:
        url_extracted, extracted_url, extract_error = extract_url_from_text(url)
        if not url_extracted:
            yield {
                'status': 'error',
                'message': '链接提取失败',
                'error': extract_error
            }
            return
        url = extracted_url
        url_valid, url_error = validate_url(url)
        if not url_valid:
            yield {
                'status': 'error',
                'message': '链接验证失败',
                'error': url_error
            }
            return
        path_valid, path_error = validate_path(directory)
        if not path_valid:
            yield {
                'status': 'error',
                'message': '目录验证失败',
                'error': path_error
            }
            return
        douyin_error_hint = None
        is_douyin = self.douyin_parser.is_douyin_url(url)
        if is_douyin:
            try:
                yield from self.douyin_service.download_with_progress(
                    url,
                    directory,
                    raise_on_error=True
                )
                return
            except DouyinDownloadError as exc:
                douyin_error_hint = str(exc)
                yield {
                    'status': 'progress',
                    'percent': 0,
                    'message': '抖音API通道暂不可用，正在切换到 yt-dlp 通道...'
                }
            except Exception as exc:
                douyin_error_hint = str(exc)
                yield {
                    'status': 'progress',
                    'percent': 0,
                    'message': '抖音API通道异常，正在切换到 yt-dlp 通道...'
                }
        # YouTube特殊处理：先尝试直连（不使用代理）
        is_youtube = self._is_youtube_url(url)
        resolved_browser = self._resolve_cookie_browser(url, cookies_from_browser)
        output_template = os.path.join(directory, "%(title)s.%(ext)s")
        local_cookie = self._resolve_cookie_file(url)

        is_tiktok = self._is_tiktok_url(url)
        attempts = []
        if is_youtube:
            attempts.extend(self.youtube_proxies())
        elif is_tiktok:
            attempts.extend(self.tiktok_routes())
        else:
            attempts.append(None)

        for attempt_index, proxy in enumerate(attempts):
            if (is_youtube or is_tiktok) and attempt_index > 0:
                yield {
                    'status': 'progress',
                    'percent': 0,
                    'message': '当前线路失败，正在切换下载线路...'
                }

            cmd = [YTDLP_CMD, url, "-o", output_template, "--newline"]
            # 根据策略添加YouTube参数
            if is_youtube:
                cmd.extend(self.youtube_args(proxy))
            elif is_tiktok:
                cmd.extend(self._platform_specific_args(url, proxy=proxy))
            else:
                cmd.extend(self._platform_specific_args(url))
            if resolved_browser and not local_cookie:
                cmd.extend(["--cookies-from-browser", resolved_browser])
            if local_cookie:
                cmd.extend(["--cookies", local_cookie])
            if is_twitter_url(url):
                cmd.extend(["--extractor-args", "twitter:multiple_video=1"])
                cmd.extend(["-f", TWITTER_FORMAT_SELECTOR])

            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    env=ytdlp_subprocess_env(),
                )
                all_output = []
                for line in process.stdout:
                    all_output.append(line)
                    progress_data = self._parse_progress(line)
                    if progress_data:
                        yield progress_data
                process.wait()
                if process.returncode == 0:
                    yield {
                        'status': 'complete',
                        'percent': 100,
                        'message': '视频下载成功'
                    }
                    return  # 成功后立即返回
                else:
                    # 如果还有其他尝试方式，继续尝试
                    if attempt_index < len(attempts) - 1:
                        continue
                    # 最后一次尝试也失败了
                    error_output = ''.join(all_output)
                    parsed_error = self.platform_error(url, error_output)
                    if is_douyin:
                        suggestions = self._get_douyin_download_suggestions(url)
                        parsed_error = f"{parsed_error}\n\n💡 抖音下载建议:\n{suggestions}"
                    yield {
                        'status': 'error',
                        'message': '下载失败',
                        'error': parsed_error
                    }
                    return
            except Exception as e:
                # 如果还有其他尝试方式，继续尝试
                if attempt_index < len(attempts) - 1:
                    continue
                # 最后一次尝试也失败了
                yield {
                    'status': 'error',
                    'message': '下载发生异常',
                    'error': str(e)
                }
                return

    def _parse_progress(self, line: str) -> Dict:
        if '[download]' not in line:
            return None
        percent_match = re.search(r'(\d+\.?\d*)%', line)
        if not percent_match:
            return None
        percent = float(percent_match.group(1))
        speed_match = re.search(r'at\s+([\d.]+\w+/s)', line)
        speed = speed_match.group(1) if speed_match else 'N/A'
        eta_match = re.search(r'ETA\s+([\d:]+)', line)
        eta = eta_match.group(1) if eta_match else 'N/A'
        size_match = re.search(r'of\s+([\d.]+\w+)', line)
        total_size = size_match.group(1) if size_match else 'N/A'
        if size_match and percent > 0:
            downloaded = f"{percent:.1f}%"
        else:
            downloaded = 'N/A'
        return {
            'status': 'progress',
            'percent': percent,
            'speed': speed,
            'eta': eta,
            'downloaded': downloaded,
            'total': total_size,
            'message': f'下载中... {percent:.1f}%'
        }

    def _load_cookie_browser_order(self):
        env_value = os.environ.get('VIDEO_DL_COOKIE_BROWSERS')
        if env_value:
            browsers = [
                item.strip().lower()
                for item in env_value.split(',')
                if item.strip()
            ]
            return browsers or DEFAULT_COOKIE_BROWSERS.copy()
        return DEFAULT_COOKIE_BROWSERS.copy()

    def _resolve_cookie_browser(self, url: str, preference: Optional[str]) -> Optional[str]:
        pref = (preference or '').strip().lower()
        if pref == '':
            return None
        if pref and pref != 'auto':
            return pref
        if self._platform_requires_cookies(url):
            domain_hint = self._cookie_domain_hint(url)
            try:
                detected = self._detect_browser_with_domain(domain_hint)
                if detected:
                    return detected
            except Exception:
                pass
            return None
        return None

    def _platform_requires_cookies(self, url: str) -> bool:
        netloc = urlparse(url).netloc.lower()
        return any(domain in netloc for domain in AUTO_COOKIE_DOMAINS)

    def _is_douyin_url(self, url: str) -> bool:
        return 'douyin.com' in url.lower()

    def _is_youtube_url(self, url: str) -> bool:
        url_lower = url.lower()
        return 'youtube.com' in url_lower or 'youtu.be' in url_lower
    
    def _is_bilibili_url(self, url: str) -> bool:
        url_lower = url.lower()
        return 'bilibili.com' in url_lower or 'b23.tv' in url_lower

    def _append_proxy_args(self, args: List[str]) -> None:
        """附加首个已验证代理参数（若已配置）。"""
        proxy = self.proxy_manager.get_next_proxy()
        if proxy:
            args.extend(['--proxy', proxy])

    def _is_tiktok_url(self, url: str) -> bool:
        return 'tiktok.com' in url.lower()

    def _platform_specific_args(self, url: str, proxy: Optional[str] = 'auto'):
        """
        生成平台特定的参数。
        proxy:
          - 'auto': TikTok 使用已配置的首个代理（兼容旧行为）
          - 字符串: 使用该代理
          - None: 不使用代理（直连回退）
        """
        args = []
        if self._is_douyin_url(url):
            args.extend(self.douyin_headers)
        if self._is_youtube_url(url):
            args.extend(self.youtube_args(self.proxy_manager.get_next_proxy()))
        # TikTok 对机房 IP 常直接 403，优先住宅代理 + 浏览器伪装；代理失败时可直连回退
        if self._is_tiktok_url(url):
            args.extend(['--no-update', '--impersonate', 'chrome'])
            if proxy == 'auto':
                self._append_proxy_args(args)
            else:
                args.extend(['--proxy', proxy or ''])
        if self._is_bilibili_url(url):
            args.extend([
                '--user-agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                '--referer', 'https://www.bilibili.com/',
                '--add-header', 'Origin:https://www.bilibili.com',
                '--add-header', 'Accept:*/*',
                '--add-header', 'Accept-Language:zh-CN,zh;q=0.9,en;q=0.8'
            ])
        return args

    def _cookie_domain_hint(self, url: str) -> Optional[str]:
        netloc = urlparse(url).netloc.lower()
        short_domain_aliases = {
            'youtu.be': 'youtube.com',
            'b23.tv': 'bilibili.com',
            'xhslink.com': 'xiaohongshu.com',
            'xhslink.cn': 'xiaohongshu.com',
        }
        for short_domain, cookie_domain in short_domain_aliases.items():
            if short_domain in netloc:
                return cookie_domain
        for domain in AUTO_COOKIE_DOMAINS:
            if domain in netloc:
                return domain
        return netloc or None

    def _detect_browser_with_domain(self, domain: Optional[str]) -> Optional[str]:
        if not domain:
            return None
        for browser in self.cookie_browser_order:
            loader = BROWSER_COOKIE_LOADERS.get(browser)
            if not loader:
                continue
            try:
                jar = loader(domain_name=domain)
                if jar and len(jar):
                    return browser
            except Exception:
                continue
        return None

    def _resolve_cookie_file(self, url: str) -> Optional[str]:
        if not self._platform_requires_cookies(url):
            return None
        path = self.local_cookie_file
        if not path:
            return None
        try:
            if not (path.exists() and path.stat().st_size > 0):
                return None
            domain_hint = self._cookie_domain_hint(url)
            if not domain_hint:
                return None
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    if line.startswith('#') or not line.strip():
                        continue
                    parts = line.strip().split('\t')
                    if len(parts) >= 7:
                        cookie_domain = parts[0]
                        if cookie_domain == f'.{domain_hint}' or cookie_domain == domain_hint or cookie_domain.endswith(f'.{domain_hint}'):
                            return str(path)
            return None
        except OSError:
            return None
        return None

    def _get_douyin_download_suggestions(self, url: str) -> str:
        video_id = self.douyin_parser.extract_video_id(url)
        suggestions = [
            "抖音视频下载可能需要以下操作:",
            "1. 确保已在浏览器(Chrome/Safari)登录抖音账号",
            "2. 在界面上选择'自动检测'或指定浏览器(如 Chrome)",
            "3. 首次使用可能需要授权读取浏览器 cookies",
        ]
        if video_id:
            suggestions.append(f"4. 或在浏览器中打开视频页面确认可访问:")
            suggestions.append(f"   https://www.douyin.com/video/{video_id}")
        suggestions.append("")
        suggestions.append("💡 提示: 如果视频是私密或需要特殊权限,可能无法下载")
        return "\n".join(suggestions)

    def parse_video_info(self, url: str, cookies_from_browser: str = None) -> Dict:
        url_extracted, extracted_url, extract_error = extract_url_from_text(url)
        if not url_extracted:
            return {
                'success': False,
                'message': '链接提取失败',
                'error': extract_error
            }
        url = extracted_url
        original_page_url = url
        url_valid, url_error = validate_url(url)
        if not url_valid:
            return {
                'success': False,
                'message': '链接验证失败',
                'error': url_error
            }
        if urlparse(url).hostname in XHS_SHORT_HOSTS:
            try:
                info = xhs_share_video(url, self.proxy_manager.get_proxies()[:2])
                info['title'] = self._sanitize_filename(info['title'])
                info['size_readable'] = self._format_filesize(info['size'])
                info['duration_readable'] = self._format_duration(info['duration'])
                return {'success': True, 'message': '解析成功', 'video_info': info}
            except requests.RequestException:
                error = '暂时无法连接小红书，请稍后重试'
            except ShareError as exc:
                error = str(exc)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError):
                error = XHS_UNAVAILABLE
            return {'success': False, 'message': '小红书解析失败', 'error': error}
        is_douyin = self.douyin_parser.is_douyin_url(url)
        if is_douyin:
            try:
                return self._parse_douyin_video(url, original_page_url)
            except Exception as e:
                pass
        return self._parse_video_with_ytdlp(url, original_page_url, cookies_from_browser)

    def _parse_douyin_video(self, url: str, page_url: str) -> Dict:
        try:
            video_id = self.douyin_parser.extract_video_id(url)
            if not video_id:
                raise Exception("无法提取视频ID")
            aweme = self.douyin_service._get_aweme_detail(url)
            if not aweme:
                raise Exception("无法获取视频信息")
            download_url = self.douyin_service._build_download_url(aweme)
            if not download_url:
                raise Exception("无法提取下载链接")
            title = aweme.get('desc', '抖音视频')
            title = self._sanitize_filename(title)
            statistics = aweme.get('statistics', {})
            duration = aweme.get('video', {}).get('duration', 0) // 1000
            cover_list = aweme.get('video', {}).get('cover', {}).get('url_list', [])
            thumbnail = cover_list[0] if cover_list else ''
            filesize = 0
            try:
                head_response = requests.head(download_url, timeout=10, allow_redirects=True)
                if head_response.status_code == 200:
                    filesize = int(head_response.headers.get('Content-Length', 0))
            except Exception as e:
                print(f"获取抖音视频大小失败: {e}")
            return {
                'success': True,
                'message': '解析成功',
                'video_info': {
                    'title': title or f'douyin_{video_id}',
                    'url': download_url,
                    'page_url': page_url,
                    'size': filesize,
                    'size_readable': self._format_filesize(filesize),
                    'duration': duration,
                    'duration_readable': self._format_duration(duration),
                    'thumbnail': thumbnail,
                    'platform': '抖音',
                    'ext': 'mp4',
                    'is_dash': False
                }
            }
        except Exception as e:
            return {
                'success': False,
                'message': '抖音视频解析失败',
                'error': str(e)
            }

    def _parse_youtube_lightweight(self, url: str, page_url: str, cookies_from_browser: str = None) -> Dict:
        """轻量解析 YouTube 元数据，下载阶段始终交回服务器 yt-dlp。"""
        resolved_browser = self._resolve_cookie_browser(url, cookies_from_browser)
        local_cookie = self._resolve_cookie_file(url)
        # 首次只提取标题、时长和封面。完整格式和分片清单由下载任务按清晰度提取。
        routes = [(None, 'web_safari;skip=hls,dash;player_skip=js')]
        for proxy in self.proxy_manager.get_proxies()[:2]:
            routes.extend([(proxy, 'web_safari'), (proxy, 'mweb')])
        routes.extend([(None, 'web_safari'), (None, 'tv')])
        last_error = ''

        # 所有线路共享请求时限，给公网反向代理的 60 秒超时留出余量。
        deadline = monotonic() + 50
        for index, (proxy, client) in enumerate(routes):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            cmd = [
                YTDLP_CMD,
                '--no-playlist',
                '--no-update',
                '--skip-download',
                # Metadata can still be returned when a client exposes no
                # directly downloadable formats (common with web_safari).
                '--ignore-no-formats-error',
                '--print', '%(.{id,title,duration,thumbnail,ext})#j',
            ]
            cmd.extend(self.youtube_args(proxy, client))
            if resolved_browser and not local_cookie:
                cmd.extend(['--cookies-from-browser', resolved_browser])
            if local_cookie:
                cmd.extend(['--cookies', local_cookie])
            cmd.append(url)

            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=min(remaining, 10 if index == 0 else 15),
                    env=ytdlp_subprocess_env(),
                )
            except subprocess.TimeoutExpired:
                last_error = 'YouTube metadata request timed out'
                continue
            metadata = None
            output_text = result.stdout.strip()
            try:
                candidate = json.loads(output_text)
                if candidate.get('id') and candidate.get('title'):
                    metadata = candidate
            except json.JSONDecodeError:
                pass

            for output_line in reversed(output_text.splitlines()):
                if metadata is not None:
                    break
                try:
                    candidate = json.loads(output_line)
                except json.JSONDecodeError:
                    continue
                if candidate.get('id') and candidate.get('title'):
                    metadata = candidate
                    break

            # yt-dlp 可能已输出有效元数据，但因后续非关键格式警告返回退出码 1。
            if metadata is None:
                last_error = result.stderr or result.stdout or 'YouTube metadata response is empty'
                continue

            title = self._sanitize_filename(metadata.get('title') or '未命名视频')
            duration = int(metadata.get('duration') or 0)
            return {
                'success': True,
                'message': '解析成功',
                'video_info': {
                    'title': title,
                    'url': page_url,
                    'page_url': page_url,
                    'size': 0,
                    'size_readable': 'Unknown',
                    'duration': duration,
                    'duration_readable': self._format_duration(duration),
                    'thumbnail': metadata.get('thumbnail') or '',
                    'platform': 'YouTube',
                    'ext': metadata.get('ext') or 'mp4',
                    'is_dash': True,
                }
            }

        return {
            'success': False,
            'message': '视频解析失败',
            'error': self._parse_error(last_error),
        }

    def _parse_video_with_ytdlp(self, url: str, page_url: str, cookies_from_browser: str = None) -> Dict:
        try:
            is_youtube = self._is_youtube_url(url)
            if is_youtube:
                return self._parse_youtube_lightweight(url, page_url, cookies_from_browser)
            resolved_browser = self._resolve_cookie_browser(url, cookies_from_browser)
            local_cookie = self._resolve_cookie_file(url)

            is_tiktok = self._is_tiktok_url(url)
            routes = self.tiktok_routes() if is_tiktok else [None]
            for route_index, proxy in enumerate(routes):
                cmd = [YTDLP_CMD, "-j", "--no-playlist", "--no-update"]
                cmd.extend(self._platform_specific_args(url, proxy=proxy))
                if resolved_browser and not local_cookie:
                    cmd.extend(["--cookies-from-browser", resolved_browser])
                if local_cookie:
                    cmd.extend(["--cookies", local_cookie])
                if is_twitter_url(url):
                    cmd.extend(["--extractor-args", "twitter:multiple_video=1"])
                    # Twitter 优先选 http 直链 mp4，避免 HLS 多分片合并
                    cmd.extend(["-f", TWITTER_FORMAT_SELECTOR])
                cmd.append(url)

                try:
                    result = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=15 if is_tiktok else 30,
                        env=ytdlp_subprocess_env(),
                    )
                except subprocess.TimeoutExpired:
                    if route_index + 1 < len(routes):
                        continue
                    if not is_tiktok:
                        raise
                    return {'success': False, 'message': '解析超时', 'error': 'TikTok 连接超时，请稍后重试'}

                if result.returncode == 0:
                    break
                error_msg = result.stderr or result.stdout or ''
                if route_index + 1 == len(routes) or not self.tiktok_retryable(error_msg):
                    return {
                        'success': False,
                        'message': '视频解析失败',
                        'error': self.platform_error(url, error_msg)
                    }

            video_data = json.loads(result.stdout)
            title = video_data.get('title', '未命名视频')
            title = self._sanitize_filename(title)
            is_dash = False
            download_url = video_data.get('url', '')
            if not download_url:
                requested_formats = video_data.get('requested_formats', [])
                if requested_formats and len(requested_formats) >= 2:
                    is_dash = True
                    download_url = page_url
                elif requested_formats:
                    download_url = requested_formats[0].get('url', '')
            if not download_url or download_url == page_url:
                if not is_dash:
                    formats = video_data.get('formats', [])
                    if formats:
                        for fmt in formats:
                            if fmt.get('vcodec') != 'none' and fmt.get('url'):
                                download_url = fmt.get('url', '')
                                break
                        if not download_url:
                            for fmt in formats:
                                if fmt.get('url'):
                                    download_url = fmt.get('url', '')
                                    break
            filesize = video_data.get('filesize') or video_data.get('filesize_approx', 0)
            if is_dash:
                requested_formats = video_data.get('requested_formats', [])
                total_size = 0
                for fmt in requested_formats:
                    fmt_size = fmt.get('filesize') or fmt.get('filesize_approx', 0)
                    if fmt_size:
                        total_size += fmt_size
                if total_size > 0:
                    filesize = total_size
            if is_twitter_url(url):
                # yt-dlp 的 filesize_approx 是码率估算，其他格式的大小也不能代表此文件。
                exact_size = video_data.get('filesize') if download_url == video_data.get('url') else 0
                filesize = 0 if is_dash else _twitter_media_size(download_url, exact_size)
            elif not filesize or filesize <= 0:
                formats = video_data.get('formats', [])
                max_filesize = 0
                for fmt in formats:
                    if fmt.get('protocol') == 'https' and fmt.get('vcodec') != 'none':
                        fmt_size = fmt.get('filesize') or fmt.get('filesize_approx', 0)
                        if fmt_size and fmt_size > max_filesize:
                            max_filesize = fmt_size
                if max_filesize > 0:
                    filesize = max_filesize
            duration = video_data.get('duration', 0)
            thumbnail = self._extract_best_thumbnail(video_data)
            extractor = video_data.get('extractor_key', '')
            platform = self._get_platform_display_name(extractor)
            ext = video_data.get('ext', 'mp4')

            quality_sizes = None
            quality_sizes_readable = None
            available_qualities = None
            default_quality = None
            quality_labels = None
            if self._is_bilibili_url(url):
                formats = video_data.get('formats', [])
                quality_options = self._bilibili_quality_options(formats)
                available_qualities = quality_options['available_qualities']
                default_quality = quality_options['default_quality']
                quality_labels = quality_options['quality_labels']
                all_sizes = self._estimate_bilibili_quality_sizes(formats)
                quality_sizes = {
                    quality: all_sizes.get(quality, 0)
                    for quality in available_qualities
                }
                quality_sizes_readable = {
                    quality: self._format_filesize(size)
                    for quality, size in quality_sizes.items()
                }
                # 默认展示体积跟默认清晰度档对齐
                if default_quality and quality_sizes.get(default_quality):
                    filesize = quality_sizes[default_quality]

            video_info = {
                'title': title,
                'url': download_url,
                'page_url': page_url,
                'size': filesize,
                'size_readable': self._format_filesize(filesize),
                'duration': int(duration) if duration else 0,
                'duration_readable': self._format_duration(int(duration) if duration else 0),
                'thumbnail': thumbnail,
                'platform': platform,
                'ext': ext,
                'is_dash': is_dash
            }
            if quality_sizes is not None:
                video_info['quality_sizes'] = quality_sizes
                video_info['quality_sizes_readable'] = quality_sizes_readable
                video_info['available_qualities'] = available_qualities
                video_info['default_quality'] = default_quality
                video_info['quality_labels'] = quality_labels

            return {
                'success': True,
                'message': '解析成功',
                'video_info': video_info
            }
        except subprocess.TimeoutExpired:
            return {
                'success': False,
                'message': '解析超时',
                'error': '视频解析时间超过30秒,请稍后重试'
            }
        except json.JSONDecodeError as e:
            return {
                'success': False,
                'message': '解析响应格式错误',
                'error': str(e)
            }
        except FileNotFoundError:
            return {
                'success': False,
                'message': 'yt-dlp 未安装',
                'error': '请先安装 yt-dlp 工具'
            }
        except Exception as e:
            return {
                'success': False,
                'message': '解析发生异常',
                'error': str(e)
            }

    def _sanitize_filename(self, filename: str) -> str:
        illegal_chars = ['<', '>', ':', '"', '/', '\\', '|', '?', '*']
        for char in illegal_chars:
            filename = filename.replace(char, '_')
        if len(filename) > 200:
            filename = filename[:200]
        filename = filename.strip()
        return filename or '未命名视频'

    def _estimate_bilibili_quality_sizes(self, formats: List[Dict]) -> Dict[str, int]:
        """按 360/720/1080 三档估算 B站体积（字节）。

        与实际下载选择器 `bv*[height<=X]+ba/b[height<=X]/bv*+ba/b` 对齐：
        每档取"不超过该分辨率的最大体积视频流"+"体积最大的音频流"；
        某档没有对应分辨率时，回退到全部视频流里体积最大的那个（与选择器的 `/bv*+ba` 回退一致）。
        """
        video_only = []
        audio_only = []
        for fmt in formats or []:
            fmt_size = fmt.get('filesize') or fmt.get('filesize_approx') or 0
            if not fmt_size:
                continue
            vcodec = fmt.get('vcodec') or 'none'
            acodec = fmt.get('acodec') or 'none'
            if vcodec != 'none' and acodec == 'none':
                video_only.append((fmt.get('height') or 0, fmt_size))
            elif acodec != 'none' and vcodec == 'none':
                audio_only.append(fmt_size)

        best_audio = max(audio_only, default=0)
        overall_best_video = max((size for _, size in video_only), default=0)

        sizes: Dict[str, int] = {}
        for quality in ('360', '720', '1080'):
            height_cap = int(quality)
            capped = [size for height, size in video_only if 0 < height <= height_cap]
            video_size = max(capped, default=overall_best_video)
            sizes[quality] = video_size + best_audio if video_size else 0
        return sizes

    def _bilibili_quality_options(self, formats: List[Dict]) -> Dict[str, object]:
        """根据真实存在的分辨率，决定清晰度下拉该显示哪几档。

        规则（避免「选了 1080 实际只有 480」的误解）：
        - 360：存在 1–360p 画面
        - 720：存在 361–720p；若最高不足 720，标签改成「{真实高度}p · 最高」
        - 1080：存在 721p 及以上；若最高不足 1080，标签同样改为真实高度
        """
        heights = []
        for fmt in formats or []:
            vcodec = fmt.get('vcodec') or 'none'
            acodec = fmt.get('acodec') or 'none'
            height = fmt.get('height') or 0
            if vcodec != 'none' and acodec == 'none' and height > 0:
                heights.append(int(height))

        bands = (
            ('360', 1, 360, 360),
            ('720', 361, 720, 720),
            ('1080', 721, 4320, 1080),
        )
        available = []
        labels = {}
        for key, low, high, named in bands:
            in_band = [height for height in heights if low <= height <= high]
            if not in_band:
                continue
            available.append(key)
            band_max = max(in_band)
            if band_max < named:
                labels[key] = f'{band_max}p · 最高'

        if not available and heights:
            max_height = max(heights)
            if max_height <= 360:
                available = ['360']
            elif max_height <= 720:
                available = ['720']
                if max_height < 720:
                    labels['720'] = f'{max_height}p · 最高'
            else:
                available = ['1080']
                if max_height < 1080:
                    labels['1080'] = f'{max_height}p · 最高'

        default_quality = available[-1] if available else '720'
        return {
            'available_qualities': available,
            'default_quality': default_quality,
            'quality_labels': labels,
        }

    def _format_filesize(self, size: int) -> str:
        if not size or size <= 0:
            return 'Unknown'
        units = ['B', 'KB', 'MB', 'GB', 'TB']
        unit_index = 0
        size_float = float(size)
        while size_float >= 1024 and unit_index < len(units) - 1:
            size_float /= 1024
            unit_index += 1
        return f"{size_float:.2f} {units[unit_index]}"

    def _format_duration(self, seconds: int) -> str:
        if not seconds or seconds <= 0:
            return 'Unknown'
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        else:
            return f"{minutes:02d}:{secs:02d}"

    def _get_platform_display_name(self, extractor: str) -> str:
        platform_map = {
            'Youtube': 'YouTube',
            'Twitter': 'Twitter/X',
            'BiliBili': 'B站',
            'Tiktok': 'TikTok',
            'Douyin': '抖音',
            'XiaoHongShu': '小红书',
            'Generic': '通用',
        }
        return platform_map.get(extractor, extractor or 'Unknown')

    def _extract_best_thumbnail(self, video_data: Dict) -> str:
        invalid_patterns = [
            'transparent.gif',
            'default.jpg',
            'placeholder',
            '1x1',
        ]
        def is_valid_thumbnail(url: str) -> bool:
            if not url:
                return False
            url_lower = url.lower()
            return not any(pattern in url_lower for pattern in invalid_patterns)
        thumbnail = video_data.get('thumbnail', '')
        if is_valid_thumbnail(thumbnail):
            return self._ensure_https_thumbnail(thumbnail)
        thumbnails = video_data.get('thumbnails', [])
        if thumbnails:
            valid_thumbnails = [t for t in thumbnails if is_valid_thumbnail(t.get('url', ''))]
            if valid_thumbnails:
                best_thumbnail = max(
                    valid_thumbnails,
                    key=lambda t: (
                        t.get('preference', 0),
                        t.get('width', 0),
                        t.get('height', 0)
                    )
                )
                return self._ensure_https_thumbnail(best_thumbnail.get('url', ''))
        formats = video_data.get('formats', [])
        for fmt in formats:
            fmt_thumbnail = fmt.get('thumbnail', '')
            if is_valid_thumbnail(fmt_thumbnail):
                return self._ensure_https_thumbnail(fmt_thumbnail)
        alternative_fields = ['cover', 'preview_url', 'poster', 'image']
        for field in alternative_fields:
            alt_thumbnail = video_data.get(field, '')
            if is_valid_thumbnail(alt_thumbnail):
                return self._ensure_https_thumbnail(alt_thumbnail)
        return ''

    def _ensure_https_thumbnail(self, thumbnail_url: str) -> str:
        if not thumbnail_url:
            return ''
        if thumbnail_url.startswith('http://'):
            return thumbnail_url.replace('http://', 'https://', 1)
        return thumbnail_url
