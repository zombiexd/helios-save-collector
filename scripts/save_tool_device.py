"""Device selection and read-only preflight for the local HELIOS archive tool."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


GAME = 'jp.co.happyelements.helios'
SYSTEM = '/system/etc/security/cacerts'
BASE_SHA256 = '2a61b9b567059439aa3b30b76549702ca9a5b327878a86e451f4b373aaf20708'
ARM64_SPLIT = 'split_config.arm64_v8a.apk'


class DeviceError(RuntimeError):
    """Message is safe to display. Raw ADB output is intentionally excluded."""


def require(condition, message):
    if not condition:
        raise DeviceError(message)


def command(*args, timeout=30, description=None):
    description = description or ('ADB 设备命令' if Path(args[0]).name.lower() == 'adb.exe'
                                  else 'MuMu 管理命令')
    try:
        result = subprocess.run([str(arg) for arg in args], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=timeout,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as error:
        raise DeviceError(f'{description}超时（{timeout} 秒）。请确认模拟器已启动且未卡死，然后重试。') from error
    except OSError as error:
        raise DeviceError(f'{description}无法启动（{type(error).__name__}，系统错误 {error.winerror if hasattr(error, "winerror") else error.errno}）。'
                          '请核对程序路径、文件完整性及访问权限。') from error
    if result.returncode:
        raise DeviceError(f'{description}失败（退出码 {result.returncode}）。请检查模拟器版本、连接及权限。')
    for encoding in ('utf-16', 'utf-8-sig', 'gb18030') if result.stdout.startswith((b'\xff\xfe', b'\xfe\xff')) else ('utf-8-sig', 'gb18030'):
        try:
            return result.stdout.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
    raise DeviceError(f'{description}的输出无法解码（UTF-8/GB18030）。请检查 MuMu 版本。')


CLI_NAMES = ('MuMuManager.exe', 'mumu-cli.exe')
PLAYER_NAMES = ('MuMuNxMain', 'MuMuNxDevice', 'MuMuPlayer', 'MuMuManager', 'MuMuMultiPlayer', 'mumu-cli')


def running_mumu():
    """Return only known MuMu process IDs and executable paths, never command lines."""
    names = ','.join("'" + name + "'" for name in PLAYER_NAMES)
    try:
        raw = command('powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                      f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; Get-Process | "
                      f"Where-Object {{ $_.ProcessName -in @({names}) -and $_.Path }} | "
                      'Select-Object Id,Path | ConvertTo-Json -Compress',
                      timeout=6, description='MuMu 运行进程检测')
        result = json.loads(raw) if raw else []
        records = result if isinstance(result, list) else [result]
        return {int(row['Id']): Path(row['Path']) for row in records
                if isinstance(row, dict) and isinstance(row.get('Path'), str)}
    except (DeviceError, ValueError, KeyError, TypeError):
        return {}


def installation_dirs(path):
    folder = path if path.is_dir() else path.parent
    yield folder
    # MuMu12 has used both shell and nx_main. A running device can be nested
    # below nx_device/<Android version>/shell.
    for parent in (folder, *list(folder.parents)[:4]):
        for directory in ('nx_main', 'shell'):
            yield parent / directory


def manager_candidates():
    for path in running_mumu().values():
        for directory in installation_dirs(path):
            for name in CLI_NAMES:
                yield directory / name
    for name in CLI_NAMES:
        explicit = shutil.which(name)
        if explicit:
            yield Path(explicit)
    roots = [Path(os.environ.get('ProgramFiles', r'C:\Program Files')),
             Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'))]
    roots.extend(Path(f'{letter}:/') for letter in 'CDEFGHIJKLMNOPQRSTUVWXYZ' if Path(f'{letter}:/').is_dir())
    for root in roots:
        for name in ('MuMuPlayer', 'MuMuPlayer-12.0', 'MuMu Player', 'MuMu Player 12',
                     'Netease/MuMuPlayer', 'Netease/MuMu Player 12'):
            for directory in ('nx_main', 'shell'):
                yield root / name / directory / CLI_NAMES[0]


def binaries(selected):
    path = Path(selected).expanduser().resolve()
    require(path.is_file() or path.is_dir(), '所选 MuMu 路径不存在。请在多开器中打开安装位置后重新选择。')
    directories = list(dict.fromkeys(installation_dirs(path)))
    managers = ([path] if path.is_file() and path.name.lower() in {n.lower() for n in CLI_NAMES} else [])
    # Never search other drives when the user explicitly selected an installation.
    local = path if path.is_dir() else path.parent
    if local.name.lower() in ('shell', 'nx_main'):
        local = local.parent
    device_parent = next((p for p in (local, *local.parents) if p.name.lower() == 'nx_device'), None)
    if device_parent:
        local = device_parent.parent
    directories = [d for d in directories if d == local or local in d.parents]
    managers.extend(d / name for d in directories for name in CLI_NAMES)
    managers = list(dict.fromkeys(p for p in managers if p.is_file()))
    adb = next((d / 'adb.exe' for d in directories if (d / 'adb.exe').is_file()), None)
    require(managers, '所选安装目录中未找到 MuMuManager.exe 或 mumu-cli.exe。请选择 MuMu 12 主程序或管理器。')
    require(adb, '已找到 MuMu 管理器，但同一安装目录的 shell/nx_main 缺少 adb.exe。请检查 MuMu 安装完整性。')
    return managers, adb, local


def find_manager():
    for path in dict.fromkeys(manager_candidates()):
        if path.is_file():
            try:
                binaries(path)
                return path
            except DeviceError:
                continue
    return None


def normalize_instances(data):
    """Normalize the list/direct-record/keyed-map and wrapped JSON forms."""
    def records(value, depth=0):
        require(depth < 5, 'MuMu 实例 JSON 嵌套过深，无法识别。')
        if isinstance(value, list):
            return [row for item in value for row in records(item, depth + 1)]
        require(isinstance(value, dict), f'MuMu 实例 JSON 类型为 {type(value).__name__}，需要对象或列表。')
        code = value.get('error_code', value.get('code', 0))
        require(code in (None, 0, '0', 200, '200'),
                f'MuMu info 返回错误码 {code if isinstance(code, int) or str(code).isdigit() else "未知"}。'
                '请确认多开器正在运行、管理器与模拟器属于同一安装版本。')
        if 'index' in value:
            return [value]
        for key in ('data', 'instances', 'players', 'result'):
            if key in value and isinstance(value[key], (dict, list)):
                return records(value[key], depth + 1)
        numeric = [(key, row) for key, row in value.items() if str(key).isdigit()]
        if numeric:
            rows = []
            for key, row in numeric:
                require(isinstance(row, dict), f'MuMu 实例 {key} 的数据类型为 {type(row).__name__}，无法识别。')
                rows.extend(records({'index': key, **row}, depth + 1))
            return rows
        if not value:
            return []
        keys = ', '.join(str(key)[:36] for key in value if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', str(key)))
        raise DeviceError(f'MuMu info 返回了未识别的 JSON 结构（字段：{keys or "未知"}）。'
                          '请更新 MuMu 多开器或反馈该诊断。')

    def number(value, label, minimum=0, maximum=None):
        require((isinstance(value, int) and not isinstance(value, bool)) or
                (isinstance(value, str) and value.isdecimal()), f'MuMu 的 {label} 字段缺失或不是整数。')
        result = int(value)
        require(result >= minimum and (maximum is None or result <= maximum), f'MuMu 的 {label} 字段超出范围。')
        return result

    def flag(value, label):
        require(value in (None, False, True, 0, 1, '0', '1', 'false', 'true', 'False', 'True'),
                f'MuMu 的 {label} 状态字段无法识别。')
        return value in (True, 1, '1', 'true', 'True')

    normalized = []
    for row in records(data):
        index = str(number(row.get('index'), 'index'))
        name = row.get('name')
        require(isinstance(name, str) and name.strip(), f'MuMu 实例 {index} 缺少有效名称。')
        version = row.get('android_version')
        require(version is None or (isinstance(version, (int, float, str)) and not isinstance(version, bool)),
                f'MuMu 实例 {index} 的 Android 版本格式异常。请重新扫描实例。')
        # Older MuMu12 managers omit this field even for a running Android 12 instance.
        # Read the actual release over ADB once the selected device is connected.
        version = str(version).strip() if version is not None else None
        port = row.get('adb_port')
        pid = row.get('pid')
        normalized.append({**row, 'index': index, 'name': name, 'android_version': version or None,
                           'is_process_started': flag(row.get('is_process_started'), 'is_process_started'),
                           'is_android_started': flag(row.get('is_android_started'), 'is_android_started'),
                           'adb_port': number(port, 'adb_port', 1, 65535) if port not in (None, '', 0, '0') else None,
                           'pid': number(pid, 'pid', 1) if pid not in (None, '', 0, '0') else None})
    require(len({row['index'] for row in normalized}) == len(normalized), 'MuMu 返回重复实例编号，请重新扫描。')
    return sorted(normalized, key=lambda item: int(item['index']))


class MuMu:
    def __init__(self, manager):
        require(str(manager).strip(), '请先选择 MuMu 12 管理器或主程序。')
        self.managers, self.adb, self.installation = binaries(manager)
        self.manager = self.managers[0]

    def info(self, index='all'):
        failures = []
        for executable in dict.fromkeys((self.manager, *self.managers)):
            try:
                raw = command(executable, 'info', '-v', str(index), timeout=15,
                              description=f'{executable.name} info -v {index}')
                try:
                    parsed = json.loads(raw)
                except ValueError as error:
                    raise DeviceError(f'{executable.name} info 没有返回有效 JSON（{len(raw)} 字符）。'
                                      '可能是旧版管理器、错误的程序或 CLI 不兼容。') from error
                rows = normalize_instances(parsed)
                self.manager = executable
                if str(index) == 'all':
                    return rows
                require(len(rows) == 1 and rows[0]['index'] == str(index),
                        f'MuMu info 未返回唯一的实例 {index}。请重新扫描。')
                return rows[0]
            except DeviceError as error:
                failures.append(f'{executable.name}：{error}')
        raise DeviceError('；'.join(failures))

    def instances(self):
        values = self.info()
        require(values, 'MuMu 已响应，但未发现任何实例。请先在多开器中创建或启动 Android 12 实例。')
        return values

    def verify_process(self, info):
        pid = info.get('pid')
        processes = running_mumu() if pid else {}
        path = processes.get(pid)
        if path:
            require(self.installation in path.resolve().parents,
                    f'实例 {info["index"]} 的 PID {pid} 属于另一套 MuMu 安装。请从正在运行的多开器重新选择。')
        return path

    def open_device(self, index, name, notify, cancelled, expected=None):
        info = self.info(index)
        require(str(info.get('index')) == str(index) and info.get('name') == name,
                '实例已改变，请重新扫描并选择')
        if expected:
            for key in ('created_timestamp', 'adb_port', 'pid'):
                if expected.get(key) is not None:
                    require(info.get(key) == expected[key],
                            f'实例 {index} 的 {key} 已变化，请重新扫描并确认目标。')
        version = info.get('android_version')
        if version is None:
            notify('device', '旧版 MuMu 管理器未提供 Android 版本，将在 ADB 连接后读取并核对实际系统版本。')
        else:
            require(re.fullmatch(r'12(?:\.0+)*', version),
                    '当前工具仅验证 MuMu Android 12，请选择相应实例。')
        if not info.get('is_process_started'):
            notify('device', f'正在启动选中的 MuMu 实例 {index}（{name}）。')
            command(self.manager, 'control', '-v', str(index), 'launch', timeout=30)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not cancelled():
            info = self.info(index)
            if info.get('is_android_started') and info.get('adb_port'):
                port = int(info['adb_port'])
                require(info.get('adb_host_ip') == '127.0.0.1', '仅支持本机 MuMu 实例')
                require(info.get('name') == name and str(info.get('index')) == str(index),
                        '实例已改变，请重新扫描')
                path = self.verify_process(info)
                notify('device', f'实例 {index} · PID {info.get("pid") or "未知"} · ADB 127.0.0.1:{port}'
                       + (f' · 已核对进程 {path.name}' if path else ' · 由管理器确认端口，随后核对 Android 启动标识。'))
                command(self.adb, 'connect', f'127.0.0.1:{port}', timeout=12)
                device = Device(self, index, name, port)
                try:
                    ready = device.shell('getprop sys.boot_completed') == '1'
                except DeviceError as error:
                    notify('device_wait', f'ADB 尚未就绪：{error}')
                    ready = False
                if ready:
                    device.check()
                    actual_version = device.shell('getprop ro.build.version.release')
                    display_version = actual_version if re.fullmatch(r'[0-9]+(?:\.[0-9]+)*', actual_version) else '未知'
                    require(re.fullmatch(r'12(?:\.0+)*', actual_version),
                            f'ADB 已连接，但实际 Android 版本为 {display_version}。当前采集仅支持 Android 12。')
                    notify('device', f'ADB 设备身份及启动状态核对通过，实际 Android {display_version}。')
                    return device
            time.sleep(2)
        raise DeviceError('选中的模拟器未完成开机，或采集已经取消')


class Device:
    def __init__(self, mumu, index, name, port):
        self.mumu = mumu
        self.index = str(index)
        self.name = name
        self.port = port
        self.serial = f'127.0.0.1:{port}'
        self.boot = None
        self.uid = None

    def adb(self, *args, timeout=25):
        return command(self.mumu.adb, '-s', self.serial, *args, timeout=timeout)

    def shell(self, text):
        return self.adb('shell', text)

    def root(self, text):
        require("'" not in text, '内部设备命令格式错误')
        return self.shell("su -c '" + text + "'")

    def check(self):
        info = self.mumu.info(self.index)
        require(info.get('name') == self.name and str(info.get('index')) == self.index
                and info.get('adb_port') == self.port and info.get('adb_host_ip') == '127.0.0.1',
                '模拟器编号、名称或 ADB 端口已变化，停止采集。')
        boot = self.shell('cat /proc/sys/kernel/random/boot_id')
        require(re.fullmatch(r'[0-9a-f-]{36}', boot), '无法读取模拟器启动标识')
        if self.boot is None:
            self.boot = boot
        require(self.boot == boot, '模拟器已重启，停止采集')
        return boot

    def account_count(self):
        # Filter on the device; no account names or credentials reach the PC.
        lines = self.shell('dumpsys account | grep -E "^User UserInfo|^[[:space:]]*Accounts: [0-9]+"')
        current = None
        counts = {}
        for line in lines.splitlines():
            user = re.match(r'User UserInfo\{(\d+):', line)
            if user:
                current = int(user.group(1))
            count = re.search(r'Accounts: (\d+)', line)
            if count and current is not None:
                counts[current] = int(count.group(1))
        require(set(counts) == {0}, '当前安卓用户结构未验证；请使用普通主用户')
        return counts[0]

    def verify_apk(self):
        paths = self.shell('pm path ' + GAME).replace('package:', '').splitlines()
        hashes = {}
        for path in paths:
            require(re.fullmatch(r'/data/app/[\w.=~/+-]+', path),
                    '找不到匹配的原签名游戏安装文件')
            result = self.shell('sha256sum ' + path).split()
            require(result and re.fullmatch(r'[0-9a-f]{64}', result[0]),
                    '无法读取 APK 文件摘要。请检查原版游戏安装和模拟器文件访问权限。')
            name = Path(path).name
            require(name not in hashes, '检测到重复的 APK 文件名')
            hashes[name] = result[0]
        require(set(hashes) == {'base.apk', ARM64_SPLIT},
                '需要 base.apk 和 split_config.arm64_v8a.apk 两个安装文件')
        require(hashes['base.apk'] == BASE_SHA256, 'base.apk 与已验证的原版 8.3.1 (180) 不匹配')
        # Keep the installed split digest for the end-of-session comparison.
        return hashes

    def preflight(self):
        self.check()
        require(self.root('id').startswith('uid=0(root)'), '请在选中的 MuMu 设置中启用 root 权限')
        require(self.shell('am get-current-user') == '0', '请切换至 Android 主用户')
        users = re.findall(r'UserInfo\{(\d+):', self.shell('pm list users'))
        require(users == ['0'], '当前仅支持单一 Android 主用户')
        count = self.account_count()
        match = re.fullmatch(r'package:' + re.escape(GAME) + r' uid:(\d+)',
                             self.shell(f'pm list packages -U --user 0 {GAME}'))
        require(match, '游戏未安装在 Android 主用户中')
        self.uid = int(match.group(1))
        return {'account_count': count, 'apk_hashes': self.verify_apk(),
                'boot_sha256': hashlib.sha256(self.boot.encode()).hexdigest()}

    def pids(self):
        return {int(pid) for pid in self.shell('pidof ' + GAME + ' || true').split() if pid.isdigit()}

    def force_stop(self):
        self.check()
        self.shell('am force-stop --user 0 ' + GAME)

    def ca_digest(self):
        return self.root(f'sha256sum {SYSTEM}/* | sha256sum').split()[0]

    def system_readonly(self):
        lines = [line for line in self.root('mount').splitlines() if ' on /system type ' in line]
        require(len(lines) == 1, '无法确认系统分区状态')
        return '(ro,' in lines[0]

    def exit_reasons(self, pids):
        # ActivityManager exit-info may contain textual descriptions. Keep only
        # the reason enum associated with a PID seen in this capture.
        result = {}
        text = self.shell(f'dumpsys activity exit-info {GAME} | grep -E "pid=|reason=" || true')
        current = None
        for line in text.splitlines():
            match = re.search(r'\bpid=(\d+)', line)
            if match:
                current = int(match.group(1))
            reason = re.search(r'\breason=(\d+)\s*\(([A-Z_ -]+)\)', line)
            if reason and current in pids and current not in result:
                result[current] = {'code': int(reason.group(1)), 'name': reason.group(2)}
        return result
