"""Regression fixtures for MuMu manager output and selection safety."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from save_tool_device import DeviceError, MuMu, binaries, normalize_instances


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


if __name__ == '__main__':
    unittest.main()
