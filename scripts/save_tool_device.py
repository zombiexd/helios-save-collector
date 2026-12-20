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
APK_HASHES = {
    'base.apk': '2a61b9b567059439aa3b30b76549702ca9a5b327878a86e451f4b373aaf20708',
    'split_config.arm64_v8a.apk': '16a1c8892f62ab5ff4b4a58b8c8ce3342226973e66b06ba47fd7628b18e15b66',
}


class DeviceError(RuntimeError):
    """Message is safe to display. Raw ADB output is intentionally excluded."""


def require(condition, message):
    if not condition:
        raise DeviceError(message)


def command(*args, timeout=30):
    result = subprocess.run([str(arg) for arg in args], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=timeout,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise DeviceError('MuMu/ADB 命令失败，请检查模拟器连接及 root 设置')
    return result.stdout.decode('utf-8', errors='replace').strip()


def manager_candidates():
    explicit = shutil.which('MuMuManager.exe')
    if explicit:
        yield Path(explicit)
    for root in [Path(str(os.environ.get('ProgramFiles', r'C:\Program Files'))),
                 Path(str(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'))),
                 Path('E:/'), Path('D:/'), Path('C:/')]:
        for name in ('MuMuPlayer', 'MuMu Player', 'Netease/MuMuPlayer'):
            yield root / name / 'nx_main/MuMuManager.exe'


def find_manager():
    return next((p for p in manager_candidates() if p.is_file() and p.with_name('adb.exe').is_file()), None)


class MuMu:
    def __init__(self, manager):
        self.manager = Path(manager).resolve()
        self.adb = self.manager.with_name('adb.exe')
        require(self.manager.name.lower() == 'mumumanager.exe' and self.manager.is_file()
                and self.adb.is_file(), '请选择 MuMuManager.exe（同目录需有 adb.exe）')

    def info(self, index='all'):
        return json.loads(command(self.manager, 'info', '-v', str(index), timeout=15))

    def instances(self):
        values = self.info()
        require(isinstance(values, dict), 'MuMu 实例列表格式不支持')
        return sorted(values.values(), key=lambda item: int(item['index']))

    def open_device(self, index, name, notify, cancelled):
        info = self.info(index)
        require(str(info.get('index')) == str(index) and info.get('name') == name,
                '实例已改变，请重新扫描并选择')
        require(info.get('android_version') == '12.0', '当前工具仅验证 MuMu Android 12')
        if not info.get('is_process_started'):
            notify('device', '正在启动选中的 MuMu 实例')
            command(self.manager, 'control', '-v', str(index), 'launch', timeout=30)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not cancelled():
            info = self.info(index)
            if info.get('is_android_started') and info.get('adb_port'):
                port = int(info['adb_port'])
                require(info.get('adb_host_ip') == '127.0.0.1', '仅支持本机 MuMu 实例')
                require(info.get('name') == name and str(info.get('index')) == str(index),
                        '实例已改变，请重新扫描')
                command(self.adb, 'connect', f'127.0.0.1:{port}', timeout=12)
                device = Device(self, index, name, port)
                try:
                    if device.shell('getprop sys.boot_completed') == '1':
                        return device
                except (DeviceError, subprocess.TimeoutExpired):
                    pass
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
                and info.get('adb_port') == self.port, '模拟器标识已变化，停止采集')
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
            digest = self.shell('sha256sum ' + path).split()[0]
            hashes[Path(path).name] = digest
        require(hashes == APK_HASHES, '需要已验证的原签名 8.3.1 ARM64 分包，当前版本或文件不匹配')
        return hashes

    def preflight(self):
        self.check()
        require(self.root('id').startswith('uid=0(root)'), '请在选中的 MuMu 设置中启用 root 权限')
        require(self.shell('am get-current-user') == '0', '请切换至 Android 主用户')
        users = re.findall(r'UserInfo\{(\d+):', self.shell('pm list users'))
        require(users == ['0'], '当前仅支持单一 Android 主用户')
        count = self.account_count()
        require(count >= 1, '请先在选中的模拟器中正常登录 Google 账号并确认已有官服存档')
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
