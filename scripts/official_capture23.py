"""One authorised original-client archive session. No credentials or request dumps.

The game itself makes its ordinary HTTPS requests. Only the selected game
API host is routed through this forwarding listener; Google and CDN traffic
are untouched. The upstream TLS peer is validated with the OS trust store.
"""
import argparse
import base64
import datetime as dt
import gzip
import hashlib
import http.client
import http.server
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import zlib
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
import account_archive23 as archive
from save_tool_device import MuMu, DeviceError, GAME, SYSTEM, find_manager, require
from qa_cert18 import cert


HOST = 'api.helios.hekk.org'
PORT = 18723
SOURCE = '127.77.77.78'
TABLE = 18857
PREF = 8853
WORK = Path('work/official23')
STOP = WORK / 'stop'
ARM = '/data/local/tmp/hesi-official23-armed'
WATCH = '/data/local/tmp/hesi-official23-watch.sh'
READ_ROUTES = {
    '/tops/login.mpac', '/tops/initial_user_datas.mpac', '/user_contents/all.mpac',
    '/user_profiles/current.mpac', '/user_presents/list.mpac', '/user_presents/histories.mpac',
    '/hero_rooms/notices.mpac', '/rooms/storage.mpac',
    '/user_still_collections/all.mpac', '/rooms/all.mpac', '/rooms/all_storage.mpac',
    '/room_layouts/list.mpac', '/patrols/top.mpac', '/patrols/top_polling.mpac',
    '/patrols/area_polling.mpac', '/quests/select.mpac', '/stories/recommended.mpac',
    '/user_sticker_books/top.mpac', '/user_sticker_books/storage.mpac',
    '/user_sticker_books/all_storage.mpac', '/user_purchased_coins/current.mpac',
    '/story_chronicles/top.mpac', '/simulation_rooms/top.mpac',
    '/simulation_rooms/clear_record_list.mpac',
    '/room_shops/all.mpac', '/gachas/list.mpac', '/gachas/get_histories.mpac', '/events/top.mpac',
    '/memorial_events/list.mpac', '/item_trades/list.mpac', '/monthly_passes/top.mpac',
    '/sticker_books/top.mpac', '/panel_mission/progress.mpac',
    '/recommend_story_campaigns/top.mpac', '/trade_event_shops/list.mpac',
    '/card_training_campaigns/top.mpac', '/content_acquisition_routes/list.mpac',
    '/informations/list.mpac', '/item_collect/list.mpac',
    '/original_team_selections/top.mpac', '/profile_card_campaigns/top.mpac',
    '/room_followers/list.mpac', '/rooms/liked_list.mpac',
}
BACKGROUND_ROUTES = {'/user_firebase_installations/register.mpac', '/user_push_notifications/register.mpac'}
HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
               'te', 'trailer', 'transfer-encoding', 'upgrade'}
MAX_REQUEST = 2 * 1024 * 1024
MAX_RESPONSE = 128 * 1024 * 1024


def decode_response(body, headers):
    encoding = headers.get('content-encoding', '').lower()
    if encoding == 'gzip' or body.startswith(b'\x1f\x8b'):
        body = gzip.decompress(body)
    elif encoding == 'deflate' or (len(body) > 1 and body[0] == 0x78 and
                                   ((body[0] << 8) | body[1]) % 31 == 0):
        body = zlib.decompress(body)
    elif encoding == 'br':
        import brotli
        body = brotli.decompress(body)
    elif encoding not in ('', 'identity'):
        raise ValueError('unsupported encoding')
    if len(body) > MAX_RESPONSE:
        raise ValueError('response too large')
    if body.startswith(b'{'):
        obj = json.loads(body)
    else:
        try:
            obj = archive.msgpack.unpackb(body, raw=False, strict_map_key=False)
        except archive.msgpack.ExtraData as error:
            # The live application/x-mpac login is one complete MessagePack map
            # followed by a single trailer byte. Preserve the complete map and
            # record the presence of the trailer without persisting raw traffic.
            if (headers.get('content-type', '').lower().split(';', 1)[0] == 'application/x-mpac'
                    and isinstance(error.unpacked, dict) and 'app_status' in error.unpacked
                    and error.extra in (b'\n', b'\r', b' ')):
                obj = error.unpacked
            # Some transports use a base64 textual envelope. Accept only strict
            # base64 followed by one complete response object.
            elif body.isascii() and len(body) % 4 == 0:
                decoded = base64.b64decode(body, validate=True)
                obj = archive.msgpack.unpackb(decoded, raw=False, strict_map_key=False)
            else:
                raise
    if not isinstance(obj, dict) or 'app_status' not in obj:
        raise ValueError('response shape does not match the known contract')
    return obj


def shape(body, headers, error):
    """Report format hints, never raw bytes, strings, or response values."""
    mime = headers.get('content-type', '').split(';', 1)[0].lower()
    encoding = headers.get('content-encoding', '').lower()
    if not re.fullmatch(r'[a-z0-9+./_-]{0,60}', mime):
        mime = '<other>'
    if encoding not in ('', 'identity', 'gzip', 'deflate', 'br'):
        encoding = '<other>'
    flags = {'gzip': body.startswith(b'\x1f\x8b'), 'lz4_frame': body.startswith(b'\x04\x22\x4d\x18'),
             'ascii': body.isascii(), 'json_map': body.startswith(b'{'),
             'msgpack_map_marker': bool(body and (0x80 <= body[0] <= 0x8f or body[0] in (0xde, 0xdf))),
             'known_markers': sum(key in body for key in (b'updated_user_datas', b'app_status', b'server_version', b'user_profile'))}
    if isinstance(error, archive.msgpack.ExtraData):
        flags['first_object_type'] = type(error.unpacked).__name__
        flags['extra_bytes'] = len(error.extra)
    return {'content_type': mime, 'content_encoding': encoding or '<none>', 'format_hints': flags}


def forward(method, target, headers, body):
    # Do not print or save headers, the query, or request body.
    connection = http.client.HTTPSConnection(HOST, 443, timeout=45,
                                            context=ssl.create_default_context())
    try:
        connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        excluded = HOP_HEADERS | {part.strip().lower() for key, value in headers
                                  if key.lower() == 'connection' for part in value.split(',')}
        for name, value in headers:
            if name.lower() not in excluded:
                connection.putheader(name, value)
        connection.endheaders(body)
        response = connection.getresponse()
        content = response.read(MAX_RESPONSE + 1)
        if len(content) > MAX_RESPONSE:
            raise ValueError('response exceeds bound')
        return response.status, response.getheaders(), content
    finally:
        connection.close()


def console_notify(kind, message, **fields):
    print(kind, message, json.dumps(fields, ensure_ascii=False), flush=True)


def make_handler(writer, upstream=forward, notify=console_notify, read_routes=READ_ROUTES, selector=None):
    class CaptureHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'
        timeout = 60

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.handle_call()

        def do_POST(self):
            self.handle_call()

        def handle_call(self):
            # Only the pinned game API may be contacted. No replay, generated
            # requests, credential extraction, or forwarding to other domains.
            target = urlsplit(self.path)
            path = target.path
            if (target.scheme or target.netloc or target.fragment
                    or self.headers.get('Host', '').lower() not in (HOST, HOST + ':443')):
                return self.send_error(403)
            if path not in read_routes and path not in BACKGROUND_ROUTES:
                hint = ('如果是登录时自动播放剧情或自动弹出结算，请先结束采集，'
                        '在原版游戏中正常完成登录流程后重新采集。'
                        if path in ('/stories/read.mpac', '/patrols/result.mpac') else
                        '请返回只读浏览页面，避免保存设置、领取、结算或抽卡。')
                notify('blocked', '工具出于存档保护主动拒绝该请求（HTTP 403），游戏可能提示通信错误。' + hint,
                       route=path if path in archive.ROUTES else '<unknown>')
                return self.send_error(403)
            lengths = self.headers.get_all('Content-Length', ['0'])
            if ('Transfer-Encoding' in self.headers or len(lengths) != 1
                    or not re.fullmatch(r'[0-9]{1,10}', lengths[0])):
                return self.send_error(400)
            size = int(lengths[0])
            if size > MAX_REQUEST:
                return self.send_error(413)
            payload = self.rfile.read(size)
            if len(payload) != size:
                return self.send_error(400)
            try:
                status, headers, response = upstream(self.command, self.path, list(self.headers.items()), payload)
            except Exception as error:
                # Exception text could include request material. Only log its type.
                notify('upstream_error', '本机访问官服失败，需检查网络或官服状态。',
                       route=path, error=type(error).__name__)
                return self.send_error(502)
            result = 'not captured'
            try:
                if status == 200 and path in read_routes:
                    body = decode_response(response, {key.lower(): value for key, value in headers})
                    if selector is not None:
                        selectors = selector(path, target.query, self.headers.get_content_type(), payload)
                        result = writer.capture(path, body, http_status=status, selectors=selectors)
                    else:
                        result = writer.capture(path, body, http_status=status)
                elif path in BACKGROUND_ROUTES:
                    result = 'background forwarded; not archived'
            except Exception as error:
                result = 'capture declined: ' + type(error).__name__
                notify('decode_error', '采集解析未通过，官服回包仍正常交给游戏。',
                       route=path, error=type(error).__name__,
                       **shape(response, {key.lower(): value for key, value in headers}, error))
            description = f'官服 HTTP {status} · {result}'
            if status >= 400:
                description += ' · 官服实际返回错误状态，请检查登录会话或官服状态。'
            notify('response', description, route=path, status=status,
                   response_bytes=len(response), result=result)
            self.send_response_only(status)
            for name, value in headers:
                if name.lower() not in HOP_HEADERS | {'content-length'}:
                    self.send_header(name, value)
            self.send_header('Content-Length', str(len(response)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(response)

    return CaptureHandler


class Listener(http.server.ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, handler, context, check, notify=console_notify):
        self.context = context
        self.check = check
        self.notify = notify
        super().__init__(address, handler)

    def get_request(self):
        connection, addr = super().get_request()
        try:
            connection.settimeout(10)
            if not self.check():
                self.notify('tls_rejected', '未能确认游戏连接来源，拒绝采集连接。')
                raise OSError('unverified game socket')
            return self.context.wrap_socket(connection, server_side=True), addr
        except (OSError, ssl.SSLError) as error:
            self.notify('tls_error', '游戏到本机采集通道的 TLS 连接未完成。请核对模拟器 root、'
                        '临时采集配置及游戏是否仍在运行。', error=type(error).__name__)
            connection.close()
            raise OSError('connection refused') from None

    def handle_error(self, request, client_address):
        # Default traceback can disclose values. Never log a request.
        self.notify('connection_closed', '连接在处理期间提前关闭；可结合进程状态判断是否主动退出。')


def resolved_ipv4(device):
    """Only route addresses that belong to the verified API DNS answer."""
    answers = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
    addresses = sorted({answer[4][0] for answer in answers})
    require(0 < len(addresses) <= 8, '官服 API IPv4 解析数量异常')
    ping = device.shell(f'ping -c 1 -W 1 {HOST}')
    match = re.search(r'\((\d+\.\d+\.\d+\.\d+)\)', ping)
    require(match and match.group(1) in addresses,
            '电脑与模拟器的官服 DNS 不一致，请检查 TUN/代理网络')
    return addresses


def socket_verified(device, destinations):
    try:
        source = ipaddress.IPv4Address(SOURCE).packed[::-1].hex().upper() + ':'
        remotes = {ipaddress.IPv4Address(address).packed[::-1].hex().upper() + ':01BB'
                   for address in destinations}
        for _ in range(3):
            rows = device.root(f'cat /proc/net/tcp | grep {device.uid} || true')
            for row in rows.splitlines():
                fields = row.split()
                if (len(fields) > 9 and fields[1].startswith(source)
                        and fields[2] in remotes and fields[3] == '01' and fields[7] == str(device.uid)):
                    return True
            time.sleep(0.12)
    except (DeviceError, OSError, subprocess.SubprocessError):
        pass
    return False


def run_capture(device, directory, duration, stop_event, notify=console_notify, writer_factory=archive.Archive,
                read_routes=READ_ROUTES, selector=None):
    """Normal official client capture on the explicitly selected emulator."""
    require(60 <= duration <= 1200, '采集时限须介于 1 至 20 分钟')
    preflight = device.preflight()
    notify('preflight', '原签名 APK、设备身份、Android 主用户核对通过。', **preflight)
    try:
        destinations = resolved_ipv4(device)
        # TLS reachability check only; never make a game business request ourselves.
        with socket.create_connection((HOST, 443), timeout=10) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=HOST) as peer:
                notify('upstream_ready', '电脑至官服 TLS 验证通过。', tls=peer.version())
    except (OSError, subprocess.SubprocessError, DeviceError) as error:
        notify('upstream_error', '采集开始前的 DNS 或官服 TLS 检查失败，游戏尚未被重启。',
               error=type(error).__name__)
        raise
    require(not any(f'tcp:{PORT}' in line for line in device.adb('reverse', '--list').splitlines()),
            '采集端口已被占用，请先结束旧的采集')
    for path in (ARM, WATCH):
        require(device.root(f'test ! -e {path} && echo free') == 'free',
                '发现未回收的旧采集标记，请等待旧轮次自动回收')
    before = device.ca_digest()
    original_readonly = device.system_readonly()
    nat = device.root('iptables -t nat -S OUTPUT')
    require(not any(line.startswith(str(PREF) + ':') for line in device.root('ip rule').splitlines()),
            '发现已有同号策略路由，请先恢复网络')
    require(not device.root(f'ip route show table {TABLE} || true'), '采集路由表已被占用')
    writer = writer_factory(directory)
    writer.report()
    require(not stop_event.is_set(), '采集已取消')
    token = secrets.token_hex(16)
    routes = [f'local {address}/32 dev lo src {SOURCE} table {TABLE}' for address in destinations]
    policies = [f'pref {PREF} to {address}/32 uidrange {device.uid}-{device.uid} lookup {TABLE}'
                for address in destinations]
    rules = [f'-o lo -s {SOURCE}/32 -d {address}/32 -p tcp --dport 443 -j REDIRECT --to-ports {PORT}'
             for address in destinations]
    cleanup_commands = ([f'iptables -t nat -D OUTPUT {rule}' for rule in rules]
                        + [f'ip rule del {policy}' for policy in policies]
                        + [f'ip route del {route}' for route in routes])
    reason = 'setup_failure'
    with tempfile.TemporaryDirectory(dir=Path(directory).parent) as tmp:
        folder = Path(tmp)
        ca, key = cert('HELIOS local archive ' + str(time.time_ns()))
        leaf, leaf_key = cert(HOST, (ca, key))
        cert_path = folder / 'root.pem'
        cert_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        subject_hash = hashlib.md5(ca.subject.public_bytes()).digest()[:4][::-1].hex()
        target = f'{SYSTEM}/{subject_hash}.0'
        staged = f'/data/local/tmp/hesi-official23-{subject_hash}.pem'
        overlay = f'/data/local/tmp/hesi-official23-ca-{subject_hash}'
        for path in (target, staged, overlay):
            require(device.root(f'test ! -e {path} && echo free') == 'free', '临时证书路径冲突')
        leaf_file = folder / 'leaf.pem'
        leaf_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM) +
                              leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(leaf_file)
        context.set_alpn_protocols(['http/1.1'])
        context.set_servername_callback(lambda sock, sni, ctx: None if sni == HOST else ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME)
        watchdog = folder / 'watch.sh'
        watchdog.write_text(f'#!/system/bin/sh\nsleep {duration + 90}\n'
                            f'if [ "$(cat {ARM} 2>/dev/null)" = "{token}" ]; then\n'
                            f' am force-stop --user 0 {GAME}\n'
                            + '\n'.join(cleanup_commands) + '\n'
                            + f' if grep -F "/local/tmp/hesi-official23-ca-{subject_hash} {SYSTEM} " '
                            f'/proc/self/mountinfo >/dev/null; then umount {SYSTEM}; fi\n'
                            f' rm -r {overlay}\n rm -f {staged} {ARM} {WATCH}\nfi\n', encoding='ascii')
        listener = Listener(('127.0.0.1', PORT), make_handler(writer, notify=notify, read_routes=read_routes, selector=selector), context,
                            lambda: socket_verified(device, destinations), notify)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        overlay_created = False
        ca_added = False
        watch_pushed = False
        reverse_added = False
        undo = []
        launched = False
        previous_pids = set()
        all_pids = set()
        capture_error = None
        cleanup_errors = []
        try:
            current = device.pids()
            if current:
                notify('planned_restart', '工具将主动关闭游戏并重新启动，以采集完整登录响应。', pids=sorted(current))
                device.force_stop()
            require(not device.pids(), '游戏进程尚未退出，请稍后重试')
            device.adb('push', str(watchdog), WATCH)
            watch_pushed = True
            device.root(f'echo {token} > {ARM} && chmod 700 {WATCH}')
            device.root(f'nohup sh {WATCH} >/dev/null 2>&1 </dev/null &')
            device.adb('push', str(cert_path), staged)
            device.root(f'mkdir {overlay}')
            overlay_created = True
            device.root(f'chmod 755 {overlay} && cp -a {SYSTEM}/. {overlay}/')
            device.root(f'cp {staged} {overlay}/{subject_hash}.0 && chmod 0644 {overlay}/{subject_hash}.0 '
                        f'&& chown 0:0 {overlay}/{subject_hash}.0')
            device.root(f'mount -o bind {overlay} {SYSTEM}')
            ca_added = True
            require(device.root('sha256sum '+target).split()[0] == hashlib.sha256(cert_path.read_bytes()).hexdigest(),
                    '临时证书回读失败')
            require(f'/local/tmp/hesi-official23-ca-{subject_hash} {SYSTEM} ' in device.root('cat /proc/1/mountinfo'),
                    '临时系统信任视图未生效')
            require(device.system_readonly() == original_readonly, '系统分区状态异常')
            device.adb('reverse', f'tcp:{PORT}', f'tcp:{PORT}')
            reverse_added = True
            for route in routes:
                device.root('ip route add ' + route)
                undo.append('ip route del ' + route)
            for policy in policies:
                device.root('ip rule add ' + policy)
                undo.append('ip rule del ' + policy)
            for rule in rules:
                device.root('iptables -t nat -I OUTPUT 1 ' + rule)
                undo.append('iptables -t nat -D OUTPUT ' + rule)
                device.root('iptables -t nat -C OUTPUT ' + rule)
            for address in destinations:
                check = device.root(f'ip route get {address} uid {device.uid}')
                require('dev lo' in check and f'src {SOURCE}' in check and f'table {TABLE}' in check, '游戏 API 路由未生效')
            notify('ready', '仅游戏 API 采集通道已就绪。请在游戏内正常登录已有账号，点击标题进入大厅。')
            launched = True
            start_result = device.shell(f'am start -W -n {GAME}/com.unity3d.player.UnityPlayerActivity')
            require('Status: ok' in start_result, '启动原签名游戏失败')
            notify('game_launch', '工具已启动游戏，请完成正常登录和页面浏览。')
            deadline = time.monotonic() + duration
            login_notice_at = time.monotonic() + 75
            empty_since = None
            while time.monotonic() < deadline and not stop_event.is_set() and not writer.closed:
                device.check()
                pids = device.pids()
                if pids != previous_pids:
                    if pids:
                        notify('game_process', '检测到游戏运行进程。', pids=sorted(pids))
                        all_pids.update(pids)
                    previous_pids = pids
                if pids:
                    empty_since = None
                elif empty_since is None:
                    empty_since = time.monotonic()
                elif time.monotonic() - empty_since >= 6:
                    exit_reasons = device.exit_reasons(all_pids)
                    notify('unexpected_exit', '采集期间游戏进程消失，工具尚未执行停止操作。',
                           exit_reasons=exit_reasons)
                    reason = 'unexpected_exit'
                    break
                if writer.number == 0 and time.monotonic() >= login_notice_at:
                    notify('waiting_login', '尚无有效业务存档回包。若游戏提示通信错误，请查看 TLS、代理拒绝或官服响应诊断。')
                    login_notice_at = time.monotonic() + 75
                stop_event.wait(2)
            else:
                reason = ('user_stop' if stop_event.is_set() else 'account_changed' if writer.closed else 'timeout')
        except Exception as error:
            capture_error = error
            reason = 'capture_failure'
            # DeviceError text is constructed locally, never from raw request/response values.
            notify('capture_error', str(error) if isinstance(error, DeviceError)
                   else '采集出现异常，请查看安全诊断记录。', error=type(error).__name__)
        finally:
            notify('cleanup_start', '采集结束，正在回收网络与临时信任。', reason=reason)
            def attempt(label, operation):
                try:
                    operation()
                    return True
                except Exception as error:
                    cleanup_errors.append(label)
                    notify('cleanup_error', '回收步骤失败：' + label, error=type(error).__name__)
                    return False

            if attempt('设备标识', device.check):
                def stop_game():
                    if launched and device.pids():
                        notify('planned_stop', '工具主动关闭游戏，避免回收代理时出现通信错误。',
                               pids=sorted(device.pids()))
                        device.force_stop()
                attempt('关闭游戏', stop_game)
                for cmd in reversed(undo):
                    attempt('策略路由/NAT', lambda cmd=cmd: device.root(cmd))
                if reverse_added:
                    attempt('ADB reverse', lambda: device.adb('reverse', '--remove', f'tcp:{PORT}'))
                def unmount():
                    require(f'/local/tmp/hesi-official23-ca-{subject_hash} {SYSTEM} ' in device.root('cat /proc/1/mountinfo'),
                            '临时 CA 挂载身份不匹配')
                    device.root('umount ' + SYSTEM)
                unmounted = not ca_added or attempt('临时 CA 挂载', unmount)
                if overlay_created and unmounted:
                    def remove_overlay():
                        require(re.fullmatch(r'/data/local/tmp/hesi-official23-ca-[0-9a-f]{8}', overlay)
                                and device.root(f'test -d {overlay} && test ! -L {overlay} && echo ok') == 'ok',
                                '临时 CA 目录不匹配')
                        device.root('rm -r ' + overlay)
                    attempt('临时 CA 目录', remove_overlay)
                attempt('临时证书', lambda: device.root('rm -f ' + staged))

                def verify_cleanup():
                    require(device.ca_digest() == before and device.system_readonly() == original_readonly, 'CA 基线核对失败')
                    require(device.root('iptables -t nat -S OUTPUT') == nat, 'NAT 基线核对失败')
                    require(not any(line.startswith(str(PREF) + ':') for line in device.root('ip rule').splitlines()), '残留策略路由')
                    require(not device.root(f'ip route show table {TABLE} || true'), '残留路由表')
                    require(not any(f'tcp:{PORT}' in line for line in device.adb('reverse', '--list').splitlines()), '残留 ADB reverse')
                    require(device.verify_apk() == preflight['apk_hashes'], '原 APK 不一致')
                    require(device.account_count() == preflight['account_count'], 'Android 账号数量发生变化')
                attempt('基线核对', verify_cleanup)
                if watch_pushed and not cleanup_errors:
                    attempt('撤销看门狗标记', lambda: device.root(f'rm -f {ARM} {WATCH}'))
            listener.shutdown()
            listener.server_close()
            report = writer.finish()
            notify('cleanup_done', '回收和基线核对完成。' if not cleanup_errors else '回收未完整验证。',
                   verified=not cleanup_errors, responses=report['responses'], reason=reason)
            # The caller owns verified export even for a partial acquisition.
            return {'reason': reason, 'cleanup_verified': not cleanup_errors,
                    'capture_error': type(capture_error).__name__ if capture_error else None,
                    'directory': str(directory), 'report': report}


def run(name, duration):
    """Preserve the previous project CLI for its explicitly selected original instance."""
    require(re.fullmatch(r'[a-z][a-z0-9-]{0,31}', name), '轮次名称格式错误')
    manager = find_manager()
    require(manager is not None, '未发现 MuMuManager.exe')
    mumu = MuMu(manager)
    device = mumu.open_device('1', 'MuMu安卓设备-1', console_notify, lambda: STOP.exists())
    stop = threading.Event()
    def watch():
        while not stop.is_set():
            if STOP.exists():
                stop.set()
                break
            time.sleep(0.5)
    threading.Thread(target=watch, daemon=True).start()
    try:
        return run_capture(device, WORK / name, duration, stop)
    finally:
        stop.set()
        STOP.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--round', required=True)
    parser.add_argument('--duration', type=int, default=600)
    args = parser.parse_args()
    run(args.round, args.duration)
