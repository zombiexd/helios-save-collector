"""Regression fixtures for MuMu manager output and selection safety."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from save_tool_device import ARM64_SPLIT, BASE_SHA256, GAME, Device, DeviceError, MuMu, binaries, normalize_instances


class ManagerOutputTests(unittest.TestCase):
    def setUp(self):
        self.instance = {'index': '1', 'name': 'Example', 'android_version': '12.0',
                         'is_android_started': True, 'is_process_started': True,
                         'adb_host_ip': '127.0.0.1', 'adb_port': 16416, 'pid': 42}

    def test_shapes(self):
        for data in (self.instance, [self.instance], {'1': self.instance, 'error_code': 0},
                     {'error_code': 0, 'data': [self.instance]},
                     {'result': {'instances': {'1': self.instance}}}):
            with self.subTest(data=data):
                self.assertEqual(normalize_instances(data), [self.instance])

    def test_string_fields(self):
        result = normalize_instances({'1': {**self.instance, 'index': 1,
                                            'is_android_started': 'true', 'is_process_started': '1',
                                            'adb_port': '16416', 'pid': '42'}})
        self.assertEqual(result, [self.instance])

    def test_keyed_record_without_index(self):
        row = {key: value for key, value in self.instance.items() if key != 'index'}
        self.assertEqual(normalize_instances({'1': row}), [self.instance])

    def test_legacy_manager_without_android_version(self):
        # Older MuMu12 info -v all returns a single record without the field.
        row = {key: value for key, value in self.instance.items() if key != 'android_version'}
        row.update(index='0', adb_port=16384)
        self.assertEqual(normalize_instances(row), [{**row, 'android_version': None}])
        for missing in (None, ''):
            self.assertIsNone(normalize_instances({**row, 'android_version': missing})[0]['android_version'])

    def test_legacy_manager_verifies_android_over_adb(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = root / 'MuMuManager.exe'
            manager.touch()
            (root / 'adb.exe').touch()
            mumu = MuMu(manager)
            row = {**self.instance, 'index': '0', 'adb_port': 16384, 'android_version': None}
            for version in ('12', '11'):
                with self.subTest(version=version), patch.object(mumu, 'info', return_value=row), \
                        patch.object(mumu, 'verify_process', return_value=None), \
                        patch('save_tool_device.command') as command, \
                        patch('save_tool_device.Device') as device:
                    device.return_value.shell.side_effect = ['1', version]
                    if version == '12':
                        result = mumu.open_device('0', 'Example', lambda *_: None, lambda: False, expected=row)
                        self.assertIs(result, device.return_value)
                    else:
                        with self.assertRaisesRegex(DeviceError, 'ADB 已连接.*11'):
                            mumu.open_device('0', 'Example', lambda *_: None, lambda: False, expected=row)
                    command.assert_called_once_with(mumu.adb, 'connect', '127.0.0.1:16384', timeout=12)
                    device.return_value.check.assert_called_once()
                    device.return_value.shell.assert_called_with('getprop ro.build.version.release')

    def test_invalid_shape_reports_actionable_error(self):
        cases = [({'error_code': -1, 'error_msg': 'opaque'}, '错误码'),
                 ({'error_code': 0, 'error_msg': ''}, '未识别的 JSON'),
                 ({'1': None}, '数据类型'), (5, 'JSON 类型'),
                 ([self.instance, self.instance], '重复实例编号'),
                 ({**self.instance, 'adb_port': 'unknown'}, 'adb_port')]
        for data, message in cases:
            with self.subTest(data=data), self.assertRaisesRegex(DeviceError, message):
                normalize_instances(data)

    def test_same_installation_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'shell').mkdir()
            (root / 'nx_main').mkdir()
            manager = root / 'shell' / 'MuMuManager.exe'
            cli = root / 'nx_main' / 'mumu-cli.exe'
            adb = root / 'nx_main' / 'adb.exe'
            player = root / 'nx_main' / 'MuMuNxMain.exe'
            for path in (manager, cli, adb, player):
                path.touch()
            self.assertEqual(binaries(player)[1], adb)
            mumu = MuMu(manager)
            with patch('save_tool_device.command', side_effect=[
                    json.dumps({'error_code': 1}), json.dumps({'data': [self.instance]})]):
                self.assertEqual(mumu.instances(), [self.instance])
                self.assertEqual(mumu.manager, cli)

    def test_reject_stale_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = root / 'MuMuManager.exe'
            manager.touch()
            (root / 'adb.exe').touch()
            mumu = MuMu(manager)
            with patch.object(mumu, 'info', return_value={**self.instance, 'pid': 43}):
                with self.assertRaisesRegex(DeviceError, 'pid.*已变化'):
                    mumu.open_device('1', 'Example', lambda *_: None, lambda: False, expected=self.instance)


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.device = object.__new__(Device)
        self.device.boot = 'test'
        self.device.check = lambda: None
        self.device.root = lambda cmd: 'uid=0(root)'
        self.device.shell = self.shell
        self.count = 0
        self.files = {'base.apk': BASE_SHA256, ARM64_SPLIT: 'a' * 64}

    def shell(self, cmd):
        if cmd.startswith('dumpsys account'):
            return f'User UserInfo{{0:Owner:13}}\n  Accounts: {self.count}'
        if cmd.startswith('sha256sum '):
            return self.files[Path(cmd).name]
        return {
            'am get-current-user': '0',
            'pm list users': 'UserInfo{0:Owner:13}',
            'pm list packages -U --user 0 ' + GAME: 'package:' + GAME + ' uid:10001',
            'pm path ' + GAME: '\n'.join('package:/data/app/game/' + f for f in self.files)
        }[cmd]

    def test_zero_and_existing_accounts(self):
        for self.count in (0, 1, 3):
            self.assertEqual(self.device.preflight()['account_count'], self.count)

    def test_split_is_session_specific(self):
        before = self.device.preflight()['apk_hashes']
        self.assertEqual(before, self.files)
        self.files[ARM64_SPLIT] = 'b' * 64
        self.assertNotEqual(before, self.device.verify_apk())

    def test_wrong_base(self):
        self.files['base.apk'] = 'c' * 64
        with self.assertRaises(DeviceError):
            self.device.preflight()

    def test_missing_or_extra_split(self):
        del self.files[ARM64_SPLIT]
        with self.assertRaises(DeviceError):
            self.device.preflight()
        self.files.update({ARM64_SPLIT: 'd' * 64, 'extra.apk': 'e' * 64})
        with self.assertRaises(DeviceError):
            self.device.preflight()

    def test_bad_split_digest(self):
        self.files[ARM64_SPLIT] = 'invalid'
        with self.assertRaises(DeviceError):
            self.device.preflight()


if __name__ == '__main__':
    unittest.main()
