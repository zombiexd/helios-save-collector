"""Verified portable ZIP Export for a single account acquisition."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import zipfile

import account_archive23 as archive
from save_tool_contract import LOGIN, INITIAL, UPDATE_FIELDS


def encode_json(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode('utf8')


def verify_zip(path):
    with zipfile.ZipFile(path) as packed:
        names = packed.namelist()
        if len(set(names)) != len(names) or packed.testzip() is not None:
            raise ValueError('ZIP 内容损坏或存在重复文件')
        hashes = json.loads(packed.read('SHA256.json'))
        if set(names) != set(hashes) | {'SHA256.json'}:
            raise ValueError('ZIP 文件清单不匹配')
        for name, expected in hashes.items():
            if hashlib.sha256(packed.read(name)).hexdigest() != expected:
                raise ValueError('ZIP 内部 SHA-256 校验失败')
        manifest = json.loads(packed.read('manifest.json'))
        records = [name for name in names if name.startswith('responses/') and name.endswith('.mpack')]
        if manifest['responses'] != len(records):
            raise ValueError('存档回包数不匹配')
        return manifest


def export_archive(directory, output, result=None):
    directory, output = Path(directory), Path(output)
    if output.exists():
        raise FileExistsError('备份文件已存在，请使用新文件名')
    records = sorted(directory.glob('*.mpack'))
    if not records:
        raise ValueError('尚未捕获有效存档，无法导出')
    coverage = json.loads((directory / 'coverage.json').read_text(encoding='utf8'))
    if coverage['responses'] != len(records):
        raise ValueError('本轮存档回包清单不一致，原始采集目录已保留')
    data = {}
    routes = Counter()
    fields = Counter()
    roots = Counter()
    source_rows = []
    sizes = {}
    for record in records:
        raw = record.read_bytes()
        meta = json.loads(record.with_suffix('.json').read_text(encoding='utf8'))
        if hashlib.sha256(raw).hexdigest() != meta['sha256'] or len(raw) != meta['bytes']:
            raise ValueError('原始回包 SHA-256 不匹配')
        body = archive.msgpack.unpackb(raw, raw=False, strict_map_key=False)
        if archive.clean(body) != body:
            raise ValueError('原始回包含未过滤的身份字段')
        update = body.get('updated_user_datas', {})
        if set(update) != set(meta['fields']) or not set(update) <= UPDATE_FIELDS:
            raise ValueError('回包结构与字段清单不一致')
        fields.update(update.keys())
        roots.update(key for key in body if key != 'updated_user_datas')
        routes[meta['route']] += 1
        for key, value in update.items():
            sizes[key] = len(value) if isinstance(value, (list, dict)) else None
        prefix = 'responses/' + record.stem
        data[prefix + '.mpack'] = raw
        data[prefix + '-meta.json'] = encode_json(meta)
        data[prefix + '-decoded.json'] = encode_json(body)
        source_rows.append({'file': prefix + '.mpack', 'route': meta['route'],
                            'sha256': meta['sha256'], 'fields': meta['fields'],
                            'root_fields': meta['root_fields'], 'omissions': meta['omissions'],
                            'unknown_update_fields': meta['unknown_update_fields']})
    observed = set(fields) | {archive.ROOT_EQUIVALENT[k] for k in roots if k in archive.ROOT_EQUIVALENT}
    manifest = {
        'format': 'HELIOS-official-save-1',
        'game_version': '8.3.1 (180)',
        'responses': len(records), 'routes': dict(routes), 'observed_count': len(observed),
        'total_schema_fields': len(UPDATE_FIELDS), 'update_fields': dict(fields), 'root_fields': dict(roots),
        'missing_fields': sorted(UPDATE_FIELDS-observed), 'last_field_sizes': sizes,
        'login_and_initial_captured': bool(routes[LOGIN] and routes[INITIAL]),
        'capture_closed': bool(coverage.get('capture_closed')),
        'cleanup_verified': bool(result and result.get('cleanup_verified')),
        'completion_reason': (result or {}).get('reason', 'unknown'),
        'sources': source_rows,
    }
    data['manifest.json'] = encode_json(manifest)
    data['coverage.json'] = encode_json(coverage)
    diagnostics = directory / 'diagnostics.jsonl'
    if diagnostics.exists():
        data['diagnostics.jsonl'] = diagnostics.read_bytes()
    data['README.txt'] = (
        'HELIOS 官服账号存档采集备份\n\n'
        'responses 目录为逐次筛选后的原类型 MessagePack 数据及对应 JSON。'
        'JSON 供查看，恢复请使用 MessagePack，因为整数 Map 键的类型需要保留。\n'
        'manifest.json 标明捕获范围、缺失类别、来源和回收结果。'
        '缺少的字段表示本轮尚未观察，空集合仅表示该次官服响应实际给出空值；增量响应尚未合并。\n'
        '游戏账号内部 ID 和认证字段已移除；公开游戏资料和存档状态仍属于个人数据。'
        '请妥善保管此包。SHA256.json 可用于逐项校验。\n'
    ).encode('utf8')
    data['SHA256.json'] = encode_json({name: hashlib.sha256(payload).hexdigest() for name, payload in data.items()})
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix('.partial.zip')
    if temporary.exists():
        raise FileExistsError('临时 ZIP 已存在，请使用新文件名')
    try:
        with zipfile.ZipFile(temporary, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as packed:
            for name, payload in data.items():
                packed.writestr(name, payload)
        verify_zip(temporary)
        if output.exists():
            raise FileExistsError('目标 ZIP 已存在')
        temporary.rename(output)
    except Exception:
        # The source responses and partial zip are available for recovery.
        raise
    return manifest
