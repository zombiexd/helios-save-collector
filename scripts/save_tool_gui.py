"""HELIOS official-account save capture, local Windows desktop UI."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import queue
import shutil
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from official_capture23 import run_capture
from save_tool_device import MuMu, DeviceError, find_manager
from save_tool_export import export_archive, verify_zip


VERSION = '1.0.3'
PAGES = (
    ('登录 / 大厅', ('user', 'user_cards', 'user_profile'), '进入标题后点击开始'),
    ('卡牌收藏', ('user_card_collections', 'user_memoria_collections'), '菜单 → 卡牌收藏'),
    ('英雄房间', ('user_character_notices',), '菜单 → 英雄房间'),
    ('插画相册', ('user_still_collections',), '菜单 → 插画相册'),
    ('背景收藏', ('user_home_backgrounds',), '大厅三个点 → 角色 → 背景 → 取消'),
    ('司令室 / 巡逻', ('user_rooms', 'user_room_items', 'user_patrols'), '菜单 → 司令室，再浏览巡逻地图'),
    ('关卡 / 剧情', ('user_quests', 'user_stories', 'user_recommended_stories'), '打开 Quest 与 Story 入口'),
    ('礼物 / 历史', ('user_presents',), '大厅礼物 → 列表及历史，保持未领取状态'),
    ('Order / 历史', ('user_gachas',), '打开 Order → 过去的结果'),
)
ROOT_EQUIVALENT = {'user': 'user', 'user_room_items': 'user_room_items',
                   'presents': 'user_presents', 'user_gacha': 'user_gachas'}
INSTRUCTIONS = (
    '① 在 MuMu Android 12 安装原版 8.3.1 ARM64 游戏并启用模拟器 root。'
    '提前进入自己的游戏存档，确认能到达大厅。采集器无需登录 Google。\n'
    '② 扫描或浏览选择 MuMu 主程序/管理器，核对实例编号、名称、PID 和 ADB 端口，可先点击「测试连接」。'
    '选择保存目录并勾选授权。工具会启动实例、重启游戏及临时配置采集通道。\n'
    '③ 游戏显示标题后正常进入大厅，再按下方顺序浏览页面。变更设置界面选择取消，避免领取奖励、'
    '执行抽卡或数据联携。\n'
    '④ 点击「结束并导出」后工具会主动关闭游戏、回收网络配置并验证 ZIP。'
    '采集状态和缺失类别以实际覆盖统计为准。'
)


def describe_error(error, stage):
    if isinstance(error, DeviceError):
        return f'{stage}失败（DeviceError）：{error}'
    if isinstance(error, (TypeError, KeyError, ValueError)):
        return f'{stage}失败（{type(error).__name__}）：数据或命令输出格式异常。请核对 MuMu 版本，并复制运行诊断反馈。'
    if isinstance(error, OSError):
        return f'{stage}失败（{type(error).__name__}，系统错误 {error.errno}）：请检查文件路径、目录写入权限和可用磁盘空间。'
    return f'{stage}失败（{type(error).__name__}）：请重试并反馈运行诊断；若涉及采集，请先确认网络回收状态。'


class Journal:
    def __init__(self, path, events):
        self.path = path
        self.events = events
        self.lock = threading.Lock()

    def __call__(self, kind, message, **fields):
        row = {'time': dt.datetime.now().astimezone().isoformat(), 'kind': kind,
               'message': message, **fields}
        with self.lock:
            with self.path.open('a', encoding='utf8') as file:
                file.write(json.dumps(row, ensure_ascii=False) + '\n')
        self.events.put(('log', row))


class App:
    def __init__(self, root, manager=None, output=None):
        self.root = root
        root.title(f'HELIOS 官服存档采集工具 v{VERSION}')
        root.geometry('1040x780')
        root.minsize(920, 690)
        root.configure(bg='#f3f6fa')
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.events = queue.Queue()
        self.worker = None
        self.device_worker = None
        self.scanned_manager = None
        self.scanned_cli = None
        self.stop = None
        self.instances = []
        self.capture_dir = None
        self.last_zip = None
        self.closing = False
        self.seen_routes = set()
        self.manager = tk.StringVar(value=str(manager or find_manager() or ''))
        default = Path.home() / 'Desktop' / 'HELIOS存档备份'
        if not default.parent.exists():
            default = Path.home() / 'Documents' / 'HELIOS存档备份'
        self.output = tk.StringVar(value=str(output or default))
        self.selected = tk.StringVar()
        self.duration = tk.StringVar(value='20')
        self.consent = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value='等待选择模拟器')
        self.counter = tk.StringVar(value='0 条回包 · 0 / 74 类')
        self.build()
        self.root.after(100, self.poll)
        if self.manager.get():
            self.root.after(150, self.scan)

    def build(self):
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('.', font=('Microsoft YaHei UI', 10))
        style.configure('TFrame', background='#f3f6fa')
        style.configure('Card.TFrame', background='white')
        style.configure('TLabel', background='#f3f6fa', foreground='#26384f')
        style.configure('Card.TLabel', background='white', foreground='#26384f')
        style.configure('Heading.TLabel', font=('Microsoft YaHei UI', 14, 'bold'), background='white')
        style.configure('Primary.TButton', font=('Microsoft YaHei UI', 11, 'bold'),
                        background='#1953a6', foreground='white', padding=(14, 10))
        style.map('Primary.TButton', background=[('disabled', '#869bb7'), ('active', '#0d397c')],
                  foreground=[('disabled', '#f3f6fa')])
        style.configure('TButton', padding=(10, 5))
        style.configure('Treeview', rowheight=24, font=('Microsoft YaHei UI', 9))
        style.configure('Treeview.Heading', font=('Microsoft YaHei UI', 9, 'bold'))
        title = tk.Frame(self.root, background='#12385e', padx=22, pady=17)
        title.pack(fill='x')
        tk.Label(title, text='HELIOS 官服存档采集', font=('Microsoft YaHei UI', 20, 'bold'),
                 fg='white', bg='#12385e').pack(anchor='w')
        tk.Label(title, text='本机备份 · 原版正常登录 · 独立业务响应与校验清单',
                 font=('Microsoft YaHei UI', 10), fg='#d7e7fa', bg='#12385e').pack(anchor='w')

        content = ttk.Frame(self.root, padding=(16, 10))
        content.pack(fill='both', expand=True)
        config = ttk.Frame(content, style='Card.TFrame', padding=12)
        config.pack(fill='x', pady=(0, 8))
        config.columnconfigure(1, weight=1)
        ttk.Label(config, text='MuMu 管理器', style='Card.TLabel').grid(row=0, column=0, sticky='w', padx=(0, 8), pady=3)
        self.manager_entry = ttk.Entry(config, textvariable=self.manager)
        self.manager_entry.grid(row=0, column=1, sticky='ew', padx=(0, 6), pady=3)
        self.browse_button = ttk.Button(config, text='浏览', command=self.browse_manager)
        self.browse_button.grid(row=0, column=2, padx=3)
        self.scan_button = ttk.Button(config, text='扫描实例', command=self.scan)
        self.scan_button.grid(row=0, column=3)
        ttk.Label(config, text='目标实例', style='Card.TLabel').grid(row=1, column=0, sticky='w', pady=3)
        self.combo = ttk.Combobox(config, textvariable=self.selected, state='readonly')
        self.combo.grid(row=1, column=1, columnspan=3, sticky='ew', pady=3)
        self.combo.bind('<<ComboboxSelected>>', lambda _event: self.consent.set(False))
        self.manager.trace_add('write', self.manager_changed)
        ttk.Label(config, text='备份目录', style='Card.TLabel').grid(row=2, column=0, sticky='w', pady=3)
        self.output_entry = ttk.Entry(config, textvariable=self.output)
        self.output_entry.grid(row=2, column=1, columnspan=2, sticky='ew', padx=(0, 6))
        self.folder_button = ttk.Button(config, text='选择目录', command=self.browse_output)
        self.folder_button.grid(row=2, column=3)
        ttk.Label(config, text='最长时限', style='Card.TLabel').grid(row=3, column=0, sticky='w', pady=3)
        self.duration_box = ttk.Combobox(config, textvariable=self.duration, values=('5', '10', '15', '20'),
                                         state='readonly', width=8)
        self.duration_box.grid(row=3, column=1, sticky='w')
        ttk.Label(config, text='分钟，结束后自动导出；可以提前点击结束。', style='Card.TLabel').grid(
            row=3, column=1, columnspan=3, sticky='w', padx=(90, 0))
        self.checkbox = tk.Checkbutton(config, variable=self.consent, text='我确认只采集本人有权访问的已有官服账号，开始时允许重启游戏。',
                                       font=('Microsoft YaHei UI', 10), bg='white', activebackground='white', anchor='w')
        self.checkbox.grid(row=4, column=0, columnspan=4, sticky='w', pady=(7, 0))
        self.start_button = ttk.Button(config, style='Primary.TButton', text='开始采集', command=self.start)
        self.start_button.grid(row=5, column=0, sticky='w', pady=(7, 0))
        self.test_button = ttk.Button(config, text='测试连接', command=self.test_connection)
        self.test_button.grid(row=5, column=1, sticky='w', padx=(12, 0), pady=(7, 0))
        self.stop_button = ttk.Button(config, text='结束并导出', command=self.finish, state='disabled')
        self.stop_button.grid(row=5, column=2, columnspan=2, sticky='e', pady=(7, 0))

        instruction_box = ttk.Frame(content, style='Card.TFrame', padding=10)
        instruction_box.pack(fill='x', pady=(0, 8))
        ttk.Label(instruction_box, text='使用方法', style='Heading.TLabel').pack(anchor='w')
        instructions = tk.Label(instruction_box, text=INSTRUCTIONS, justify='left', anchor='w',
                                bg='white', fg='#33455a', font=('Microsoft YaHei UI', 9), wraplength=990)
        instructions.pack(fill='x', pady=(4, 0))

        statbox = ttk.Frame(content, padding=(0, 4))
        statbox.pack(fill='x')
        ttk.Label(statbox, textvariable=self.status, font=('Microsoft YaHei UI', 11, 'bold')).pack(side='left')
        ttk.Label(statbox, textvariable=self.counter, font=('Microsoft YaHei UI', 12, 'bold'),
                  foreground='#1953a6').pack(side='right')
        self.bar = ttk.Progressbar(content, maximum=74, mode='determinate')
        self.bar.pack(fill='x', pady=(0, 8))
        actions = ttk.Frame(content)
        actions.pack(side='bottom', fill='x', pady=(8, 0))
        ttk.Button(actions, text='打开备份目录', command=self.open_output).pack(side='left')
        ttk.Button(actions, text='验证 ZIP', command=self.verify_file).pack(side='left', padx=6)
        self.result_text = ttk.Label(actions, text='备份数据仅保存在本机', foreground='#53677d')
        self.result_text.pack(side='right')
        body = ttk.Panedwindow(content, orient='horizontal')
        body.pack(fill='both', expand=True)
        left = ttk.Frame(body, style='Card.TFrame', padding=8)
        right = ttk.Frame(body, style='Card.TFrame', padding=8)
        body.add(left, weight=5)
        body.add(right, weight=4)
        ttk.Label(left, text='页面采集进度', style='Heading.TLabel').pack(anchor='w', pady=(0, 5))
        page_frame = ttk.Frame(left, style='Card.TFrame')
        page_frame.pack(fill='both', expand=True)
        self.pages = ttk.Treeview(page_frame, columns=('page', 'status', 'hint'), show='headings', height=7)
        for key, name, width in [('page', '页面', 96), ('status', '观测字段', 80), ('hint', '操作入口', 248)]:
            self.pages.heading(key, text=name)
            self.pages.column(key, width=width, minwidth=80, stretch=(key == 'hint'))
        for index, (name, keys, hint) in enumerate(PAGES):
            self.pages.insert('', 'end', iid=str(index), values=(name, f'0 / {len(keys)}', hint))
        page_scroll = ttk.Scrollbar(page_frame, command=self.pages.yview)
        self.pages.configure(yscrollcommand=page_scroll.set)
        page_scroll.pack(side='right', fill='y')
        self.pages.pack(side='left', fill='both', expand=True)
        ttk.Label(left, text='其它类型与空集合以 ZIP 中的 manifest.json 为准。', style='Card.TLabel',
                  font=('Microsoft YaHei UI', 9)).pack(anchor='w', pady=(5, 0))
        ttk.Label(right, text='运行诊断', style='Heading.TLabel').pack(anchor='w', pady=(0, 5))
        ttk.Button(right, text='复制诊断', command=self.copy_log).pack(anchor='e', pady=(0, 4))
        logframe = ttk.Frame(right, style='Card.TFrame')
        logframe.pack(fill='both', expand=True)
        self.log = tk.Text(logframe, wrap='word', height=8, font=('Consolas', 9), bg='#f5f8fc',
                           fg='#24384c', relief='flat', padx=7, pady=7, state='disabled')
        sb = ttk.Scrollbar(logframe, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.log.tag_configure('error', foreground='#b13726')
        self.log.tag_configure('planned', foreground='#225a97')

    def browse_manager(self):
        selected = filedialog.askopenfilename(title='选择 MuMu 管理器、mumu-cli 或模拟器主程序',
                                              filetypes=[('可执行程序', '*.exe')])
        if selected:
            self.manager.set(selected)
            self.scan()

    def browse_output(self):
        selected = filedialog.askdirectory(title='选择私人备份位置')
        if selected:
            self.output.set(selected)

    def manager_changed(self, *_args):
        self.scanned_manager = None
        self.scanned_cli = None
        self.instances = []
        self.combo['values'] = ()
        self.selected.set('')
        self.consent.set(False)

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log.get('1.0', 'end-1c'))

    def scan(self):
        if self.worker or self.device_worker:
            return
        selected = self.manager.get()
        self.manager_changed()
        self.status.set('正在读取 MuMu 实例列表')
        self.log_line('device', f'正在扫描所选安装位置：{selected or "未选择"}')
        self.set_running(True)
        self.stop_button.configure(state='disabled')
        self.device_worker = threading.Thread(target=self.scan_instances, args=(selected,), daemon=True)
        self.device_worker.start()

    def scan_instances(self, selected):
        try:
            mumu = MuMu(selected)
            instances = mumu.instances()
            self.events.put(('scan_done', (selected, mumu, instances, None)))
        except Exception as error:
            self.events.put(('scan_done', (selected, None, [], describe_error(error, '实例扫描'))))

    def display_scan(self, data):
        selected, mumu, instances, error = data
        self.device_worker = None
        self.set_running(False)
        if error:
            self.status.set('扫描失败，请查看运行诊断')
            self.log_line('device_error', error)
            return
        if selected != self.manager.get():
            self.status.set('路径已修改，请重新扫描')
            return
        self.scanned_manager = selected
        self.scanned_cli = mumu.manager
        self.instances = instances
        labels = []
        self.log_line('device', f'管理器：{mumu.manager}；ADB：{mumu.adb}')
        for item in instances:
            state = ('运行中' if item['is_android_started'] else
                     '启动中' if item['is_process_started'] else '已关闭')
            version = item['android_version'] or '待连接确认'
            label = (f"{item['index']}  {item['name']}  · Android {version}  · {state}"
                     f" · PID {item['pid'] or '—'} · ADB {item['adb_port'] or '—'}")
            labels.append(label)
            self.log_line('device', label)
            if item['android_version'] is None:
                self.log_line('device', f'实例 {item["index"]} 的旧版管理器未报告 Android 版本，可点击测试连接确认。')
        self.combo['values'] = labels
        self.status.set(f'已发现 {len(instances)} 个实例，请核对编号和账号后选择')

    def set_running(self, running):
        for control in (self.manager_entry, self.output_entry, self.browse_button, self.scan_button,
                        self.folder_button, self.checkbox, self.start_button, self.test_button):
            control.configure(state='disabled' if running else 'normal')
        self.combo.configure(state='disabled' if running else 'readonly')
        self.duration_box.configure(state='disabled' if running else 'readonly')
        self.stop_button.configure(state='normal' if running else 'disabled')

    def start(self):
        if self.worker or self.device_worker:
            return
        if self.scanned_manager != self.manager.get():
            messagebox.showinfo('重新扫描', 'MuMu 路径已改变，请重新扫描并选择实例。')
            return
        index = self.combo.current()
        if not self.consent.get() or not 0 <= index < len(self.instances):
            messagebox.showinfo('确认采集对象', '请选择本人使用的模拟器实例，并勾选账号采集确认。')
            return
        selection = self.instances[index].copy()
        manager = self.scanned_cli
        output = Path(self.output.get()).expanduser()
        if not self.output.get().strip():
            messagebox.showinfo('选择目录', '请选择存档保存位置。')
            return
        run_name = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        session = output / '采集原始记录' / run_name
        self.capture_dir = session / 'responses'
        self.stop = threading.Event()
        self.seen_routes.clear()
        self.set_running(True)
        self.status.set('正在检查目标实例与网络')
        self.counter.set('0 条回包 · 0 / 74 类')
        self.bar['value'] = 0
        self.last_zip = None
        self.result_text.configure(text='正在采集，原始响应即时保存')
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')
        duration = int(self.duration.get()) * 60
        self.worker = threading.Thread(target=self.acquire,
                                       args=(manager, selection, session, output, duration), daemon=False)
        self.worker.start()

    def test_connection(self):
        if self.worker or self.device_worker:
            return
        if self.scanned_manager != self.manager.get():
            messagebox.showinfo('重新扫描', '请先扫描当前 MuMu 安装并选择目标实例。')
            return
        index = self.combo.current()
        if not 0 <= index < len(self.instances):
            messagebox.showinfo('选择实例', '请先选择要测试连接的实例。')
            return
        selection = self.instances[index].copy()
        self.status.set('正在测试 ADB 连接')
        self.log_line('device', f'开始测试实例 {selection["index"]}（{selection["name"]}）的设备连接。')
        self.set_running(True)
        self.stop_button.configure(state='disabled')
        self.device_worker = threading.Thread(target=self.check_connection,
                                              args=(self.scanned_cli, selection), daemon=True)
        self.device_worker.start()

    def check_connection(self, manager, selection):
        def notify(kind, message):
            self.events.put(('log', {'kind': kind, 'message': message}))

        try:
            target = MuMu(manager).open_device(selection['index'], selection['name'], notify,
                                              lambda: False, expected=selection)
            message = f'连接成功 · 实例 {target.index} · ADB {target.serial}。设备已就绪，可按说明开始采集。'
            self.events.put(('connection_done', (True, message)))
        except Exception as error:
            self.events.put(('connection_done', (False, describe_error(error, '连接测试'))))

    def acquire(self, manager, selection, session, output, duration):
        result = None
        journal = None
        exported = None
        error_text = None
        try:
            session.mkdir(parents=True, exist_ok=False)
            journal = Journal(session / 'diagnostics.jsonl', self.events)
            journal('selection', f'开始采集实例 {selection["index"]}（{selection["name"]}），正在检查管理器及 ADB。',
                    instance=selection['index'])
            target = MuMu(manager).open_device(selection['index'], selection['name'], journal, self.stop.is_set,
                                              expected=selection)
            journal('device', f'已连接选中的 MuMu 实例，ADB 端口 {target.port}。', port=target.port)
            result = run_capture(target, session / 'responses', duration, self.stop, journal)
        except Exception as error:
            error_text = describe_error(error, '连接或采集')
            if journal:
                journal('capture_error', error_text)
            else:
                self.events.put(('log', {'kind': 'capture_error', 'message': error_text}))
        try:
            directory = session / 'responses'
            if directory.is_dir() and (directory / 'coverage.json').is_file():
                shutil.copyfile(session / 'diagnostics.jsonl', directory / 'diagnostics.jsonl')
                report = json.loads((directory / 'coverage.json').read_text(encoding='utf8'))
                if report['responses']:
                    exported = output / f'HELIOS-存档-{session.name}.zip'
                    manifest = export_archive(directory, exported, result)
                    journal('export_done', 'ZIP 已生成并逐项校验通过。',
                            responses=manifest['responses'], observed=manifest['observed_count'])
                else:
                    journal('empty', '本轮有效回包为 0，诊断记录已保留；请核对游戏登录状态及网络。')
        except Exception as error:
            exported = None
            error_text = describe_error(error, 'ZIP 导出')
            if journal:
                journal('export_error', error_text + ' 原始采集文件仍保留。')
        self.events.put(('done', {'path': str(exported) if exported else None, 'result': result, 'error': error_text}))

    def finish(self):
        if self.stop and self.worker:
            self.status.set('正在结束采集并回收网络，请等待')
            self.stop_button.configure(state='disabled')
            self.stop.set()

    def log_line(self, kind, message, **fields):
        if fields.get('route'):
            message = f"{fields['route']}  {message}"
        if fields.get('error'):
            message += ' · ' + str(fields['error'])
        if fields.get('reason'):
            message += ' · ' + str(fields['reason'])
        if fields.get('exit_reasons'):
            message += ' · ' + json.dumps(fields['exit_reasons'], ensure_ascii=False)
        tag = ('error' if kind in ('device_error', 'device_wait', 'blocked', 'tls_error', 'tls_rejected', 'upstream_error', 'capture_error',
                                  'decode_error', 'cleanup_error', 'unexpected_exit', 'export_error')
               else 'planned' if kind in ('planned_stop', 'planned_restart', 'cleanup_start') else '')
        self.log.configure(state='normal')
        self.log.insert('end', f"{dt.datetime.now().strftime('%H:%M:%S')} {message}\n", tag)
        self.log.see('end')
        self.log.configure(state='disabled')

    def update_progress(self):
        if not self.capture_dir:
            return
        path = self.capture_dir / 'coverage.json'
        if not path.exists():
            return
        try:
            report = json.loads(path.read_text(encoding='utf8'))
        except (OSError, ValueError):
            return
        observed = {key for key, value in report['fields'].items() if value['responses']}
        observed.update(ROOT_EQUIVALENT[key] for key in report.get('root_counts', {}) if key in ROOT_EQUIVALENT)
        self.counter.set(f"{report['responses']} 条回包 · {len(observed)} / 74 类")
        self.bar['value'] = len(observed)
        for index, (name, keys, hint) in enumerate(PAGES):
            count = sum(key in observed for key in keys)
            self.pages.item(str(index), values=(name, f'{count} / {len(keys)}', hint))

    def poll(self):
        while True:
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'log':
                row = data.copy()
                event_kind = row.pop('kind')
                message = row.pop('message')
                self.log_line(event_kind, message, **row)
                if event_kind == 'ready':
                    self.status.set('采集进行中，请进入大厅与指定页面')
                elif event_kind == 'cleanup_start':
                    self.status.set('正在主动结束游戏并回收网络')
                elif event_kind in ('blocked', 'upstream_error', 'unexpected_exit', 'tls_error'):
                    self.status.set(message)
            elif kind == 'scan_done':
                self.display_scan(data)
            elif kind == 'connection_done':
                success, message = data
                self.device_worker = None
                self.set_running(False)
                self.status.set('连接成功，设备已就绪' if success else '连接失败，请查看运行诊断')
                self.log_line('device' if success else 'device_error', message)
                # A stopped instance may have gained a PID/ADB port while opening.
                # Let the next start recheck the original selection against the device.
            elif kind == 'done':
                self.worker = None
                self.stop = None
                self.set_running(False)
                result = data.get('result') or {}
                if data.get('path'):
                    self.last_zip = Path(data['path'])
                    self.status.set('ZIP 已校验并导出' if result.get('cleanup_verified') else 'ZIP 已导出，回收状态待检查')
                    self.result_text.configure(text=self.last_zip.name)
                else:
                    self.status.set('未生成 ZIP；原始诊断记录已保留')
                    self.result_text.configure(text=data.get('error') or '未捕获有效数据')
                if self.closing:
                    self.root.destroy()
                    return
        self.update_progress()
        self.root.after(300, self.poll)

    def open_output(self):
        path = Path(self.output.get())
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def verify_file(self):
        path = filedialog.askopenfilename(title='选择存档 ZIP', filetypes=[('ZIP', '*.zip')])
        if path:
            try:
                manifest = verify_zip(path)
                messagebox.showinfo('校验通过', f"{manifest['responses']} 条回包，{manifest['observed_count']}/74 类数据。"
                                    '\n内部文件 SHA-256 已逐项验证。')
            except Exception as error:
                messagebox.showerror('校验失败', str(error))

    def close(self):
        if self.worker:
            if messagebox.askyesno('结束采集', '结束当前采集并导出已有数据？工具将先完成网络回收。'):
                self.closing = True
                self.finish()
        else:
            self.root.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manager', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    root = tk.Tk()
    App(root, args.manager, args.output)
    root.mainloop()


if __name__ == '__main__':
    main()
